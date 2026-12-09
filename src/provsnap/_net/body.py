# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Size-capped reading of response bodies, and gzip through the pure core's decoder.

A hostile or broken server can send a body that never ends, a body longer or
shorter than it declares, or a gzip stream that expands a thousandfold
(ADR 0064). So each body that provsnap reads passes through `LimitedBody`,
which counts the bytes as served against a cap and against the body's
length:

- A declared length above the cap is refused before a byte of the body is
  read, and a body with no declared length is read under the same cap.
- A body is cut off as soon as it passes its cap, with
  `ResponseTooLargeError`.
- A body that ends before its length, or runs past it, fails with
  `ProtocolError`.

`read_api` reads an API response whole under the two caps of its limit
group's policy, one on the bytes as served and one on the decoded bytes. An
identity body, which is its own decoded form, is read under the smaller of
the two. It first checks that the request's origin is one of the group's, so
that the caps and the query parameters that errors may show are the
request's own. It returns the body as served, the decoded body, and the
content encoding as served, so that the store can keep the first and the
catalog can record the third (ADR 0032). A gzip body is
decoded only by the pure core's decoder, `provsnap._core.artifacts.decode_gzip`,
never by the HTTP library's, so that one decoder decides what every gzip file
holds. The decoder runs in a worker thread, fed in bounded pieces, with a
sink that counts what it decodes and stops it at the decoded cap, so a bomb
never fills memory. The thread polls for cancellation at every piece and
every step (ADR 0009). A body that breaks off in the middle is read again
from the start with the attempts that the call has left (ADR 0033), and a
data error on the bytes fetched carries the upstream origin (ADR 0070).

A file download takes its cap from its caller, through `limit_body`, which
has no default.
"""

import re
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from typing import Self, override

from anyio import from_thread, to_thread

from provsnap._core.artifacts import INPUT_LIMIT, decode_gzip
from provsnap._core.canonical import misuse
from provsnap._core.errors import InternalError, InvalidGzipError, Origin
from provsnap._net.errors import (
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    ResponseTooLargeError,
)
from provsnap._net.policy import GroupPolicy
from provsnap._net.urls import ParsedUrl, parse_url, redact_url
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
    Transport,
)

BROKEN_BODY = (ConnectFailedError, PhaseTimeoutError, ProtocolError)
"""The failures in the middle of a body after which `read_api` reads it again.

They are a connection that breaks, a read that times out, and a body that
breaks off short of its length or is malformed, which a fresh read may mend.
A body past its cap, and a deadline that passes, end the call.
"""

_NO_CONTENT = frozenset({204, 304})
_FIRST_FINAL_STATUS = 200
_DIGITS = re.compile(r"[0-9]+")
_WHITESPACE = " \t"


def has_content(method: Method, status: int) -> bool:
    """Say whether a response can carry a body, as RFC 9112 section 6.3 says.

    A response to HEAD, and one with status 1xx, 204, or 304, carries none,
    whatever its `Content-Length` states.

    Args:
        method: The method of the request.
        status: The status of the response.

    Returns:
        Whether the response can carry a body.
    """
    return (
        method is not Method.HEAD
        and status >= _FIRST_FINAL_STATUS
        and status not in _NO_CONTENT
    )


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


class LimitedBody:
    """A body's bytes as served, counted against a cap and against its length.

    An async iterator over the chunks of another one, which it hands on
    unchanged until the count passes the cap or disagrees with the length.
    It takes any async iterator of bytes, so that what reads a body from
    elsewhere can apply the same caps.
    """

    def __init__(
        self,
        chunks: AsyncIterator[bytes],
        *,
        limit: int,
        length: int | None,
        url: RedactedUrl,
        attempts_used: int = 0,
    ) -> None:
        """Start before the first chunk.

        Args:
            chunks: The body's bytes as served.
            limit: The most bytes that the body may hold.
            length: How many bytes the body holds, as its response declares
                or HTTP defines it, or `None` when nothing states it.
            url: The request's URL, in redacted form, for the errors.
            attempts_used: How many attempts the call has used, for the
                errors.

        Raises:
            InternalError: If the cap or the length is negative, or is not a
                whole number of bytes.
            ResponseTooLargeError: If the length is above the cap, before a
                byte is read.
        """
        if not _is_count(limit) or not (length is None or _is_count(length)):
            msg = "a body's cap and length are whole numbers of bytes, zero or more"
            raise InternalError(msg)
        if length is not None and length > limit:
            raise _declared_too_large(url, limit, attempts_used)
        self._chunks = chunks
        self._limit = limit
        self._length = length
        self._url = url
        self._attempts_used = attempts_used
        self._received = 0

    @property
    def received(self) -> int:
        """How many bytes have arrived, a chunk that failed a check included."""
        return self._received

    @property
    def attempts_used(self) -> int:
        """How many attempts the call has used, as its errors state."""
        return self._attempts_used

    def __aiter__(self) -> Self:
        """Return the iterator itself.

        Returns:
            This body.
        """
        return self

    async def __anext__(self) -> bytes:
        """Return the next chunk, once it is counted.

        Returns:
            The chunk, unchanged.

        Raises:
            StopAsyncIteration: When the body has ended at its length, or at
                any count within the cap when it has none.
            InternalError: If a chunk is not `bytes`.
            ProtocolError: If the body ends before its length or runs past
                it.
            ResponseTooLargeError: If the body passes its cap.
        """
        try:
            chunk = await anext(self._chunks)
        except StopAsyncIteration:
            if self._length is not None and self._received < self._length:
                msg = (
                    f'the response from "{self._url}" ended after {self._received}'
                    f" of its {self._length} bytes"
                )
                raise ProtocolError(
                    msg, url=self._url, attempts_used=self._attempts_used
                ) from None
            raise
        if type(chunk) is not bytes:
            raise misuse(chunk, "bytes as a body chunk")
        self._received += len(chunk)
        if self._length is not None and self._received > self._length:
            msg = (
                f'the response from "{self._url}" ran past its length of'
                f" {self._length} bytes"
            )
            raise ProtocolError(msg, url=self._url, attempts_used=self._attempts_used)
        if self._received > self._limit:
            msg = (
                f'the response from "{self._url}" passed its cap of {self._limit} bytes'
            )
            raise ResponseTooLargeError(
                msg, url=self._url, attempts_used=self._attempts_used
            )
        return chunk


def limit_body(
    request: Request,
    response: Response,
    *,
    limit: int,
    safe: Collection[str] = frozenset(),
    earlier_attempts: int = 0,
) -> LimitedBody:
    """Check a response's length against a cap, and count its body against both.

    A file download passes the cap that its caller gives it, since no policy
    sets one (ADR 0064). The body's length is the one its `Content-Length`
    states, or zero for a response that carries no body by `has_content`, or
    none at all.

    Args:
        request: The request that the response answers.
        response: The response, whose body has not been read.
        limit: The most bytes that the body may hold.
        safe: The query parameters that the host's policy names safe to write
            unredacted, for the URL in the errors.
        earlier_attempts: How many attempts the call had used before this
            request, so that the errors state the call's whole count.

    Returns:
        The body, to be read.

    Raises:
        InternalError: If the cap is negative, or is not a whole number of
            bytes.
        ProtocolError: If the `Content-Length` does not parse, or states two
            lengths.
        ResponseTooLargeError: If the length is above the cap.
    """
    return _limited(
        request,
        response,
        limit=limit,
        url=redact_url(request.url, safe),
        attempts_used=earlier_attempts + response.attempts_used,
    )


def _limited(
    request: Request,
    response: Response,
    *,
    limit: int,
    url: RedactedUrl,
    attempts_used: int,
) -> LimitedBody:
    if not _is_count(limit):
        msg = "a body's cap and length are whole numbers of bytes, zero or more"
        raise InternalError(msg)
    length = _length(request.method, response, limit, url, attempts_used)
    return LimitedBody(
        response.body,
        limit=limit,
        length=length,
        url=url,
        attempts_used=attempts_used,
    )


def _length(
    method: Method, response: Response, limit: int, url: RedactedUrl, attempts: int
) -> int | None:
    # A repeated field, or a list, of one length is that length, as RFC 9110
    # section 8.6 allows; anything else fails. A length with more digits than
    # the cap is above it, and is never handed to int, whose limit on digits
    # the environment can lower.
    if not has_content(method, response.status):
        return 0
    values = {
        part.strip(_WHITESPACE)
        for field in response.headers.get_all("content-length")
        for part in field.split(",")
    }
    if not values:
        return None
    (value, *others) = values
    if others or _DIGITS.fullmatch(value) is None:
        msg = f'the response from "{url}" states a Content-Length that does not parse'
        raise ProtocolError(msg, url=url, attempts_used=attempts)
    digits = value.lstrip("0") or "0"
    if len(digits) > len(str(limit)):
        raise _declared_too_large(url, limit, attempts)
    return int(digits)


def _declared_too_large(
    url: RedactedUrl, limit: int, attempts: int
) -> ResponseTooLargeError:
    msg = f'the response from "{url}" declares a length above its cap of {limit} bytes'
    return ResponseTooLargeError(msg, url=url, attempts_used=attempts)


def _decoded_too_large(
    url: RedactedUrl, limit: int, attempts: int
) -> ResponseTooLargeError:
    msg = f'the response from "{url}" decodes to more than its cap of {limit} bytes'
    return ResponseTooLargeError(msg, url=url, attempts_used=attempts)


@dataclass(frozen=True, slots=True, kw_only=True)
class ApiBody:
    """An API response, read whole.

    Attributes:
        status: The status code.
        headers: The header fields as served.
        content_encoding: The content encoding as served, which the catalog
            records.
        served: The body as served, which the store keeps.
        decoded: The body with its content encoding removed, which is
            `served` itself for `identity`.
        attempts_used: How many attempts the call used, the reads that broke
            off included.
    """

    status: int
    headers: Headers
    content_encoding: ContentEncoding
    served: bytes
    decoded: bytes
    attempts_used: int

    @override
    def __repr__(self) -> str:
        """Show the response without a byte of its body.

        Returns:
            The status, the encoding, the two sizes, and the attempts.
        """
        return (
            f"ApiBody({self.status}, {self.content_encoding}, {len(self.served)} bytes"
            f" served, {len(self.decoded)} decoded, {self.attempts_used} attempts)"
        )


async def read_api(
    transport: Transport, request: Request, *, policy: GroupPolicy
) -> ApiBody:
    """Send an API request and read its response whole, under the policy's caps.

    The request's origin must be one of the origins of `policy`, which is
    checked before anything is sent. A gzip body is read under
    `api_max_served`, from the numbers of `policy`, and decoded under
    `api_max_decoded` by the pure core's decoder in a worker thread. Any
    other body is its own decoded form, so it is read under the smaller of
    the two caps and stops at it as it arrives. A response that carries no
    body by `has_content` is not decoded.

    A body that breaks off in the middle, with one of `BROKEN_BODY`, is read
    again from the start by sending the request again with the attempts that
    the call has left, unless it is a POST that does not only read. Once no
    attempt is left, the last failure is raised. Every network error that
    ends the call states every attempt that the call used, the reads that
    broke off included, whether it came before a response or after.

    Args:
        transport: The transport to send through, normally the polite client.
        request: The request, an `api` one.
        policy: The policy of the request's limit group, which gives the caps
            and the query parameters that are safe to write unredacted.

    Returns:
        The response, with the body as served and decoded.

    Raises:
        InternalError: If the request is not an `api` one.
        UrlNotAllowedError: If the request's URL breaks the URL rules or
            names an origin outside `policy`, a defect in its caller; the
            error's message holds the URL in redacted form.
        ResponseTooLargeError: If the body passes either cap.
        ProtocolError: If the response's length does not parse, or its body
            breaks off or runs past its length and no attempt is left.
        InvalidGzipError: If a gzip body does not decode; it carries the
            upstream origin.
        NetworkError: Any error of the transport, as it raised it, with the
            call's whole count of attempts.
    """
    if request.response_class is not ResponseClass.API:
        msg = f"the API reader takes an api request, not a {request.response_class} one"
        raise InternalError(msg)
    # Only the group's own origins may be read with its caps, and only its own
    # safe parameters may be written unredacted.
    parsed = parse_url(request.url, policy.origins)
    used = 0
    while True:
        attempt = replace(request, attempts_left=request.attempts_left - used)
        outcome = await _read_once(transport, attempt, parsed, policy, used)
        if isinstance(outcome, _BrokenOff):
            used = outcome.attempts_used
            continue
        return await _decode(attempt, parsed, outcome, policy)


@dataclass(frozen=True, slots=True)
class _BrokenOff:
    """A read that broke off, to be made again; the call's attempts so far."""

    attempts_used: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _Served:
    """A response whose body has arrived whole, as served."""

    status: int
    headers: Headers
    content_encoding: ContentEncoding
    body: bytes = field(repr=False)
    attempts_used: int


async def _read_once(
    transport: Transport,
    request: Request,
    parsed: ParsedUrl,
    policy: GroupPolicy,
    earlier: int,
) -> _Served | _BrokenOff:
    raised: BaseException | None = None
    try:
        async with AsyncExitStack() as stack:
            try:
                return await _through(
                    stack,
                    transport,
                    request,
                    parsed=parsed,
                    policy=policy,
                    earlier=earlier,
                )
            except BaseException as error:
                raised = error
                raise
    except NetworkError as error:
        # The context's exit raised this error in place of what the read
        # raised. The polite client's deadline is one: it cancels the read, so
        # it never reaches the body's handler, and it states only the attempts
        # of this request. So it gains those that the reads before it used.
        if error is raised or not earlier:
            raise
        raise error.with_attempts(earlier + error.attempts_used) from error


async def _through(  # noqa: PLR0913 - the exchange's stack, and what `_read_once` takes
    stack: AsyncExitStack,
    transport: Transport,
    request: Request,
    *,
    parsed: ParsedUrl,
    policy: GroupPolicy,
    earlier: int,
) -> _Served | _BrokenOff:
    # The context stack tells an error that the request draws before its
    # response arrives, which states only its own attempts, from one that the
    # body raises after it.
    try:
        response = await stack.enter_async_context(transport.send(request))
    except NetworkError as error:
        if not earlier:
            raise
        raise error.with_attempts(earlier + error.attempts_used) from error
    numbers = policy.numbers
    # An identity body is its own decoded form, so the decoded cap binds
    # it as it arrives; a gzip body meets that cap as it is decoded.
    limit = numbers.api_max_served
    if response.content_encoding is not ContentEncoding.GZIP:
        limit = min(limit, numbers.api_max_decoded)
    body = _limited(
        request,
        response,
        limit=limit,
        url=redact_url(parsed, policy.safe_params),
        attempts_used=earlier + response.attempts_used,
    )
    try:
        parts = [chunk async for chunk in body]
    except NetworkError as error:
        repeatable = request.method is not Method.POST or request.reads_only
        if (
            isinstance(error, BROKEN_BODY)
            and repeatable
            and response.attempts_used < request.attempts_left
        ):
            return _BrokenOff(body.attempts_used)
        if error.attempts_used == body.attempts_used:
            raise
        raise error.with_attempts(body.attempts_used) from error
    return _Served(
        status=response.status,
        headers=response.headers,
        content_encoding=response.content_encoding,
        body=b"".join(parts),
        attempts_used=body.attempts_used,
    )


async def _decode(
    request: Request, parsed: ParsedUrl, served: _Served, policy: GroupPolicy
) -> ApiBody:
    decoded = served.body
    if served.content_encoding is ContentEncoding.GZIP and has_content(
        request.method, served.status
    ):
        limit = policy.numbers.api_max_decoded
        url = redact_url(parsed, policy.safe_params)
        try:
            decoded = await to_thread.run_sync(
                lambda: _gunzip(served.body, limit, url, served.attempts_used)
            )
        except InvalidGzipError as error:
            error.attach_origin(Origin.UPSTREAM)
            raise
    return ApiBody(
        status=served.status,
        headers=served.headers,
        content_encoding=served.content_encoding,
        served=served.body,
        decoded=decoded,
        attempts_used=served.attempts_used,
    )


def _gunzip(served: bytes, limit: int, url: RedactedUrl, attempts: int) -> bytes:
    # Runs in a worker thread.
    sink = _CountingSink(limit, url, attempts)
    decode_gzip(_pieces(served), sink)
    return b"".join(sink.parts)


def _pieces(data: bytes) -> Iterator[bytes]:
    # A piece at a time, so that the thread polls however long a header field
    # or a run of empty blocks is.
    for start in range(0, len(data), INPUT_LIMIT):
        from_thread.check_cancelled()
        yield data[start : start + INPUT_LIMIT]


class _CountingSink:
    """Keeps the decoded data until it passes its cap, polling as it goes."""

    def __init__(self, limit: int, url: RedactedUrl, attempts: int) -> None:
        self.parts: list[bytes] = []
        self._size = 0
        self._limit = limit
        self._url = url
        self._attempts = attempts

    def __call__(self, data: bytes) -> None:
        # The decoder calls this at every step, even one that decoded nothing,
        # so the thread polls however much a piece expands.
        from_thread.check_cancelled()
        self._size += len(data)
        if self._size > self._limit:
            raise _decoded_too_large(self._url, self._limit, self._attempts)
        self.parts.append(data)

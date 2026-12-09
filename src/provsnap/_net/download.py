# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Downloads streamed and hashed into a sink that the caller supplies, and resumed.

A download fetches one file through a `Transport`, normally the polite
client, and writes its bytes as served into a `DownloadSink`: a small
protocol that says how many bytes it holds, reads them back, appends, and
starts over. The store implements it as a partial file; the tests hold one in
memory. The download hashes the bytes as they arrive (`raw_sha256`), in a
worker thread whose calls are short and poll for cancellation (ADR 0009).

Every request is a `file` one, for which the transport asks for the bytes as
served (ADR 0032). The answer that begins the file is a 200, which must
declare its length. The sink is told to start over with that head before the
first body byte, so that the store can check its free space and keep the
validators. When a body breaks off in the middle, the download goes on as
ADR 0033 and ADR 0064 say:

- It resumes only when the sink holds bytes, the response that began them
  carried a strong ETag, and the host's policy resumes with one. It then
  reads the partial back and hashes it again, because an SHA-256 state
  cannot be saved (ADR 0037), and asks for `Range: bytes=<held>-` with
  `If-Range` set to that ETag.
- A 206 is taken only when its `Content-Range` starts at the byte asked for,
  ends at the file's last byte, and states the length already known. Its
  ETag must also be the one sent, and a `Content-Length` that it states must
  be the size of that range.
- A 206 is taken only from the final URL of the answer that began the file,
  the URL that answered after any redirect the client followed. Two
  resources may share a strong ETag and a length, as when a host derives
  each ETag from a time and a size, so a range answered from another URL
  would splice two files. The head holds that URL only as the SHA-256 of
  its canonical text, its key, and the download compares keys, so that a
  head the store keeps across runs holds no URL.
- A 200 in answer to a range starts the file again: the sink starts over,
  the hash starts over, and that body is taken as the whole file.
- A 206 that fails those checks, or a 416, drops the partial, and the
  download starts again with a plain request. So does a body that breaks off
  when the download cannot resume, as on a host whose policy never resumes.
  The sink drops the bytes only when the next 200 starts it over, since
  `start_over` takes that answer's head. Until then it keeps them and their
  old head, so a call that raises in between leaves a partial whose last
  resume was refused. A later call that resumes it repeats every check.
- Each such start from the first byte is a restart, and one download makes
  at most `max_restarts` of them; the one after fails with
  `ResumeFailedError`. A call's first request is never a restart, unless it
  is a range answered with a 200.

A caller that holds the file already may ask the download to revalidate it
with the strong ETag that the file was served with (ADR 0077). A weak ETag
promises equivalent content, not the same bytes, so the download never
sends one.
The call's first request then carries `If-None-Match` with that ETag,
unless it resumes a partial, since a range carries `If-Range` instead, and
no later request of the call carries it. A 304 that states the ETag sent,
from the request's own URL, is "not modified": the download writes nothing
to the sink, sends nothing more, and returns `NotModified`. The ETag was
the request's own URL's, and the client drops it on a redirect, so a 304
from another URL vouches for nothing, as one that states another ETag,
none, or more than one does. The request is then sent again without the
header, as one of the call's attempts and no restart. Any other answer is
read as below, and a 304 to a request that did not revalidate delivers no
file.

A call has the attempts that its request states, five unless the caller
passes fewer, and each request it sends states what is left, so that the
client waits the backoff before any repeat (ADR 0064). A request whose body
gains at least one byte uses none of them for the attempt that brought it,
only for the failures that the client met before it; one that gains no byte
uses them all. When a resume that gained no byte, or a revalidation that a
304 did not confirm, leaves no attempt, the download fails with
`RetriesExhaustedError`. Every request carries the caller's deadline, which
the download requires because it has no default, and each send counts its
own from its admission.

The download returns `Downloaded` only when the bytes it wrote equal the
length the file declared and every check passed, and `NotModified` only
for a 304 that confirmed its revalidation. On any other path it raises. It
exits the context of each response in the scope nesting it entered it in,
and opens no scope around that exit. The polite client holds a scope of its
own, for the call's deadline, from the response's head to the exit, and an
outer scope closed from an inner one is refused. The client's and the
transport's exits shield and bound their own close (ADR 0009), and the
download has no cleanup of its own to add: a call in a worker thread always
runs to its end. The sink is never told that its bytes are a whole file, so
the store decides what to keep. The file's length is held to a cap that the
caller sets, since a download has no default one.

Two outcomes have no network error code of their own: an answer with a
status that delivers no file, such as a 404, and a 200 that declares no
length, which no download can complete. Each is an `UpstreamError` with the
family's own code, which carries the status as `status` and names it in its
message.
"""

import hashlib
import re
from collections.abc import Iterable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Protocol, overload, override

from anyio import from_thread, to_thread

from provsnap._core.artifacts import INPUT_LIMIT
from provsnap._core.canonical import digest, format_digest, is_digest_string, misuse
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._net.body import BROKEN_BODY, LimitedBody
from provsnap._net.errors import (
    NetworkError,
    ProtocolError,
    RedactedUrl,
    ResponseTooLargeError,
    ResumeFailedError,
    RetriesExhaustedError,
)
from provsnap._net.policy import GroupPolicy, ResumeRule
from provsnap._net.urls import parse_url, redact_url
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    NotModified,
    Request,
    Response,
    ResponseClass,
    Transport,
)

_WHOLE = 200
_PART = 206
_NOT_MODIFIED = 304
_UNSATISFIABLE = 416
_WHITESPACE = " \t"
_DIGITS = re.compile(r"[0-9]+")
_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
# A range unit's name is compared without regard to case (RFC 9110 section
# 14.1).
_CONTENT_RANGE = re.compile(r"(?i:bytes) ([0-9]+)-([0-9]+)/([0-9]+)")
_SET_BY_DOWNLOAD = frozenset({"range", "if-range", "if-none-match"})


def url_sha256(url: str) -> str:
    """Give a URL's key: the SHA-256 of its canonical text.

    A head holds its final URL as this key, and the store keys a partial by
    its request's URL the same way, so that no URL is written to its disk.
    The caller passes the canonical text that `provsnap._net.urls.parse_url`
    gives: the function hashes any text it is given, and the key of any other
    spelling of a URL matches no head.

    Args:
        url: The URL's canonical text, as `Response.url` and the `text` of
            what `provsnap._net.urls.parse_url` returns give it.

    Returns:
        The key, as a digest string.

    Raises:
        InternalError: If the URL is not text, or holds a lone surrogate,
            which no canonical text does.

    Examples:
        >>> url_sha256("https://files.example.org/f.bin")
        'sha256:c8ba41ddee4fdf833eb416213871c7f0fd85ea4ac001bb56c4a7c1f8aab635ea'
    """
    if type(url) is not str:
        raise misuse(url, "a URL as text")
    try:
        text = url.encode()
    except UnicodeEncodeError:
        msg = "a URL's text holds a lone surrogate, which no canonical text does"
        raise InternalError(msg) from None
    return digest(text)


@dataclass(frozen=True, slots=True, kw_only=True)
class FileHead:
    """What the response that begins a file says of it, and where it answered.

    Its `repr` shows the final URL's key, the length, and which validators it
    has, never their values, which are header values as served.

    Attributes:
        url_sha256: The key of that response's final URL, the one that
            answered after any redirect, as `url_sha256` gives it from
            `Response.url`. Only an answer from the same URL may continue the
            file.
        length: The file's length in bytes, as its 200 declares it.
        etag: The `ETag` as served, without the whitespace around it, or
            `None` when the response has none or more than one.
        last_modified: The `Last-Modified` as served, likewise, which a later
            milestone resumes with on a host that sends no ETag.
    """

    url_sha256: str
    length: int
    etag: str | None = None
    last_modified: str | None = None

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the URL's key is not a digest string, the length
                is negative or not a whole number, or a validator is neither
                text nor `None`.
        """
        if not is_digest_string(self.url_sha256):
            msg = "a file's head holds its final URL's key as a digest string"
            raise InternalError(msg)
        if type(self.length) is not int or self.length < 0:
            msg = "a file's length is a whole number of bytes, zero or more"
            raise InternalError(msg)
        for validator in (self.etag, self.last_modified):
            if validator is not None and type(validator) is not str:
                raise misuse(validator, "a validator as text or None")

    @property
    def strong_etag(self) -> str | None:
        """The ETag when it is strong, or `None`.

        Only a strong ETag promises the same bytes, so it is the only one
        that a download resumes with (ADR 0033) or revalidates with
        (ADR 0077).
        """
        etag = self.etag
        if etag is None or _STRONG_ETAG.fullmatch(etag) is None:
            return None
        return etag

    @override
    def __repr__(self) -> str:
        """Show the URL's key, the length, and the validators' names.

        Returns:
            The class name, the final URL's key, the length, and the names of
            the validators.
        """
        validators = (("ETag", self.etag), ("Last-Modified", self.last_modified))
        present = [name for name, value in validators if value is not None]
        return (
            f"FileHead({self.url_sha256}, {self.length} bytes, validators {present!r})"
        )


class DownloadSink(Protocol):
    """Where a download writes a file's bytes as served.

    The store implements it as the partial file of a download, and the tests
    hold one in memory. Each method is called in a worker thread, one call at
    a time, so each may block on the disk. None is ever told that the bytes
    form a whole file, because the store decides that from what the download
    returns.
    """

    def held(self) -> int:
        """Say how many bytes the sink holds.

        Returns:
            The count, which is never negative.
        """
        ...

    def read_back(self) -> Iterable[bytes]:
        """Read back the bytes the sink holds, in order.

        Returns:
            The bytes, in pieces of any size, which hold `held()` bytes in all.
        """
        ...

    def append(self, data: bytes) -> None:
        """Add bytes after those the sink holds.

        Args:
            data: The bytes, as served.
        """
        ...

    def start_over(self, head: FileHead) -> None:
        """Drop every byte the sink holds, before the body of a new answer.

        The download calls it before the first body byte of every response
        whose body is the whole file, with that response's head, so that the
        store can check its free space against the length and keep the
        validators. A later call can resume the bytes that follow only with
        that head.

        It is the only call that drops bytes. After a 416, or a 206 that
        fails a check, the bytes held stay, with their old head, until the
        next 200 starts the sink over. A call that raises before then leaves
        them so, and a later call that resumes them repeats every check.

        Args:
            head: The head of the response whose body follows.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Downloaded:
    """A file that a download fetched whole.

    Attributes:
        raw_sha256: The digest of the file's bytes as served, as a digest
            string.
        head: The head of the response that began the file, with its length
            and its validators.
        content_encoding: The content encoding as served, which the catalog
            records.
        attempts: How many attempts the download sent in all, its repeats,
            resumes, and restarts included, as the transport counted them.
        restarts: How many times the download started the file again from
            its first byte.
    """

    raw_sha256: str
    head: FileHead
    content_encoding: ContentEncoding
    attempts: int
    restarts: int

    @property
    def size(self) -> int:
        """The file's size in bytes, which is the length that it declared."""
        return self.head.length

    @override
    def __repr__(self) -> str:
        """Show the file without its validators' values.

        Returns:
            The size, the digest, the encoding, the attempts, and the
            restarts.
        """
        return (
            f"Downloaded({self.size} bytes, {self.raw_sha256}, {self.content_encoding},"
            f" {self.attempts} attempts, {self.restarts} restarts)"
        )


# A download that does not revalidate always fetches the file, so its callers
# get `Downloaded` alone.
@overload
async def download(
    transport: Transport,
    request: Request,
    *,
    policy: GroupPolicy,
    sink: DownloadSink,
    limit: int,
    partial: FileHead | None = None,
    revalidate: None = None,
) -> Downloaded: ...


@overload
async def download(
    transport: Transport,
    request: Request,
    *,
    policy: GroupPolicy,
    sink: DownloadSink,
    limit: int,
    partial: FileHead | None = None,
    revalidate: str | None,
) -> Downloaded | NotModified: ...


async def download(  # noqa: PLR0913 - the call's parts, each a keyword
    transport: Transport,
    request: Request,
    *,
    policy: GroupPolicy,
    sink: DownloadSink,
    limit: int,
    partial: FileHead | None = None,
    revalidate: str | None = None,
) -> Downloaded | NotModified:
    """Download one file into a sink, and resume or restart it as the rules say.

    Args:
        transport: The transport to send through, normally the polite client.
        request: The request for the whole file: a GET of the `file` class
            with a deadline, which every request of the download carries, and
            no `Range`, `If-Range`, or `If-None-Match`, which the download
            sets itself. Its `attempts_left` is what the whole download may
            use.
        policy: The policy of the request's limit group, which gives the
            host's resume rule, the bound on restarts, and the query
            parameters that are safe to write unredacted.
        sink: Where the bytes go. If it already holds bytes, they are resumed
            only when `partial` says what began them; otherwise the download
            starts the file over.
        limit: The most bytes that the file may hold, which the caller sets,
            since a download has no default cap.
        partial: The head that the sink was last started over with, when an
            earlier call left bytes in it, or `None`.
        revalidate: The ETag of a file that the caller holds, to send in
            `If-None-Match`, or `None`. A weak ETag, or any other value that
            is not a strong ETag, is never sent.

    Returns:
        The file's digest, its head, its encoding, and the counts of attempts
        and restarts; or `NotModified`, with the ETag that a 304 confirmed and
        the attempts, when the call revalidated.

    Raises:
        InternalError: If the request is not a GET of the `file` class with a
            deadline, or sets `Range`, `If-Range`, or `If-None-Match`. Also,
            if the cap is not a whole number of bytes, the ETag to revalidate
            with is not text, or the sink breaks its protocol.
        UrlNotAllowedError: If the request's URL breaks the URL rules or
            names an origin outside `policy`.
        UpstreamError: If an answer has a status that delivers no file, or a
            200 declares no length; its `status` is that answer's status.
        ProtocolError: If the `Content-Length` of a 200 does not parse, or a
            body breaks off when no attempt is left.
        ResponseTooLargeError: If the file is longer than `limit`.
        ResumeFailedError: If the download would restart more often than the
            policy allows.
        RetriesExhaustedError: If a resume that gained no byte, or a
            revalidation that a 304 did not confirm, used the last attempt.
        NetworkError: Any other error of the transport, with the attempts the
            download had used.
    """
    _check_request(request, limit)
    if revalidate is not None and type(revalidate) is not str:
        raise misuse(revalidate, "an ETag as text or None")
    strong = revalidate is not None and _STRONG_ETAG.fullmatch(revalidate) is not None
    parsed = parse_url(request.url, policy.origins)
    host = next(entry for entry in policy.hosts if entry.origin == parsed.origin)
    call = _Call(
        transport,
        request,
        sink,
        limit=limit,
        url=redact_url(parsed, policy.safe_params),
        resumes=host.resume is ResumeRule.STRONG_ETAG,
        max_restarts=policy.numbers.max_restarts,
        partial=partial,
        revalidate=revalidate if strong else None,
        own_url=url_sha256(parsed.text),
    )
    return await call.run()


def _check_request(request: Request, limit: int) -> None:
    if request.response_class is not ResponseClass.FILE:
        msg = (
            "a download takes a file request, not one of class"
            f" {request.response_class}"
        )
        raise InternalError(msg)
    if request.method is not Method.GET:
        msg = f"a download sends a GET request, not a {request.method} one"
        raise InternalError(msg)
    if request.deadline is None:
        msg = "a download's request carries its deadline, since a download has none"
        raise InternalError(msg)
    for name, _ in request.headers:
        if name.lower() in _SET_BY_DOWNLOAD:
            msg = f"a download sets the {name} header itself"
            raise InternalError(msg)
    if type(limit) is not int or limit < 0:
        msg = "a download's cap is a whole number of bytes, zero or more"
        raise InternalError(msg)


@dataclass(frozen=True, slots=True)
class _Resume:
    """Where a resume starts: the bytes held, and the head and ETag that began them."""

    held: int
    head: FileHead
    etag: str


class _Repeat(Enum):
    """The call's first request, to be sent again without `If-None-Match`."""

    UNCONDITIONAL = auto()


class _Call:
    """One download: its state from the first request to the last."""

    def __init__(  # noqa: PLR0913 - the call's parts, each a keyword
        self,
        transport: Transport,
        request: Request,
        sink: DownloadSink,
        *,
        limit: int,
        url: RedactedUrl,
        resumes: bool,
        max_restarts: int,
        partial: FileHead | None,
        revalidate: str | None,
        own_url: str,
    ) -> None:
        self._transport = transport
        self._request = request
        self._sink = sink
        self._limit = limit
        self._url = url
        self._resumes = resumes
        self._max_restarts = max_restarts
        # The head of the response that began the bytes the sink holds, or
        # `None` once they are not to be resumed.
        self._head = partial
        # The strong ETag to revalidate with, until the call's first request
        # is built, and the key of the request's own URL, the only one whose
        # 304 can confirm it.
        self._revalidate = revalidate
        self._own_url = own_url
        self._digest = _Digest()
        self._encoding = ContentEncoding.IDENTITY
        self._budget = request.attempts_left
        self._spent = 0
        self._sent = 0
        self._restarts = 0

    async def run(self) -> Downloaded | NotModified:
        first = True
        while True:
            held = await self._held()
            resume = self._resume(held)
            if resume is not None:
                await self._rehash(held)
            elif held and not first:
                self._restart(self._spent)
            done = await self._exchange(resume)
            if done is _Repeat.UNCONDITIONAL:
                # The 304 wrote nothing, so the request that repeats the
                # first one is no restart either.
                continue
            if done is not None:
                return done
            first = False

    def _resume(self, held: int) -> _Resume | None:
        # A partial that holds the whole length or more is not one of that
        # file, and one of a file above the cap is never completed by a range,
        # so the file's own head must decide both.
        head = self._head
        etag = None if head is None else head.strong_etag
        if (
            not self._resumes
            or not held
            or head is None
            or etag is None
            or held >= head.length
            or head.length > self._limit
        ):
            return None
        return _Resume(held, head, etag)

    def _restart(self, spent: int) -> None:
        if self._restarts >= self._max_restarts:
            msg = (
                f'the download of "{self._url}" needed more than'
                f" {self._max_restarts} restarts"
            )
            raise ResumeFailedError(msg, url=self._url, attempts_used=spent)
        self._restarts += 1

    async def _exchange(
        self, resume: _Resume | None
    ) -> Downloaded | NotModified | _Repeat | None:
        # One request, and what its answer adds to the sink. It returns the
        # file once it is whole, "not modified" once a 304 confirmed the
        # revalidation, the repeat of a revalidation that a 304 did not
        # confirm, or `None` when another request must follow.
        headers = self._request.headers
        etag = None
        if resume is not None:
            headers = Headers(
                (
                    *headers,
                    ("Range", f"bytes={resume.held}-"),
                    ("If-Range", resume.etag),
                )
            )
        elif self._revalidate is not None:
            etag = self._revalidate
            headers = Headers((*headers, ("If-None-Match", etag)))
        # Only the call's first request may revalidate: a later one follows a
        # 200 that began the file, or a 304 that did not confirm the ETag, and
        # a call that resumes a partial never revalidates.
        self._revalidate = None
        request = replace(
            self._request, headers=headers, attempts_left=self._budget - self._spent
        )
        spent = self._spent
        raised: BaseException | None = None
        try:
            # The response's context is entered and exited by this one stack,
            # in one scope nesting, with no scope opened around either.
            async with AsyncExitStack() as stack:
                try:
                    return await self._through(stack, request, resume, etag)
                except BaseException as error:
                    raised = error
                    raise
        except NetworkError as error:
            # The context's exit raised this error in place of what the
            # exchange raised. The polite client's deadline is one: it cancels
            # the read, so it never reaches `_read`, and it states only the
            # attempts of this request. So it gains those counted before.
            if error is raised or not spent:
                raise
            raise error.with_attempts(spent + error.attempts_used) from error

    async def _through(
        self,
        stack: AsyncExitStack,
        request: Request,
        resume: _Resume | None,
        etag: str | None,
    ) -> Downloaded | NotModified | _Repeat | None:
        try:
            response = await stack.enter_async_context(self._transport.send(request))
        except NetworkError as error:
            if not self._spent:
                raise
            raise error.with_attempts(self._spent + error.attempts_used) from error
        self._sent += response.attempts_used
        return await self._answer(response, resume, etag)

    async def _answer(
        self, response: Response, resume: _Resume | None, etag: str | None
    ) -> Downloaded | NotModified | _Repeat | None:
        used = response.attempts_used
        status = response.status
        if status == _WHOLE:
            return await self._whole(response, used, ranged=resume is not None)
        if status == _NOT_MODIFIED and etag is not None:
            return self._not_modified(response, used, etag)
        if resume is None or status not in {_PART, _UNSATISFIABLE}:
            msg = (
                f'the download of "{self._url}" was answered with status {status},'
                " which it cannot use"
            )
            raise UpstreamError(msg, status=status)
        # Two resources may share a strong ETag and a length, so only a range
        # answered from the URL where the file began continues it.
        if (
            status == _PART
            and url_sha256(response.url) == resume.head.url_sha256
            and _continues(response.headers, resume)
        ):
            body = LimitedBody(
                response.body,
                limit=self._limit - resume.held,
                length=resume.head.length - resume.held,
                url=self._url,
                attempts_used=self._spent + used,
            )
            return await self._read(body, resume.head, used, ranged=True)
        # A 416, or a 206 that failed a check: the bytes held are not to be
        # resumed, and the resume gained no byte.
        self._head = None
        self._spent += used
        if self._spent >= self._budget:
            raise self._exhausted()
        return None

    def _not_modified(
        self, response: Response, used: int, etag: str
    ) -> NotModified | _Repeat:
        # A 304 vouches for the stored file only when it states the ETag sent,
        # as a 206 must, and answered the URL that the ETag was sent to: the
        # ETag names what that URL served, and a hop asks without it. Any
        # other 304 gained no byte, so it costs its attempts, and the request
        # goes again without the header.
        if (
            url_sha256(response.url) == self._own_url
            and _validator(response.headers, "etag") == etag
        ):
            return NotModified(etag=etag, attempts=self._sent)
        self._spent += used
        if self._spent >= self._budget:
            msg = (
                f'the download of "{self._url}" used {self._spent} attempts, and a 304'
                " to its revalidation did not confirm the ETag sent"
            )
            raise RetriesExhaustedError(msg, url=self._url, attempts_used=self._spent)
        return _Repeat.UNCONDITIONAL

    async def _whole(
        self, response: Response, used: int, *, ranged: bool
    ) -> Downloaded | None:
        if ranged:
            self._restart(self._spent + used)
        declared = self._declared_length(response.headers, used)
        head = FileHead(
            url_sha256=url_sha256(response.url),
            length=0 if declared is None else declared,
            etag=_validator(response.headers, "etag"),
            last_modified=_validator(response.headers, "last-modified"),
        )
        # The cap is checked before the sink drops the bytes it holds.
        body = LimitedBody(
            response.body,
            limit=self._limit,
            length=declared,
            url=self._url,
            attempts_used=self._spent + used,
        )
        sink = self._sink
        await to_thread.run_sync(lambda: sink.start_over(head))
        self._head = head
        self._encoding = response.content_encoding
        self._digest = _Digest()
        return await self._read(
            body, head, used, ranged=ranged, unknown_length=declared is None
        )

    def _declared_length(self, headers: Headers, used: int) -> int | None:
        # As the body reader reads it: a repeated field, or a list, of one
        # length is that length. A length with more digits than the cap is
        # above it, and is never handed to `int`, whose limit on digits the
        # environment can lower. A non-resumable host (`ResumeRule.NEVER`, such
        # as `models.rcsb.org`) may omit `Content-Length` and stream chunked.
        attempts = self._spent + used
        values = _length_values(headers)
        if not values:
            if not self._resumes:
                return None
            msg = (
                f'the download of "{self._url}" was answered with status {_WHOLE}'
                " and no Content-Length, which it needs"
            )
            raise UpstreamError(msg, status=_WHOLE)
        (value, *others) = values
        if others or _DIGITS.fullmatch(value) is None:
            msg = (
                f'the response from "{self._url}" states a Content-Length that does'
                " not parse"
            )
            raise ProtocolError(msg, url=self._url, attempts_used=attempts)
        digits = _number(value)
        if len(digits) > len(str(self._limit)):
            msg = (
                f'the response from "{self._url}" declares a length above its cap of'
                f" {self._limit} bytes"
            )
            raise ResponseTooLargeError(msg, url=self._url, attempts_used=attempts)
        return int(digits)

    async def _read(
        self,
        body: LimitedBody,
        head: FileHead,
        used: int,
        *,
        ranged: bool,
        unknown_length: bool = False,
    ) -> Downloaded | None:
        gained = 0
        try:
            async for chunk in body:
                await self._write(chunk)
                gained += len(chunk)
        except NetworkError as error:
            if isinstance(error, BROKEN_BODY):
                # The attempt that brought bytes costs nothing; the failures
                # that the client met before it do (ADR 0064).
                self._spent += used - 1 if gained else used
                if self._spent < self._budget:
                    return None
                if ranged:
                    raise self._exhausted() from error
                count = self._spent
            else:
                count = self._spent + used
            if error.attempts_used == count:
                raise
            raise error.with_attempts(count) from error
        final_head = (
            FileHead(
                url_sha256=head.url_sha256,
                length=gained,
                etag=head.etag,
                last_modified=head.last_modified,
            )
            if unknown_length
            else head
        )
        return Downloaded(
            raw_sha256=self._digest.text(),
            head=final_head,
            content_encoding=self._encoding,
            attempts=self._sent,
            restarts=self._restarts,
        )

    def _exhausted(self) -> RetriesExhaustedError:
        msg = (
            f'the download of "{self._url}" used {self._spent} attempts, and its last'
            " resume gained no byte"
        )
        return RetriesExhaustedError(msg, url=self._url, attempts_used=self._spent)

    async def _held(self) -> int:
        sink = self._sink
        held = await to_thread.run_sync(sink.held)
        if type(held) is not int or held < 0:
            msg = "a download sink holds a whole number of bytes, zero or more"
            raise InternalError(msg)
        return held

    async def _rehash(self, held: int) -> None:
        sink = self._sink
        digest, count = await to_thread.run_sync(lambda: _rehash(sink))
        if count != held:
            msg = f"a download sink that holds {held} bytes read back {count}"
            raise InternalError(msg)
        self._digest = digest

    async def _write(self, chunk: bytes) -> None:
        sink = self._sink
        digest = self._digest
        await to_thread.run_sync(lambda: _append(sink, digest, chunk))


class _Digest:
    """A running SHA-256 of a file's bytes, from its first byte."""

    def __init__(self) -> None:
        self._sha = hashlib.sha256()

    def update(self, data: bytes) -> None:
        self._sha.update(data)

    def text(self) -> str:
        return format_digest(self._sha.digest())


def _pieces(chunk: bytes) -> Iterator[bytes]:
    # A piece at a time, polling for cancellation before each, so that a call
    # in a worker thread is short however large a chunk is (ADR 0009).
    for start in range(0, len(chunk), INPUT_LIMIT):
        from_thread.check_cancelled()
        yield chunk[start : start + INPUT_LIMIT]


def _append(sink: DownloadSink, digest: _Digest, chunk: bytes) -> None:
    # Runs in a worker thread. Only bytes that the sink took are hashed.
    for piece in _pieces(chunk):
        sink.append(piece)
        digest.update(piece)


def _rehash(sink: DownloadSink) -> tuple[_Digest, int]:
    # Runs in a worker thread.
    digest = _Digest()
    count = 0
    for chunk in sink.read_back():
        from_thread.check_cancelled()
        if type(chunk) is not bytes:
            raise misuse(chunk, "bytes read back from a download sink")
        for piece in _pieces(chunk):
            digest.update(piece)
        count += len(chunk)
    return digest, count


def _number(digits: str) -> str:
    return digits.lstrip("0") or "0"


def _length_values(headers: Headers) -> tuple[str, ...]:
    # Each distinct value once, in a fixed order, so that which one a caller
    # meets first never depends on the hash seed.
    return tuple(
        sorted(
            {
                part.strip(_WHITESPACE)
                for field in headers.get_all("content-length")
                for part in field.split(",")
            }
        )
    )


def _validator(headers: Headers, name: str) -> str | None:
    values = headers.get_all(name)
    if len(values) != 1:
        return None
    return values[0].strip(_WHITESPACE)


def _continues(headers: Headers, resume: _Resume) -> bool:
    # Whether a 206 continues the file from the byte asked for: its
    # `Content-Range` runs from that byte to the last of the length already
    # known, its ETag is the one sent, and a `Content-Length` that it states
    # is the size of that range.
    ranges = headers.get_all("content-range")
    found = (
        _CONTENT_RANGE.fullmatch(ranges[0].strip(_WHITESPACE))
        if len(ranges) == 1
        else None
    )
    length = resume.head.length
    expected = (str(resume.held), str(length - 1), str(length))
    if found is None or tuple(_number(part) for part in found.groups()) != expected:
        return False
    if _validator(headers, "etag") != resume.etag:
        return False
    lengths = _length_values(headers)
    if not lengths:
        return True
    (value, *others) = lengths
    return (
        not others
        and _DIGITS.fullmatch(value) is not None
        and _number(value) == str(length - resume.held)
    )

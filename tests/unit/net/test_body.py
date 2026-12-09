# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for reading response bodies under caps, `provsnap._net.body`.

The reader is tested against a small transport of this module's own, which
serves scripted responses and counts the chunks that each body hands on. So
a test can see that a body was refused before it was read, or cut off at its
cap. The caps come from a policy that each test builds, or from the shipped
one, and never from a number written here.
"""

import gzip
import itertools
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import anyio
import anyio.lowlevel
import pytest
from anyio import from_thread
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st
from lock_v1_vectors import load_vectors

from provsnap._core.artifacts import INPUT_LIMIT, OUTPUT_LIMIT, decode_gzip
from provsnap._core.errors import (
    InternalError,
    InvalidGzipError,
    Origin,
    ProvsnapError,
)
from provsnap._net import body as body_module
from provsnap._net.body import (
    BROKEN_BODY,
    ApiBody,
    LimitedBody,
    has_content,
    limit_body,
    read_api,
)
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    DeadlineExceededError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    ResponseTooLargeError,
    UrlNotAllowedError,
)
from provsnap._net.policy import (
    PUBCHEM,
    RCSB_API,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
)
from provsnap._ports import (
    MAX_ATTEMPTS,
    ContentEncoding,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
)

GZIP = ContentEncoding.GZIP
IDENTITY = ContentEncoding.IDENTITY

URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/2244/JSON?page=2&key=s3cret"
)
"""A request's URL, with a secret in its query."""

SHOWN = RedactedUrl(
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/2244/JSON"
    "?page=REDACTED&key=REDACTED"
)
"""The same URL as errors show it, with every query value redacted."""


@dataclass
class Script:
    """One response that `FakeTransport` serves.

    Attributes:
        chunks: The body's bytes, in chunks.
        headers: The header fields.
        status: The status.
        encoding: The content encoding as served.
        attempts_used: How many attempts the response says its call used.
        then: An error that the body raises after its chunks, or `None`.
        refused: An error that the request draws before any response, or
            `None`.
    """

    chunks: Sequence[bytes] = ()
    headers: Sequence[tuple[str, str]] = ()
    status: int = 200
    encoding: ContentEncoding = IDENTITY
    attempts_used: int = 1
    then: NetworkError | None = None
    refused: NetworkError | None = None


class FakeBody:
    """A scripted body that counts the chunks it hands on."""

    def __init__(self, script: Script) -> None:
        """Start before the first chunk.

        Args:
            script: The response whose body this is.
        """
        self._script = script
        self._chunks = list(script.chunks)
        self.pulled = 0

    def __aiter__(self) -> "FakeBody":
        """Return the body itself.

        Returns:
            This body.
        """
        return self

    async def __anext__(self) -> bytes:
        """Hand on the next chunk, at a checkpoint.

        Returns:
            The chunk.

        Raises:
            NetworkError: The error that the script ends the body with.
            StopAsyncIteration: At the end of the body.
        """
        await anyio.lowlevel.checkpoint()
        if self._chunks:
            chunk = self._chunks.pop(0)
        elif self._script.then is not None:
            raise self._script.then
        else:
            raise StopAsyncIteration
        self.pulled += 1
        return chunk


class FakeTransport:
    """A transport that serves scripted responses in order.

    It records each request it is sent and each body it serves, and how many
    responses are open, so a test can see that every response was closed.
    """

    def __init__(self, *scripts: Script) -> None:
        """Hold the responses to serve.

        Args:
            scripts: One response for each request, in order.
        """
        self._scripts = list(scripts)
        self.requests: list[Request] = []
        self.bodies: list[FakeBody] = []
        self.open = 0

    @asynccontextmanager
    async def send(self, request: Request) -> AsyncGenerator[Response]:
        """Serve the next scripted response.

        Args:
            request: The request.

        Yields:
            The response.

        Raises:
            NetworkError: The error that the script refuses the request with.
        """
        self.requests.append(request)
        script = self._scripts.pop(0)
        if script.refused is not None:
            raise script.refused
        body = FakeBody(script)
        self.bodies.append(body)
        self.open += 1
        try:
            yield Response(
                status=script.status,
                headers=Headers(script.headers),
                content_encoding=script.encoding,
                body=body,
                attempts_used=script.attempts_used,
                url=request.url,
            )
        finally:
            self.open -= 1


def _policy(served: int, decoded: int) -> GroupPolicy:
    return GroupPolicy(
        name=PUBCHEM.name,
        hosts=PUBCHEM.hosts,
        rate=PUBCHEM.rate,
        connections=PUBCHEM.connections,
        numbers=Numbers(api_max_served=served, api_max_decoded=decoded),
    )


POLICY = _policy(served=4096, decoded=16384)
"""A policy with short caps, of a few KiB."""

SERVED_CAP = POLICY.numbers.api_max_served
DECODED_CAP = POLICY.numbers.api_max_decoded


def _request(**changes: object) -> Request:
    fields: dict[str, object] = {
        "method": Method.GET,
        "url": URL,
        "response_class": ResponseClass.API,
    }
    fields.update(changes)
    return Request(**untyped(fields))


def _length(size: int) -> tuple[tuple[str, str], ...]:
    return (("Content-Length", str(size)),)


async def _raised[E: ProvsnapError](
    call: Awaitable[object], error: type[E], message: str
) -> E:
    # Checks the error through `raises_exactly`, and hands it back so that a
    # test can read what it carries.
    caught: list[ProvsnapError] = []
    with raises_exactly(error, message):
        try:
            await call
        except ProvsnapError as raised:
            caught.append(raised)
            raise
    (raised,) = caught
    assert isinstance(raised, error)
    return raised


def _members(*parts: bytes) -> bytes:
    return b"".join(gzip.compress(part, mtime=0) for part in parts)


# The shape of the result.


@pytest.mark.anyio
async def test_an_identity_body_is_read_whole() -> None:
    """The body as served is its own decoded form, and the response is closed."""
    headers = (("Content-Type", "application/json"), *_length(8))
    transport = FakeTransport(
        Script(chunks=[b'{"a":', b" 1}"], headers=headers, attempts_used=2)
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert result == ApiBody(
        status=200,
        headers=Headers(headers),
        content_encoding=IDENTITY,
        served=b'{"a": 1}',
        decoded=b'{"a": 1}',
        attempts_used=2,
    )
    assert transport.requests == [_request()]
    assert transport.open == 0


@pytest.mark.anyio
async def test_a_gzip_body_is_kept_as_served_and_decoded() -> None:
    """Every member is decoded, and the bytes as served are returned as well."""
    served = _members(b'{"a":', b" 1}")
    transport = FakeTransport(
        Script(chunks=[served[:7], served[7:]], encoding=GZIP, status=404)
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert (result.status, result.content_encoding) == (404, GZIP)
    assert result.served == served
    assert result.decoded == b'{"a": 1}'
    assert transport.open == 0


def test_the_result_shows_no_byte_of_the_body() -> None:
    """Its `repr` gives the sizes, never the bytes."""
    result = ApiBody(
        status=200,
        headers=Headers(),
        content_encoding=GZIP,
        served=b"s3cret-served",
        decoded=b"s3cret",
        attempts_used=3,
    )
    assert repr(result) == "ApiBody(200, gzip, 13 bytes served, 6 decoded, 3 attempts)"


@pytest.mark.anyio
async def test_the_reader_takes_api_requests_only() -> None:
    """The download sends a request for a file, with a cap from its own caller."""
    transport = FakeTransport()
    request = _request(response_class=ResponseClass.FILE)
    message = "the API reader takes an api request, not a file one"
    await _raised(read_api(transport, request, policy=POLICY), InternalError, message)
    assert transport.requests == []


@pytest.mark.anyio
async def test_the_reader_refuses_a_policy_that_is_not_the_requests_own() -> None:
    """Another group's caps and safe parameters never apply, and nothing is sent."""
    transport = FakeTransport()
    message = (
        f'the URL "{SHOWN}" is not allowed: its origin is not one that this client'
        " may reach"
    )
    await _raised(
        read_api(transport, _request(), policy=RCSB_API), UrlNotAllowedError, message
    )
    assert transport.requests == []


@pytest.mark.anyio
async def test_another_groups_safe_parameter_never_reaches_a_message() -> None:
    """A group that marks `key` safe cannot show the request's key."""
    other = GroupPolicy(
        name="example",
        hosts=(Host(host="example.org", kind=HostKind.API),),
        rate=1.0,
        connections=1,
        safe_params=frozenset({"key"}),
    )
    transport = FakeTransport(Script(chunks=[bytes(SERVED_CAP + 1)]))
    error = await _raised(
        read_api(transport, _request(), policy=other),
        UrlNotAllowedError,
        f'the URL "{SHOWN}" is not allowed: its origin is not one that this client'
        " may reach",
    )
    assert "s3cret" not in str(error)
    assert error.url == SHOWN
    assert transport.requests == []


@pytest.mark.anyio
async def test_the_reader_refuses_a_url_that_breaks_the_rules() -> None:
    """A URL whose scheme is not `https` is refused before anything is sent."""
    transport = FakeTransport()
    request = _request(url="http://pubchem.ncbi.nlm.nih.gov/x?key=s3cret")
    message = (
        'the URL "http://pubchem.ncbi.nlm.nih.gov/x?key=REDACTED" is not allowed:'
        " its scheme is not https"
    )
    await _raised(
        read_api(transport, request, policy=POLICY), UrlNotAllowedError, message
    )
    assert transport.requests == []


def test_a_body_held_inside_the_reader_shows_no_byte() -> None:
    """The record of a body that arrived whole shows no byte of it."""
    served = body_module._Served(  # noqa: SLF001 - the private record's own repr
        status=200,
        headers=Headers(),
        content_encoding=IDENTITY,
        body=b"s3cret-body",
        attempts_used=1,
    )
    assert "s3cret" not in repr(served)


# The cap on the bytes as served.


@pytest.mark.anyio
async def test_a_declared_length_above_the_cap_is_refused_before_reading() -> None:
    """Not a byte of the body is read, and the error states the attempts."""
    transport = FakeTransport(
        Script(
            chunks=[bytes(SERVED_CAP + 1)],
            headers=_length(SERVED_CAP + 1),
            attempts_used=2,
        )
    )
    message = (
        f'the response from "{SHOWN}" declares a length above its cap of'
        f" {SERVED_CAP} bytes"
    )
    error = await _raised(
        read_api(transport, _request(), policy=POLICY), ResponseTooLargeError, message
    )
    assert (error.url, error.attempts_used) == (SHOWN, 2)
    assert transport.bodies[0].pulled == 0
    assert transport.open == 0


@pytest.mark.anyio
async def test_the_shipped_cap_binds_the_reader() -> None:
    """The policy's own cap on the bytes as served, read from the policy."""
    cap = PUBCHEM.numbers.api_max_served
    transport = FakeTransport(Script(chunks=[b"{}"], headers=_length(cap + 1)))
    message = (
        f'the response from "{SHOWN}" declares a length above its cap of {cap} bytes'
    )
    await _raised(
        read_api(transport, _request(), policy=PUBCHEM), ResponseTooLargeError, message
    )
    assert transport.bodies[0].pulled == 0


@pytest.mark.anyio
@pytest.mark.parametrize("declared", [True, False], ids=["declared", "no-length"])
async def test_a_body_at_the_cap_is_read(*, declared: bool) -> None:
    """The cap is the most a body may hold, with a declared length or none."""
    data = bytes(range(256)) * (SERVED_CAP // 256)
    assert len(data) == SERVED_CAP
    headers = _length(SERVED_CAP) if declared else ()
    transport = FakeTransport(Script(chunks=[data[:100], data[100:]], headers=headers))
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.served == result.decoded == data


@pytest.mark.anyio
async def test_a_body_with_no_length_is_cut_off_at_the_cap() -> None:
    """A body far longer than the cap is read up to the chunk that passes it."""
    chunk = b"x" * 1000
    transport = FakeTransport(Script(chunks=[chunk] * (4 * SERVED_CAP // len(chunk))))
    message = f'the response from "{SHOWN}" passed its cap of {SERVED_CAP} bytes'
    await _raised(
        read_api(transport, _request(), policy=POLICY), ResponseTooLargeError, message
    )
    assert transport.bodies[0].pulled == SERVED_CAP // len(chunk) + 1
    assert len(transport.requests) == 1
    assert transport.open == 0


# The length of a body.


@pytest.mark.anyio
async def test_a_body_that_runs_past_its_length_fails() -> None:
    """A body longer than its `Content-Length` is malformed."""
    transport = FakeTransport(
        Script(chunks=[b"12345678", b"9abc"], headers=_length(10))
    )
    message = f'the response from "{SHOWN}" ran past its length of 10 bytes'
    error = await _raised(
        read_api(transport, _request(attempts_left=1), policy=POLICY),
        ProtocolError,
        message,
    )
    assert error.attempts_used == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value",
    ["8", "0008", "8, 8", " 8\t", "8,8,8"],
)
async def test_a_content_length_of_one_value_is_read(value: str) -> None:
    """Leading zeros, white space, and a list of one value are one length."""
    transport = FakeTransport(
        Script(chunks=[b"12345678"], headers=[("Content-Length", value)])
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.served == b"12345678"


@pytest.mark.anyio
async def test_a_repeated_content_length_of_one_value_is_read() -> None:
    """Two fields that state the same length state one."""
    headers = (("Content-Length", "8"), ("content-length", " 8"))
    transport = FakeTransport(Script(chunks=[b"12345678"], headers=headers))
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.served == b"12345678"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "headers",
    [
        [("Content-Length", "")],
        [("Content-Length", "-8")],
        [("Content-Length", "+8")],
        [("Content-Length", "0x8")],
        [("Content-Length", "8 8")],
        [("Content-Length", "8, 9")],
        [("Content-Length", "8,")],
        [("Content-Length", "٨")],
        [("Content-Length", "8"), ("Content-Length", "9")],
        [("Content-Length", "8"), ("Content-Length", "08")],
    ],
    ids=[
        "empty",
        "negative",
        "signed",
        "hexadecimal",
        "two-numbers",
        "list",
        "list-with-empty",
        "arabic-indic-digit",
        "repeated",
        "repeated-in-another-form",
    ],
)
async def test_a_content_length_that_does_not_parse_fails(
    headers: list[tuple[str, str]],
) -> None:
    """The response is malformed, and it is not read again."""
    transport = FakeTransport(Script(chunks=[b"12345678"], headers=headers))
    message = f'the response from "{SHOWN}" states a Content-Length that does not parse'
    await _raised(
        read_api(transport, _request(), policy=POLICY), ProtocolError, message
    )
    assert transport.bodies[0].pulled == 0
    assert len(transport.requests) == 1


@pytest.mark.anyio
async def test_a_length_of_more_digits_than_the_cap_is_above_it() -> None:
    """A length too long to be a number is refused, and one padded with zeros is not."""
    huge = FakeTransport(Script(headers=[("Content-Length", "9" * 5000)]))
    message = (
        f'the response from "{SHOWN}" declares a length above its cap of'
        f" {SERVED_CAP} bytes"
    )
    await _raised(
        read_api(huge, _request(), policy=POLICY), ResponseTooLargeError, message
    )
    padded = FakeTransport(
        Script(chunks=[b"12345678"], headers=[("Content-Length", "0" * 5000 + "8")])
    )
    result = await read_api(padded, _request(), policy=POLICY)
    assert result.served == b"12345678"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "status"),
    [
        (Method.HEAD, 200),
        (Method.HEAD, 404),
        (Method.GET, 103),
        (Method.GET, 204),
        (Method.GET, 304),
    ],
)
async def test_a_response_without_content_is_neither_measured_nor_decoded(
    method: Method, status: int
) -> None:
    """Its `Content-Length` describes no body, so no cap or length applies."""
    transport = FakeTransport(
        Script(status=status, encoding=GZIP, headers=_length(SERVED_CAP * 1000))
    )
    result = await read_api(transport, _request(method=method), policy=POLICY)
    assert (result.status, result.served, result.decoded) == (status, b"", b"")


@pytest.mark.anyio
async def test_a_response_without_content_that_carries_a_body_fails() -> None:
    """A response to HEAD has a length of zero bytes."""
    transport = FakeTransport(Script(chunks=[b"x"], headers=_length(1)))
    message = f'the response from "{SHOWN}" ran past its length of 0 bytes'
    request = _request(method=Method.HEAD, attempts_left=1)
    await _raised(read_api(transport, request, policy=POLICY), ProtocolError, message)


def test_which_responses_carry_content() -> None:
    """A response to HEAD, and a 1xx, 204, or 304, carries none."""
    assert has_content(Method.GET, 200)
    assert has_content(Method.POST, 201)
    assert has_content(Method.GET, 205)
    assert has_content(Method.GET, 404)
    assert not has_content(Method.HEAD, 200)
    assert not has_content(Method.GET, 100)
    assert not has_content(Method.GET, 199)
    assert not has_content(Method.GET, 204)
    assert not has_content(Method.GET, 304)


# Reading again a body that breaks off.


type Broken = ConnectFailedError | PhaseTimeoutError | ProtocolError
"""A failure in the middle of a body after which the reader reads it again."""


def _broken(kind: type[Broken]) -> Broken:
    return kind("the body broke off", url=SHOWN)


def test_the_failures_that_are_read_again() -> None:
    """A connection that breaks, a read that times out, and a malformed body."""
    assert (ConnectFailedError, PhaseTimeoutError, ProtocolError) == BROKEN_BODY


@pytest.mark.anyio
@pytest.mark.parametrize("kind", BROKEN_BODY)
async def test_a_body_that_breaks_off_is_read_again_from_the_start(
    kind: type[Broken],
) -> None:
    """The request is sent again with the attempts left, and nothing else changes."""
    transport = FakeTransport(
        Script(chunks=[b"1234"], then=_broken(kind), attempts_used=3),
        Script(chunks=[b"12345678"], attempts_used=1),
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert (result.served, result.attempts_used) == (b"12345678", 4)
    first, second = transport.requests
    assert second == replace(first, attempts_left=MAX_ATTEMPTS - 3)
    assert transport.open == 0


@pytest.mark.anyio
async def test_a_body_short_of_its_length_is_read_again() -> None:
    """A body that ends early has broken off, and the call's count goes on."""
    transport = FakeTransport(
        Script(chunks=[b"1234"], headers=_length(8), attempts_used=2),
        Script(chunks=[b"1234"], headers=_length(8), attempts_used=1),
        Script(chunks=[b"12345678"], headers=_length(8), attempts_used=1),
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert (result.served, result.attempts_used) == (b"12345678", 4)
    assert [request.attempts_left for request in transport.requests] == [5, 3, 2]


@pytest.mark.anyio
async def test_a_body_short_of_its_length_fails_once_no_attempt_is_left() -> None:
    """The last failure is raised, with every attempt of the call."""
    transport = FakeTransport(
        Script(chunks=[b"1234"], headers=_length(8), attempts_used=1),
        Script(chunks=[b"123"], headers=_length(8), attempts_used=1),
    )
    message = f'the response from "{SHOWN}" ended after 3 of its 8 bytes'
    error = await _raised(
        read_api(transport, _request(attempts_left=2), policy=POLICY),
        ProtocolError,
        message,
    )
    assert error.attempts_used == 2
    assert [request.attempts_left for request in transport.requests] == [2, 1]
    assert transport.open == 0


@pytest.mark.anyio
@pytest.mark.parametrize("kind", BROKEN_BODY)
async def test_a_failure_of_the_transport_states_every_attempt_of_the_call(
    kind: type[Broken],
) -> None:
    """The transport's error is raised with the call's count, and kept as its cause."""
    last = _broken(kind)
    transport = FakeTransport(
        Script(chunks=[b"1234"], then=_broken(kind), attempts_used=4),
        Script(chunks=[b"1234"], then=last, attempts_used=1),
    )
    error = await _raised(
        read_api(transport, _request(), policy=POLICY), kind, "the body broke off"
    )
    assert error.attempts_used == MAX_ATTEMPTS
    assert error.__cause__ is last
    assert transport.open == 0


@pytest.mark.anyio
async def test_a_failure_that_ends_the_call_is_not_read_again() -> None:
    """A deadline that passes in the middle of a body ends the call."""
    deadline = DeadlineExceededError("the deadline passed", url=SHOWN, attempts_used=1)
    transport = FakeTransport(Script(chunks=[b"1234"], then=deadline))
    error = await _raised(
        read_api(transport, _request(), policy=POLICY),
        DeadlineExceededError,
        "the deadline passed",
    )
    assert error is deadline
    assert len(transport.requests) == 1


@pytest.mark.anyio
async def test_a_failure_after_a_broken_read_states_every_attempt() -> None:
    """The attempts of the reads that broke off are added to those it states."""
    deadline = DeadlineExceededError("the deadline passed", url=SHOWN, attempts_used=1)
    transport = FakeTransport(
        Script(chunks=[b"1234"], headers=_length(8), attempts_used=2),
        Script(chunks=[b"1234"], then=deadline, attempts_used=1),
    )
    error = await _raised(
        read_api(transport, _request(), policy=POLICY),
        DeadlineExceededError,
        "the deadline passed",
    )
    assert error.attempts_used == 3
    assert error.__cause__ is deadline
    assert len(transport.requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("reads_only", [False, True])
async def test_a_post_is_read_again_only_when_it_only_reads(
    *, reads_only: bool
) -> None:
    """Sending again a POST that does not only read could repeat what it does."""
    post = _request(method=Method.POST, body=b"cid=2244", reads_only=reads_only)
    transport = FakeTransport(
        Script(chunks=[b"1234"], then=_broken(ConnectFailedError)),
        Script(chunks=[b"12345678"]),
    )
    if reads_only:
        result = await read_api(transport, post, policy=POLICY)
        assert result.served == b"12345678"
        assert transport.requests[1] == replace(post, attempts_left=MAX_ATTEMPTS - 1)
    else:
        error = await _raised(
            read_api(transport, post, policy=POLICY),
            ConnectFailedError,
            "the body broke off",
        )
        assert error.attempts_used == 1
        assert len(transport.requests) == 1


@pytest.mark.anyio
async def test_an_error_before_the_first_response_passes_unchanged() -> None:
    """The polite client has already counted the attempts it states."""
    refused = CircuitOpenError("the breaker is open", attempts_used=0)
    transport = FakeTransport(Script(refused=refused))
    error = await _raised(
        read_api(transport, _request(), policy=POLICY),
        CircuitOpenError,
        "the breaker is open",
    )
    assert error is refused


@pytest.mark.anyio
@pytest.mark.parametrize(("stated", "total"), [(0, 2), (2, 4)])
async def test_an_error_before_a_later_response_states_every_attempt(
    stated: int, total: int
) -> None:
    """The attempts that the broken reads used are added to those it states."""
    refused = CircuitOpenError("the breaker is open", attempts_used=stated)
    transport = FakeTransport(
        Script(chunks=[b"1234"], headers=_length(8), attempts_used=2),
        Script(refused=refused),
    )
    error = await _raised(
        read_api(transport, _request(), policy=POLICY),
        CircuitOpenError,
        "the breaker is open",
    )
    assert error.attempts_used == total
    assert error.__cause__ is refused


# Gzip, through the pure core's decoder.


@pytest.mark.anyio
async def test_a_gzip_body_is_decoded_in_a_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The event loop moves the bytes, and a worker thread decodes them."""
    loop_thread = threading.get_ident()
    threads: list[int] = []

    def watched(chunks: Iterable[bytes], sink: Callable[[bytes], object]) -> None:
        threads.append(threading.get_ident())
        decode_gzip(chunks, sink)

    monkeypatch.setattr(body_module, "decode_gzip", watched)
    transport = FakeTransport(Script(chunks=[_members(b"data")], encoding=GZIP))
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.decoded == b"data"
    assert len(threads) == 1
    assert threads[0] != loop_thread


@pytest.mark.anyio
async def test_a_bomb_stops_at_the_decoded_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decoding ends within one step of the cap, far short of the whole."""
    policy = _policy(served=1 << 20, decoded=OUTPUT_LIMIT)
    cap = policy.numbers.api_max_decoded
    bomb = b"".join([gzip.compress(bytes(4 * OUTPUT_LIMIT), 9, mtime=0)] * 16)
    assert len(bomb) <= policy.numbers.api_max_served
    handed: list[int] = []

    def counted(chunks: Iterable[bytes], sink: Callable[[bytes], object]) -> None:
        def counting(data: bytes) -> None:
            handed.append(len(data))
            sink(data)

        decode_gzip(chunks, counting)

    monkeypatch.setattr(body_module, "decode_gzip", counted)
    transport = FakeTransport(Script(chunks=[bomb], encoding=GZIP, attempts_used=2))
    message = f'the response from "{SHOWN}" decodes to more than its cap of {cap} bytes'
    error = await _raised(
        read_api(transport, _request(), policy=policy), ResponseTooLargeError, message
    )
    assert error.attempts_used == 2
    assert cap < sum(handed) <= cap + OUTPUT_LIMIT
    assert len(transport.requests) == 1


@pytest.mark.anyio
async def test_a_body_at_the_decoded_cap_is_read() -> None:
    """The decoded cap is the most a decoded body may hold."""
    policy = _policy(served=SERVED_CAP, decoded=SERVED_CAP * 3)
    data = bytes(policy.numbers.api_max_decoded)
    transport = FakeTransport(Script(chunks=[_members(data)], encoding=GZIP))
    result = await read_api(transport, _request(), policy=policy)
    assert result.decoded == data


LOW_DECODED = _policy(served=SERVED_CAP, decoded=100)
"""A policy whose decoded cap is below its served cap."""


@pytest.mark.anyio
async def test_an_identity_length_above_the_decoded_cap_is_refused() -> None:
    """A body that is its own decoded form is held to the smaller cap, unread."""
    cap = LOW_DECODED.numbers.api_max_decoded
    assert cap < LOW_DECODED.numbers.api_max_served
    transport = FakeTransport(
        Script(chunks=[bytes(cap)] * 10, headers=_length(10 * cap))
    )
    message = (
        f'the response from "{SHOWN}" declares a length above its cap of {cap} bytes'
    )
    await _raised(
        read_api(transport, _request(), policy=LOW_DECODED),
        ResponseTooLargeError,
        message,
    )
    assert transport.bodies[0].pulled == 0


@pytest.mark.anyio
async def test_an_identity_body_stops_at_the_decoded_cap_as_it_arrives() -> None:
    """With no length, the body is cut off at the chunk that passes the smaller cap."""
    cap = LOW_DECODED.numbers.api_max_decoded
    transport = FakeTransport(Script(chunks=[bytes(cap // 2)] * 10))
    message = f'the response from "{SHOWN}" passed its cap of {cap} bytes'
    await _raised(
        read_api(transport, _request(), policy=LOW_DECODED),
        ResponseTooLargeError,
        message,
    )
    assert transport.bodies[0].pulled == 3
    assert transport.open == 0


@pytest.mark.anyio
async def test_an_identity_body_at_the_decoded_cap_is_read() -> None:
    """The smaller cap is the most an identity body may hold."""
    cap = LOW_DECODED.numbers.api_max_decoded
    transport = FakeTransport(Script(chunks=[bytes(cap)], headers=_length(cap)))
    result = await read_api(transport, _request(), policy=LOW_DECODED)
    assert result.served == result.decoded == bytes(cap)


@pytest.mark.anyio
async def test_a_gzip_body_meets_the_decoded_cap_once_decoded() -> None:
    """Its bytes as served may pass the decoded cap; its decoded bytes may not."""
    cap = LOW_DECODED.numbers.api_max_decoded
    data = bytes(range(cap - 10))
    stored = gzip.compress(data, 0, mtime=0)
    assert cap < len(stored) <= LOW_DECODED.numbers.api_max_served
    transport = FakeTransport(Script(chunks=[stored], encoding=GZIP))
    result = await read_api(transport, _request(), policy=LOW_DECODED)
    assert result.decoded == data
    transport = FakeTransport(Script(chunks=[_members(bytes(cap + 1))], encoding=GZIP))
    message = f'the response from "{SHOWN}" decodes to more than its cap of {cap} bytes'
    await _raised(
        read_api(transport, _request(), policy=LOW_DECODED),
        ResponseTooLargeError,
        message,
    )


def _gzip_message(data: bytes) -> str:
    # What the pure core's decoder says of the same bytes.
    with pytest.raises(InvalidGzipError) as caught:
        decode_gzip([data], lambda _: None)
    return str(caught.value)


REJECTED_VECTORS = [
    vector
    for vector in load_vectors()
    if vector["id"].startswith("art-gzip-") and "rejected" in vector
]
"""The gzip files that "Artifacts" in the lock specification rejects."""

FIRST = gzip.compress(b"first member\n", mtime=0)

BAD_GZIP = {
    "trailing-junk": FIRST + b"JUNK",
    "zero-padding": FIRST + bytes(512),
    "truncated-member": FIRST[:-6],
    "empty": b"",
    "not-gzip": b'{"a": 1}',
    **{
        vector["id"]: bytes.fromhex(vector["input"]["raw_bytes_hex"])
        for vector in REJECTED_VECTORS
    },
}
"""Gzip bodies that do not decode: the files on which decoders in common use
disagree, an empty body, a body that is not gzip, and the vectors."""


@pytest.mark.anyio
@pytest.mark.parametrize("data", BAD_GZIP.values(), ids=BAD_GZIP.keys())
async def test_a_gzip_body_that_does_not_decode_is_upstream_data(data: bytes) -> None:
    """The reader rejects exactly what the core rejects, and marks it as fetched."""
    transport = FakeTransport(
        Script(chunks=[data], encoding=GZIP, headers=_length(len(data)))
    )
    error = await _raised(
        read_api(transport, _request(), policy=POLICY),
        InvalidGzipError,
        _gzip_message(data),
    )
    assert error.origin is Origin.UPSTREAM
    assert len(transport.requests) == 1
    assert transport.open == 0


def test_the_bodies_that_do_not_decode_are_all_here() -> None:
    """Five of the reader's own and the eleven vectors."""
    assert len(REJECTED_VECTORS) == 11
    assert len(BAD_GZIP) == 16


@pytest.mark.anyio
async def test_two_members_decode_to_both() -> None:
    """A decoder that stops after the first member would get another answer."""
    served = FIRST + gzip.compress(b"second member\n", mtime=0)
    transport = FakeTransport(Script(chunks=[served], encoding=GZIP))
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.decoded == b"first member\nsecond member\n"


@pytest.mark.anyio
@given(
    st.lists(st.binary(max_size=300), min_size=1, max_size=4),
    st.integers(0, 9),
    st.lists(st.integers(0, 10_000), max_size=8),
)
async def test_the_reader_decodes_what_the_standard_library_decodes(
    parts: list[bytes], level: int, cuts: list[int]
) -> None:
    """Valid gzip in chunks split anywhere decodes to what `gzip` gives."""
    served = b"".join(gzip.compress(part, level, mtime=0) for part in parts)
    edges = sorted({0, len(served), *(cut % (len(served) + 1) for cut in cuts)})
    chunks = [served[start:end] for start, end in itertools.pairwise(edges)]
    transport = FakeTransport(
        Script(chunks=chunks, encoding=GZIP, headers=_length(len(served)))
    )
    result = await read_api(transport, _request(), policy=POLICY)
    assert result.served == served
    assert result.decoded == gzip.decompress(served)


@pytest.mark.anyio
@pytest.mark.parametrize("poll", ["piece", "step"])
async def test_decoding_stops_at_its_next_poll_once_canceled(
    monkeypatch: pytest.MonkeyPatch, poll: str
) -> None:
    """The thread polls for cancellation at each piece it is fed and each step."""
    canceled = anyio.get_cancelled_exc_class()
    policy = _policy(served=4 * INPUT_LIMIT, decoded=4 * INPUT_LIMIT)
    seen: list[str] = []
    scope = anyio.CancelScope()
    first_taken = anyio.Event()
    # Another task cancels the scope while the reader's task waits on the
    # thread, as a deadline would. On trio, a cancel made from the waiting task
    # itself, through `from_thread.run_sync`, reaches the thread's poll only
    # once that task waits again, which the thread can outrun.
    canceled_while_waiting = threading.Event()

    async def cancel_after_the_first_piece() -> None:
        await first_taken.wait()
        scope.cancel()
        canceled_while_waiting.set()

    def stepped(chunks: Iterable[bytes], sink: Callable[[bytes], object]) -> None:
        pieces = iter(chunks)
        next(pieces)
        from_thread.run_sync(first_taken.set)
        canceled_while_waiting.wait()
        try:
            if poll == "piece":
                next(pieces)
            else:
                sink(b"")
        except canceled:
            seen.append("stopped")
            raise
        seen.append("went on")

    monkeypatch.setattr(body_module, "decode_gzip", stepped)
    transport = FakeTransport(Script(chunks=[bytes(2 * INPUT_LIMIT)], encoding=GZIP))
    async with anyio.create_task_group() as group:
        group.start_soon(cancel_after_the_first_piece)
        with scope:
            await read_api(transport, _request(), policy=policy)
        # A reader that never reached the decoder must fail the test, not leave
        # the canceling task waiting for a piece that is never taken.
        group.cancel_scope.cancel()
    assert scope.cancelled_caught
    assert seen == ["stopped"]


# A file download's body, under its caller's cap.


def _file_response(script: Script) -> tuple[Request, Response, FakeBody]:
    request = _request(response_class=ResponseClass.FILE, deadline=600.0)
    body = FakeBody(script)
    response = Response(
        status=script.status,
        headers=Headers(script.headers),
        content_encoding=IDENTITY,
        body=body,
        attempts_used=script.attempts_used,
        url=request.url,
    )
    return request, response, body


@pytest.mark.anyio
async def test_a_download_is_counted_against_its_callers_cap() -> None:
    """The body is handed on unchanged, chunk by chunk."""
    request, response, _ = _file_response(
        Script(chunks=[b"12345", b"67890"], headers=_length(10))
    )
    body = limit_body(request, response, limit=10)
    assert [chunk async for chunk in body] == [b"12345", b"67890"]
    assert body.received == 10


@pytest.mark.anyio
async def test_a_download_above_its_callers_cap_is_refused_before_reading() -> None:
    """A declared length above the cap, with the call's whole count."""
    request, response, fake = _file_response(
        Script(chunks=[bytes(11)], headers=_length(11), attempts_used=2)
    )
    message = f'the response from "{SHOWN}" declares a length above its cap of 10 bytes'
    with raises_exactly(ResponseTooLargeError, message):
        limit_body(request, response, limit=10, earlier_attempts=1)
    assert fake.pulled == 0


@pytest.mark.anyio
async def test_a_download_shorter_than_its_length_fails() -> None:
    """The error states the call's attempts, those before this request included."""
    request, response, _ = _file_response(
        Script(chunks=[b"12345"], headers=_length(10), attempts_used=2)
    )
    body = limit_body(request, response, limit=100, earlier_attempts=1)
    assert body.attempts_used == 3
    message = f'the response from "{SHOWN}" ended after 5 of its 10 bytes'
    chunks: list[bytes] = []

    async def read() -> None:
        chunks.extend([chunk async for chunk in body])

    error = await _raised(read(), ProtocolError, message)
    assert (error.url, error.attempts_used) == (SHOWN, 3)


@pytest.mark.anyio
async def test_a_download_with_no_length_is_cut_off_at_its_callers_cap() -> None:
    """The chunk that passes the cap is not handed on."""
    request, response, fake = _file_response(Script(chunks=[b"abc"] * 100))
    body = limit_body(request, response, limit=10)
    handed: list[bytes] = []
    message = f'the response from "{SHOWN}" passed its cap of 10 bytes'

    async def read() -> None:
        while True:
            handed.append(await anext(body))

    await _raised(read(), ResponseTooLargeError, message)
    assert handed == [b"abc"] * 3
    assert fake.pulled == 4


@pytest.mark.parametrize("limit", [-1, 1.5, True, "10", None])
def test_a_cap_is_a_whole_number_of_bytes(limit: object) -> None:
    """A cap of any other kind is a defect in the caller."""
    request, response, _ = _file_response(Script())
    message = "a body's cap and length are whole numbers of bytes, zero or more"
    with raises_exactly(InternalError, message):
        limit_body(request, response, limit=untyped(limit))
    with raises_exactly(InternalError, message):
        LimitedBody(FakeBody(Script()), limit=untyped(limit), length=None, url=SHOWN)


@pytest.mark.parametrize("length", [-1, 1.5, True, "10"])
def test_a_length_is_a_whole_number_of_bytes(length: object) -> None:
    """A length of any other kind is a defect in the caller."""
    message = "a body's cap and length are whole numbers of bytes, zero or more"
    with raises_exactly(InternalError, message):
        LimitedBody(FakeBody(Script()), limit=10, length=untyped(length), url=SHOWN)


def test_a_length_above_the_cap_is_refused_when_the_body_is_made() -> None:
    """Any iterator of bytes is held to the same caps."""
    message = f'the response from "{SHOWN}" declares a length above its cap of 10 bytes'
    with raises_exactly(ResponseTooLargeError, message):
        LimitedBody(FakeBody(Script()), limit=10, length=11, url=SHOWN)


@pytest.mark.anyio
async def test_a_chunk_of_a_body_is_bytes() -> None:
    """Text from a transport is a defect in the transport."""
    body = LimitedBody(
        FakeBody(Script(chunks=[untyped("text")])), limit=10, length=None, url=SHOWN
    )
    message = "expected bytes as a body chunk, not str"

    async def read() -> None:
        await anext(body)

    await _raised(read(), InternalError, message)


@pytest.mark.anyio
async def test_a_policy_names_the_query_values_that_errors_may_show() -> None:
    """A parameter that the policy marks safe keeps its value in the message."""
    policy = POLICY.model_copy(update={"safe_params": frozenset({"page"})})
    transport = FakeTransport(Script(chunks=[b"x" * 1000] * 10))
    shown = SHOWN.replace("page=REDACTED", "page=2")
    message = f'the response from "{shown}" passed its cap of {SERVED_CAP} bytes'
    await _raised(
        read_api(transport, _request(), policy=policy), ResponseTooLargeError, message
    )

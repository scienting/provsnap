# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The download's checks of its caller, its sink, and the heads it reads.

These tests need no server: a scripted transport hands the download each
response exactly as a test writes it, heads that an HTTP library would refuse
on its own included, so that the download's own reading of them is pinned.
They run on asyncio and on trio. Every negative test names the exact error
class and the whole message.
"""

import hashlib
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import override

import anyio
import pytest
from exact_errors import raises_exactly, untyped

from fakes.partial import Appended, InMemoryPartial, ReadBack, StartedOver
from fault.harness import HANG_GUARD, eventually
from fault.scenarios import seeded_bytes, strong_etag, weak_etag
from provsnap._core.artifacts import INPUT_LIMIT
from provsnap._core.errors import InternalError
from provsnap._net.download import Downloaded, FileHead, download, url_sha256
from provsnap._net.errors import (
    NetworkError,
    ProtocolError,
    RedactedUrl,
    ResponseTooLargeError,
    RetriesExhaustedError,
    UrlNotAllowedError,
)
from provsnap._net.policy import (
    DEFAULT,
    GroupPolicy,
    Host,
    HostKind,
    ResumeRule,
)
from provsnap._net.urls import parse_url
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

pytestmark = pytest.mark.anyio

URL = "https://files.example.org/data/f.bin"
KEY = url_sha256(URL)
CONTENT = seeded_bytes("a scripted file", 3000)
ETAG = strong_etag("s1")
LIMIT = 1 << 20
DEADLINE = 60.0
CUT = 1000
POLICY = GroupPolicy(
    name="example-files",
    hosts=(
        Host(
            host="files.example.org", kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG
        ),
    ),
    rate=DEFAULT.rate,
    connections=DEFAULT.connections,
)


@dataclass(frozen=True, slots=True)
class _Answer:
    """A response as a scripted transport hands it on.

    Attributes:
        status: The status.
        headers: The header fields, as given.
        chunks: The body's chunks.
        breaks: Whether the body breaks off after its chunks, as one cut short
            does.
        hangs: Whether the body then waits for more without end, as one whose
            server holds its connection does.
    """

    status: int
    headers: tuple[tuple[str, str], ...]
    chunks: tuple[bytes, ...] = ()
    breaks: bool = False
    hangs: bool = False


def _whole(length: str = str(len(CONTENT))) -> _Answer:
    return _Answer(200, (("ETag", ETAG), ("Content-Length", length)), (CONTENT,))


class _Scripted:
    """A transport that answers each request with the next of its answers."""

    def __init__(self, *answers: _Answer) -> None:
        self._answers = answers
        self.requests: list[Request] = []

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        self.requests.append(request)
        answer = self._answers[len(self.requests) - 1]
        yield Response(
            status=answer.status,
            headers=Headers(answer.headers),
            content_encoding=ContentEncoding.IDENTITY,
            body=self._body(answer),
            attempts_used=1,
            url=parse_url(request.url, POLICY.origins).text,
        )

    async def _body(self, answer: _Answer) -> AsyncIterator[bytes]:
        for chunk in answer.chunks:
            yield chunk
        if answer.breaks:
            msg = f'the response to "{URL}" broke the HTTP protocol'
            raise ProtocolError(msg, url=RedactedUrl(URL))
        if answer.hangs:
            await anyio.sleep_forever()


class _ScopedResponses:
    """A transport that holds a scope of its own while a response is open.

    As the polite client holds one for the call's deadline, it enters a
    cancel scope when it hands a response over and leaves it when the
    response's context exits. A caller that exits that context inside a scope
    of its own corrupts the stack. It closes the response shielded, as
    the client and the transport do, after one more step on the loop.
    """

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        self.closed = 0

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as response:
            with anyio.CancelScope():
                try:
                    yield response
                finally:
                    with anyio.CancelScope(shield=True):
                        await anyio.lowlevel.checkpoint()
                        self.closed += 1


class _CancelingSink(InMemoryPartial):
    """A sink whose first append cancels the download, from its worker thread."""

    def __init__(self) -> None:
        super().__init__()
        self.scope: anyio.CancelScope | None = None

    @override
    def append(self, data: bytes) -> None:
        first = not any(isinstance(call, Appended) for call in self.calls)
        super().append(data)
        if first and self.scope is not None:
            anyio.from_thread.run_sync(self.scope.cancel)


def _request(
    *,
    url: str = URL,
    method: Method = Method.GET,
    response_class: ResponseClass = ResponseClass.FILE,
    headers: tuple[tuple[str, str], ...] = (),
    deadline: float | None = DEADLINE,
) -> Request:
    return Request(
        method=method,
        url=url,
        response_class=response_class,
        reads_only=method is Method.POST,
        body=b"" if method is Method.POST else None,
        headers=Headers(headers),
        deadline=deadline,
    )


async def _download(  # noqa: PLR0913 - the download's parts, each a keyword
    transport: Transport,
    sink: InMemoryPartial,
    *,
    request: Request | None = None,
    policy: GroupPolicy = POLICY,
    limit: int = LIMIT,
    partial: FileHead | None = None,
    seen: list[NetworkError] | None = None,
) -> Downloaded:
    try:
        with anyio.fail_after(HANG_GUARD):
            return await download(
                transport,
                request or _request(),
                policy=policy,
                sink=sink,
                limit=limit,
                partial=partial,
            )
    except NetworkError as error:
        if seen is not None:
            seen.append(error)
        raise


async def _revalidate(
    transport: Transport,
    sink: InMemoryPartial,
    *,
    etag: str,
    request: Request | None = None,
) -> Downloaded | NotModified:
    with anyio.fail_after(HANG_GUARD):
        return await download(
            transport,
            request or _request(),
            policy=POLICY,
            sink=sink,
            limit=LIMIT,
            revalidate=etag,
        )


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _not_modified(*etags: str) -> _Answer:
    return _Answer(304, tuple(("ETag", etag) for etag in etags))


# The caller's request and cap


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (
            _request(response_class=ResponseClass.API),
            "a download takes a file request, not one of class api",
        ),
        (
            _request(method=Method.HEAD),
            "a download sends a GET request, not a HEAD one",
        ),
        (
            _request(method=Method.POST),
            "a download sends a GET request, not a POST one",
        ),
        (
            _request(deadline=None),
            "a download's request carries its deadline, since a download has none",
        ),
        (
            _request(headers=(("Range", "bytes=0-"),)),
            "a download sets the Range header itself",
        ),
        (
            _request(headers=(("Accept", "*/*"), ("if-range", ETAG))),
            "a download sets the if-range header itself",
        ),
        (
            _request(headers=(("If-None-Match", ETAG),)),
            "a download sets the If-None-Match header itself",
        ),
    ],
    ids=["api", "head", "post", "no-deadline", "range", "if-range", "if-none-match"],
)
async def test_a_request_that_is_no_download_is_refused(
    request_: Request, message: str
) -> None:
    """Misuse by the caller is refused before anything is sent."""
    transport = _Scripted()
    sink = InMemoryPartial()
    with raises_exactly(InternalError, message):
        await _download(transport, sink, request=request_)
    assert transport.requests == []
    assert sink.calls == ()


@pytest.mark.parametrize("limit", [-1, untyped(1.5), untyped(value=True)])
async def test_a_cap_that_is_no_count_of_bytes_is_refused(limit: int) -> None:
    """A download's cap is the caller's, and it must be a count of bytes."""
    transport = _Scripted()
    with raises_exactly(
        InternalError, "a download's cap is a whole number of bytes, zero or more"
    ):
        await _download(transport, InMemoryPartial(), limit=limit)
    assert transport.requests == []


async def test_a_url_outside_the_policy_is_refused() -> None:
    """Only the group's own origins are read with its rules."""
    url = "https://elsewhere.example.org/f.bin?key=secret"
    shown = "https://elsewhere.example.org/f.bin?key=REDACTED"
    transport = _Scripted()
    with raises_exactly(
        UrlNotAllowedError,
        f'the URL "{shown}" is not allowed: its origin is not one that this client'
        " may reach",
    ):
        await _download(transport, InMemoryPartial(), request=_request(url=url))
    assert transport.requests == []


# The sink


class _MiscountingSink:
    """A sink that says it holds what it was given, which the download asks first."""

    def __init__(self, held: object) -> None:
        self._said = held

    def held(self) -> object:
        return self._said


class _ShortReadingSink(InMemoryPartial):
    """A sink that reads back less than it holds."""

    @override
    def read_back(self) -> Iterator[bytes]:
        return iter([self.data[:-1]])


class _TextReadingSink(InMemoryPartial):
    """A sink that reads back text, not bytes."""

    @override
    def read_back(self) -> Iterator[bytes]:
        return iter([untyped("text")])


@pytest.mark.parametrize("held", [-1, "3", 2.0])
async def test_a_sink_that_miscounts_its_bytes_is_refused(held: object) -> None:
    """The count of bytes held is checked before it starts a range."""
    transport = _Scripted()
    with raises_exactly(
        InternalError, "a download sink holds a whole number of bytes, zero or more"
    ):
        await _download(transport, untyped(_MiscountingSink(held)))
    assert transport.requests == []


@pytest.mark.parametrize(
    ("sink_class", "message"),
    [
        (
            _ShortReadingSink,
            f"a download sink that holds {CUT} bytes read back {CUT - 1}",
        ),
        (
            _TextReadingSink,
            "expected bytes read back from a download sink, not str",
        ),
    ],
    ids=["short", "text"],
)
async def test_a_sink_that_reads_back_wrongly_is_refused(
    sink_class: type[InMemoryPartial], message: str
) -> None:
    """The partial is hashed again before a resume, and must match its count."""
    transport = _Scripted()
    head = FileHead(url_sha256=KEY, length=len(CONTENT), etag=ETAG)
    with raises_exactly(InternalError, message):
        await _download(transport, sink_class(CONTENT[:CUT]), partial=head)
    assert transport.requests == []


# The heads that a download reads


@pytest.mark.parametrize("length", ["3000, 3000", "0003000", " 3000 "])
async def test_a_length_stated_in_more_than_one_way_is_read(length: str) -> None:
    """A list of one length, leading zeros, and white space read as the length."""
    transport = _Scripted(_whole(length))
    sink = InMemoryPartial()
    result = await _download(transport, sink)
    assert (result.size, result.raw_sha256) == (len(CONTENT), _digest(CONTENT))
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize("length", ["3000, 3001", "three thousand", "-3000", ""])
async def test_a_length_that_does_not_parse_is_a_protocol_error(length: str) -> None:
    """Two lengths, or one that is not a count, describe no file."""
    transport = _Scripted(_whole(length))
    sink = InMemoryPartial()
    seen: list[NetworkError] = []
    with raises_exactly(
        ProtocolError,
        f'the response from "{URL}" states a Content-Length that does not parse',
    ):
        await _download(transport, sink, seen=seen)
    assert seen[0].attempts_used == 1
    assert sink.calls == ()


@pytest.mark.parametrize(
    ("length", "limit"),
    [("1" + "0" * 40, LIMIT), ("101", 100), ("101", 99)],
    ids=["digits", "equal-digits", "more-digits"],
)
async def test_a_length_above_the_cap_is_refused_unread(
    length: str, limit: int
) -> None:
    """A length longer than the cap is never handed to `int`."""
    transport = _Scripted(_whole(length))
    sink = InMemoryPartial()
    with raises_exactly(
        ResponseTooLargeError,
        f'the response from "{URL}" declares a length above its cap of {limit} bytes',
    ):
        await _download(transport, sink, limit=limit)
    assert sink.calls == ()


def _cut_answer() -> _Answer:
    return _Answer(
        200,
        (("ETag", f" {ETAG}\t"), ("Content-Length", str(len(CONTENT)))),
        (CONTENT[:CUT],),
        breaks=True,
    )


def _part(*headers: tuple[str, str]) -> _Answer:
    return _Answer(206, (("ETag", ETAG), *headers), (CONTENT[CUT:],))


@pytest.mark.parametrize("unit", ["bytes", "Bytes", "BYTES"])
async def test_a_206_written_with_leading_zeros_continues_the_file(unit: str) -> None:
    """Numbers are compared by value, the range unit without regard to case."""
    content_range = f"{unit} 0{CUT}-0{len(CONTENT) - 1}/00{len(CONTENT)}"
    part = _part(
        ("Content-Range", f"\t{content_range} "),
        ("Content-Length", f"0{len(CONTENT) - CUT}"),
    )
    transport = _Scripted(_cut_answer(), part)
    sink = InMemoryPartial()
    result = await _download(transport, sink)
    first, second = transport.requests
    assert "Range" not in first.headers
    assert second.headers.get("Range") == f"bytes={CUT}-"
    assert second.headers.get("If-Range") == ETAG
    assert result.head == FileHead(url_sha256=KEY, length=len(CONTENT), etag=ETAG)
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 0)
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "lengths",
    [
        ("many",),
        (f"{len(CONTENT) - CUT}, {len(CONTENT) - CUT + 1}",),
        (f"{len(CONTENT) - CUT + 1}", f"{len(CONTENT) - CUT}"),
    ],
    ids=["not-a-count", "two-in-one-field", "two-fields"],
)
async def test_a_206_whose_length_does_not_parse_restarts(
    lengths: tuple[str, ...],
) -> None:
    """A part whose own length is unclear does not continue the file.

    Each case of two lengths holds the right one, so that only the refusal of
    a second length, whichever is read first, restarts the file.
    """
    content_range = f"bytes {CUT}-{len(CONTENT) - 1}/{len(CONTENT)}"
    part = _part(
        ("Content-Range", content_range),
        *(("Content-Length", length) for length in lengths),
    )
    transport = _Scripted(_cut_answer(), part, _whole())
    sink = InMemoryPartial()
    result = await _download(transport, sink)
    assert [request.headers.get("Range") for request in transport.requests] == [
        None,
        f"bytes={CUT}-",
        None,
    ]
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert sink.promote(result) == CONTENT


async def test_a_response_is_exited_in_the_scope_it_was_entered_in() -> None:
    """A transport that holds a scope while its response is open is left intact."""
    transport = _ScopedResponses(_Scripted(_whole()))
    sink = InMemoryPartial()
    result = await _download(transport, sink)
    assert transport.closed == 1
    assert result.raw_sha256 == _digest(CONTENT)
    assert sink.promote(result) == CONTENT


async def test_a_canceled_download_is_unwound_by_its_cancellation() -> None:
    """The cancel ends the download, and the transport's own close still runs."""
    held = _Answer(
        200,
        (("ETag", ETAG), ("Content-Length", str(len(CONTENT)))),
        (CONTENT[:CUT],),
        hangs=True,
    )
    transport = _ScopedResponses(_Scripted(held))
    sink = InMemoryPartial()
    seen: list[type[BaseException]] = []
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as group:

            async def cancel_once_bytes_came() -> None:
                await eventually(lambda: sink.held() == CUT)
                scope.cancel()

            group.start_soon(cancel_once_bytes_came)
            try:
                await _download(transport, sink)
            except BaseException as error:
                seen.append(type(error))
                raise
    assert scope.cancelled_caught
    assert seen == [anyio.get_cancelled_exc_class()]
    assert transport.closed == 1
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None


async def test_a_worker_thread_stops_at_its_next_poll_once_canceled() -> None:
    """A large chunk is written a piece at a time, with a poll before each."""
    content = seeded_bytes("a large scripted file", 3 * INPUT_LIMIT + 5)
    whole = _Answer(
        200, (("ETag", ETAG), ("Content-Length", str(len(content)))), (content,)
    )
    sink = _CancelingSink()
    with anyio.CancelScope() as scope:
        sink.scope = scope
        await _download(_Scripted(whole), sink)
    assert scope.cancelled_caught
    appended = [call.size for call in sink.calls if isinstance(call, Appended)]
    assert appended == [INPUT_LIMIT]
    assert sink.promoted is None


async def test_the_sink_is_started_over_first_and_read_back_to_resume() -> None:
    """The order of the sink's calls over a resume that a scripted host answers."""
    content_range = f"bytes {CUT}-{len(CONTENT) - 1}/{len(CONTENT)}"
    transport = _Scripted(_cut_answer(), _part(("Content-Range", content_range)))
    sink = InMemoryPartial(piece=300)
    result = await _download(transport, sink)
    head = FileHead(url_sha256=KEY, length=len(CONTENT), etag=ETAG)
    assert sink.calls[0] == StartedOver(head, 0)
    assert ReadBack(CUT) in sink.calls
    assert sink.promote(result) == CONTENT


# Revalidation


@pytest.mark.parametrize("etag", [untyped(5), untyped(ETAG.encode())])
async def test_an_etag_to_revalidate_with_that_is_no_text_is_refused(
    etag: str,
) -> None:
    """Misuse by the caller is refused before anything is sent."""
    transport = _Scripted()
    sink = InMemoryPartial()
    name = type(etag).__name__
    with raises_exactly(InternalError, f"expected an ETag as text or None, not {name}"):
        await _revalidate(transport, sink, etag=etag)
    assert transport.requests == []
    assert sink.calls == ()


@pytest.mark.parametrize("stated", [ETAG, f" {ETAG}\t"], ids=["bare", "spaced"])
async def test_a_304_that_states_the_etag_sent_is_not_modified(stated: str) -> None:
    """The ETag is read as in a 206, without the whitespace around it."""
    transport = _Scripted(_not_modified(stated))
    sink = InMemoryPartial()
    result = await _revalidate(transport, sink, etag=ETAG)
    assert result == NotModified(etag=ETAG, attempts=1)
    (request,) = transport.requests
    assert request.headers.get("If-None-Match") == ETAG
    assert sink.calls == ()


async def test_a_304_that_vouches_for_nothing_is_no_restart_of_bytes_held() -> None:
    """The plain request that repeats a refused revalidation is still the first.

    The sink holds bytes that no head lets the call resume, so the request
    that follows the 304 drops them, as the call's first request would have.
    """
    transport = _Scripted(_not_modified(strong_etag("s2")), _whole())
    sink = InMemoryPartial(b"bytes of another call")
    result = await _revalidate(transport, sink, etag=ETAG)
    assert isinstance(result, Downloaded)
    sent = [request.headers.get("If-None-Match") for request in transport.requests]
    assert sent == [ETAG, None]
    assert (result.attempts, result.restarts) == (2, 0)
    assert sink.promote(result) == CONTENT


async def test_a_304_that_vouches_for_nothing_with_no_attempt_left_ends_it() -> None:
    """It gained no byte, so it spent the call's attempts, as an empty range does."""
    request = replace(_request(), attempts_left=1)
    transport = _Scripted(_not_modified())
    sink = InMemoryPartial()
    seen: list[NetworkError] = []
    with raises_exactly(
        RetriesExhaustedError,
        f'the download of "{URL}" used 1 attempts, and a 304 to its revalidation did'
        " not confirm the ETag sent",
    ):
        try:
            await _revalidate(transport, sink, etag=ETAG, request=request)
        except NetworkError as error:
            seen.append(error)
            raise
    (error,) = seen
    assert (error.url, error.attempts_used) == (URL, 1)
    assert len(transport.requests) == 1
    assert sink.calls == ()


# The head's and the result's own checks


def test_a_urls_key_is_the_sha256_of_its_canonical_text() -> None:
    """The key holds no URL, and names one URL only."""
    assert url_sha256(URL) == _digest(URL.encode())
    assert url_sha256(f"{URL}?v=2") != KEY
    with raises_exactly(InternalError, "expected a URL as text, not bytes"):
        url_sha256(untyped(URL.encode()))
    with raises_exactly(
        InternalError,
        "a URL's text holds a lone surrogate, which no canonical text does",
    ):
        url_sha256(f"{URL}\ud800")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"url_sha256": untyped(KEY.encode()), "length": 5},
            "a file's head holds its final URL's key as a digest string",
        ),
        (
            {"url_sha256": URL, "length": 5},
            "a file's head holds its final URL's key as a digest string",
        ),
        (
            {"url_sha256": KEY.upper(), "length": 5},
            "a file's head holds its final URL's key as a digest string",
        ),
        (
            {"url_sha256": KEY, "length": -1},
            "a file's length is a whole number of bytes, zero or more",
        ),
        (
            {"url_sha256": KEY, "length": untyped("5")},
            "a file's length is a whole number of bytes, zero or more",
        ),
        (
            {"url_sha256": KEY, "length": 5, "etag": untyped(5)},
            "expected a validator as text or None, not int",
        ),
        (
            {"url_sha256": KEY, "length": 5, "last_modified": untyped(b"x")},
            "expected a validator as text or None, not bytes",
        ),
    ],
    ids=[
        "bytes-key",
        "url-as-key",
        "uppercase-key",
        "negative",
        "text-length",
        "number-etag",
        "bytes-date",
    ],
)
def test_a_head_is_checked(fields: dict[str, object], message: str) -> None:
    """A head holds a URL's key as a digest string, a count, and text validators."""
    with raises_exactly(InternalError, message):
        FileHead(**untyped(fields))


@pytest.mark.parametrize(
    ("etag", "strong"),
    [
        (ETAG, ETAG),
        ('""', '""'),
        (weak_etag("s1"), None),
        ("s1", None),
        ('"s 1"', None),
        (None, None),
    ],
    ids=["strong", "empty", "weak", "unquoted", "space", "none"],
)
def test_a_heads_strong_etag_is_its_etag_only_when_strong(
    etag: str | None, strong: str | None
) -> None:
    """Only a strong ETag is one to resume or revalidate with."""
    assert FileHead(url_sha256=KEY, length=5, etag=etag).strong_etag == strong


def test_no_repr_shows_a_validator() -> None:
    """A validator is a header value as served, so no `repr` shows it.

    A head shows its final URL's key, which holds no URL.
    """
    url = "https://files.example.org/f.bin?token=secret-token"
    key = url_sha256(url)
    head = FileHead(
        url_sha256=key, length=5, etag='"secret-tag"', last_modified="secret"
    )
    assert (
        repr(head) == f"FileHead({key}, 5 bytes, validators ['ETag', 'Last-Modified'])"
    )
    assert repr(FileHead(url_sha256=KEY, length=0)) == (
        f"FileHead({KEY}, 0 bytes, validators [])"
    )
    assert "secret" not in repr(head)
    result = Downloaded(
        raw_sha256=_digest(b"12345"),
        head=head,
        content_encoding=ContentEncoding.IDENTITY,
        attempts=2,
        restarts=1,
    )
    assert repr(result) == (
        f"Downloaded(5 bytes, {_digest(b'12345')}, identity, 2 attempts, 1 restarts)"
    )
    assert "secret" not in repr(result)

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The download's rules, against the fault server's scenarios.

Every test runs once for each implementation of the `Transport` port that
`TRANSPORTS` lists, on asyncio and on trio, and reads what arrived at the
other end: the server's log, or the fake's, which has the same form. The
download resumes only with a strong ETag, restarts on any answer that cannot
continue the bytes it holds, and never leaves a spliced file in its sink
(ADR 0033, ADR 0037, ADR 0064). It revalidates a file that its caller holds
only with a strong ETag, and takes a 304 as "not modified" only when it
states the ETag sent.

A body is cut short with `End.CLOSE`, never `End.RESET`, because a reset can
drop bytes that a real client had not read yet, and the resume must start at
a byte the test knows. No test measures a duration: a cancel waits for a
condition on the sink, and every wait has a hang guard only.
"""

import hashlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from typing import override

import anyio
import pytest
from exact_errors import raises_exactly, untyped

from fakes.partial import Appended, InMemoryPartial, ReadBack, StartedOver
from fakes.transport import FakeTransport, fake_ports
from fault.harness import (
    HANG_GUARD,
    Exchange,
    OpenTransport,
    eventually,
    origins_of,
    policy_table,
)
from fault.scenarios import (
    End,
    File,
    Framing,
    OnConnect,
    Origin,
    OriginUrl,
    RangeMode,
    Reply,
    Route,
    Scenario,
    Step,
    html_page,
    redirect,
    seeded_bytes,
    strong_etag,
    weak_etag,
)
from fault.server import Certificates, Closer, FaultServer
from provsnap._core.artifacts import INPUT_LIMIT
from provsnap._core.errors import StoreError, UpstreamError
from provsnap._net.client import KEPT_ON_A_HOP
from provsnap._net.download import Downloaded, FileHead, download, url_sha256
from provsnap._net.errors import (
    ConnectFailedError,
    DeadlineExceededError,
    NetworkError,
    ProtocolError,
    RedactedUrl,
    ResponseTooLargeError,
    ResumeFailedError,
    RetriesExhaustedError,
)
from provsnap._net.policy import (
    DEFAULT,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    ResumeRule,
)
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin, parse_url, resolve_redirect
from provsnap._ports import (
    MAX_ATTEMPTS,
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

TARGET = "/files/f.bin"
CONTENT = seeded_bytes("a file to download", 5000)
CHANGED = seeded_bytes("the same file, changed", len(CONTENT))
ETAG = strong_etag("v1")
CHANGED_ETAG = strong_etag("v2")
MODIFIED = "Tue, 01 Dec 2026 00:00:00 GMT"
CUT = 1700
"""Where a body cut short breaks off."""

LIMIT = 1 << 20
"""A cap above every file of these tests."""

DEADLINE = 120.0
"""The deadline that each test's download passes, which a download has none of."""

RIGHT_RANGE = ("Content-Range", f"bytes {CUT}-{len(CONTENT) - 1}/{len(CONTENT)}")
"""The `Content-Range` of the rest of `CONTENT` after `CUT`."""

LATEST = "/files/latest.bin"
"""A target that redirects to one version of the file or another."""

FIRST = "/files/v1/f.bin"
SECOND = "/files/v2/f.bin"

_HOPS = frozenset({301, 302, 303, 307, 308})


def _open_fake(certificates: Certificates) -> OpenTransport:
    """Open the in-memory fake, which needs no certificate.

    Args:
        certificates: The session's certificates, which the fake ignores.

    Returns:
        The opener.
    """
    del certificates

    @asynccontextmanager
    async def open_transport(
        scenario: Scenario,
        *,
        api: Collection[str] = (),
        allowed: Collection[str] | None = None,
        contact: str | None = None,
        numbers: Numbers | None = None,
    ) -> AsyncGenerator[Exchange]:
        ports = fake_ports(scenario)
        origins = origins_of(
            {origin.name: ports[origin.name] for origin in scenario.origins}
        )
        fake = FakeTransport(
            scenario,
            ports=ports,
            policies=policy_table(origins, api=api, numbers=numbers),
            allowed=None if allowed is None else [origins[name] for name in allowed],
            contact=contact,
        )
        yield Exchange(transport=fake, peer=fake, origins=origins)
        fake.check()

    return open_transport


def _open_real(certificates: Certificates) -> OpenTransport:
    """Open the real transport on a fault server that runs the scenario.

    As the contract suite opens it: the transport trusts the session's test
    authority through the added CA bundle, and it is given an empty
    environment, so nothing of the process's own reaches it.

    Args:
        certificates: The session's certificates.

    Returns:
        The opener.
    """

    @asynccontextmanager
    async def open_transport(
        scenario: Scenario,
        *,
        api: Collection[str] = (),
        allowed: Collection[str] | None = None,
        contact: str | None = None,
        numbers: Numbers | None = None,
    ) -> AsyncGenerator[Exchange]:
        with FaultServer(scenario, certificates) as server:
            origins = origins_of(
                {origin.name: server.port(origin.name) for origin in scenario.origins}
            )
            reachable = (
                origins.values() if allowed is None else [origins[n] for n in allowed]
            )
            async with HttpTransport(
                reachable,
                environ={},
                policies=policy_table(origins, api=api, numbers=numbers),
                contact=contact,
                ca_bundle=certificates.authority,
            ) as real:
                yield Exchange(transport=real, peer=server, origins=origins)

    return open_transport


TRANSPORTS: dict[str, Callable[[Certificates], OpenTransport]] = {
    "fake": _open_fake,
    "real": _open_real,
}
"""Every implementation of the port that these tests run against, by name:
the in-memory fake, and the real transport on the fault server."""


@pytest.fixture(params=sorted(TRANSPORTS))
def transport(
    request: pytest.FixtureRequest, fault_certificates: Certificates
) -> OpenTransport:
    """Give each test one implementation of the port in turn.

    Args:
        request: The requesting test's context, which names the
            implementation.
        fault_certificates: The session's certificates.

    Returns:
        The implementation's opener.
    """
    return TRANSPORTS[str(request.param)](fault_certificates)


def _scenario(*steps: Step, origin: Origin | None = None) -> Scenario:
    return Scenario(
        origins=(origin or Origin("main"),),
        routes=(Route("main", "GET", TARGET, steps),),
    )


def _cut(content: bytes = CONTENT, etag: str | None = ETAG) -> File:
    return File(content, etag=etag, send=CUT, end=End.CLOSE)


def _policy(
    exchange: Exchange,
    *,
    resume: ResumeRule | None = ResumeRule.STRONG_ETAG,
    numbers: Numbers | None = None,
) -> GroupPolicy:
    # A file host, or an API host when it has no resume rule.
    origin = exchange.origins["main"]
    kind = HostKind.API if resume is None else HostKind.FILE
    return GroupPolicy(
        name="fault-files",
        hosts=(Host(host=origin.host, port=origin.port, kind=kind, resume=resume),),
        rate=DEFAULT.rate,
        connections=DEFAULT.connections,
        numbers=numbers or Numbers(),
    )


def _request(exchange: Exchange, *, attempts: int = MAX_ATTEMPTS) -> Request:
    return Request(
        method=Method.GET,
        url=exchange.url("main", TARGET),
        response_class=ResponseClass.FILE,
        headers=Headers((("Accept", "application/octet-stream"),)),
        attempts_left=attempts,
        deadline=DEADLINE,
    )


async def _download(  # noqa: PLR0913 - the download's parts, each a keyword
    exchange: Exchange,
    sink: InMemoryPartial,
    *,
    through: Transport | None = None,
    policy: GroupPolicy | None = None,
    request: Request | None = None,
    limit: int = LIMIT,
    partial: FileHead | None = None,
    seen: list[NetworkError] | None = None,
) -> Downloaded:
    # The guard turns a download that never ends into a failure, not a hang.
    try:
        with anyio.fail_after(HANG_GUARD):
            return await download(
                through or exchange.transport,
                request or _request(exchange),
                policy=policy or _policy(exchange),
                sink=sink,
                limit=limit,
                partial=partial,
            )
    except NetworkError as error:
        if seen is not None:
            seen.append(error)
        raise


async def _upstream_error(
    exchange: Exchange, sink: InMemoryPartial, message: str
) -> UpstreamError:
    # The download raises exactly this error, which the test then reads.
    caught: list[UpstreamError] = []
    with raises_exactly(UpstreamError, message):
        try:
            await _download(exchange, sink)
        except UpstreamError as error:
            caught.append(error)
            raise
    (error,) = caught
    return error


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _ranges(exchange: Exchange) -> list[tuple[str | None, str | None]]:
    return [
        (arrival.header("Range"), arrival.header("If-Range"))
        for arrival in exchange.peer.arrivals
    ]


async def _sent(exchange: Exchange, sizes: list[int]) -> None:
    # The server logs the bytes of a body once it has sent them, so its log
    # is read once it has caught up with the client.
    await eventually(
        lambda: [arrival.body_sent for arrival in exchange.peer.arrivals] == sizes
    )


def _starts(sink: InMemoryPartial) -> list[StartedOver]:
    return [call for call in sink.calls if isinstance(call, StartedOver)]


class _Recording:
    """A transport that keeps each request and hands it on."""

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        self.requests: list[Request] = []

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        self.requests.append(request)
        return self._inner.send(request)


class _Retrying:
    """A transport whose every response states that it took `used` attempts.

    It stands for the polite client, which states how many attempts each
    response took, its retries included, but never more than were left.
    """

    def __init__(self, inner: Transport, used: int) -> None:
        self._inner = inner
        self._used = used

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as response:
            used = min(self._used, request.attempts_left)
            yield replace(response, attempts_used=used)


class _DeadlinePasses:
    """A transport whose bodies end after one chunk, as a passing deadline ends them.

    It stands for the polite client, which raises `DeadlineExceededError`
    from a body that its deadline cuts off.
    """

    def __init__(self, inner: Transport, error: DeadlineExceededError) -> None:
        self._inner = inner
        self._error = error

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as response:
            yield replace(response, body=self._cut(response.body))

    async def _cut(self, body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        yield await anext(body)
        raise self._error


class _Following:
    """A transport that follows one redirect for each request.

    It stands for the polite client, which follows a redirect with the
    request's `Accept`, `Range`, and `If-Range` kept, and no other header of
    its caller's, and whose response states the URL of the last redirect it
    followed.
    """

    def __init__(self, inner: Transport, origins: Collection[UrlOrigin]) -> None:
        self._inner = inner
        self._origins = origins

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as first:
            hop = self._hop(first)
            if hop is None:
                yield first
                return
        kept = Headers(
            (name, value)
            for name, value in request.headers
            if name.lower() in KEPT_ON_A_HOP
        )
        async with self._inner.send(
            replace(request, url=hop, headers=kept)
        ) as response:
            yield response

    def _hop(self, response: Response) -> str | None:
        location = response.headers.get("Location")
        if response.status not in _HOPS or location is None:
            return None
        current = parse_url(response.url, self._origins)
        return resolve_redirect(current, location, self._origins).text


# Whole files


async def test_a_whole_download_hashes_to_the_servers_digest(
    transport: OpenTransport,
) -> None:
    """One request fetches the file as served, and the head reaches the sink first."""
    step = File(CONTENT, etag=ETAG, last_modified=MODIFIED, chunk=999)
    async with transport(_scenario(step)) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        (arrival,) = exchange.peer.arrivals
        assert arrival.header("Accept-Encoding") == "identity"
        assert arrival.header("Accept") == "application/octet-stream"
        assert _ranges(exchange) == [(None, None)]
        await _sent(exchange, [len(CONTENT)])
        url = exchange.url("main", TARGET)
    head = FileHead(
        url_sha256=url_sha256(url),
        length=len(CONTENT),
        etag=ETAG,
        last_modified=MODIFIED,
    )
    assert result == Downloaded(
        raw_sha256=_digest(CONTENT),
        head=head,
        content_encoding=ContentEncoding.IDENTITY,
        attempts=1,
        restarts=0,
    )
    assert result.size == len(CONTENT)
    assert sink.calls[0] == StartedOver(head, 0)
    assert all(isinstance(call, Appended) for call in sink.calls[1:])
    assert sink.promote(result) == CONTENT


async def test_an_empty_file_downloads_whole(transport: OpenTransport) -> None:
    """A file of no bytes is whole as soon as its head has come."""
    async with transport(_scenario(File(b"", etag=ETAG))) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
    assert (result.raw_sha256, result.size, result.restarts) == (_digest(b""), 0, 0)
    assert sink.promote(result) == b""


async def test_a_large_chunk_is_stored_and_hashed_in_pieces(
    transport: OpenTransport,
) -> None:
    """However large a chunk the transport hands on, each call of the sink is short."""
    content = seeded_bytes("a large file", 3 * INPUT_LIMIT + 5)
    async with transport(_scenario(File(content, etag=ETAG))) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
    appended = [call.size for call in sink.calls if isinstance(call, Appended)]
    assert sum(appended) == len(content)
    assert max(appended) <= INPUT_LIMIT
    assert result.raw_sha256 == _digest(content)
    assert sink.promote(result) == content


# Resumes


async def test_a_body_cut_short_resumes_from_the_byte_held(
    transport: OpenTransport,
) -> None:
    """The partial is hashed again, and the rest is asked for with its ETag."""
    async with transport(_scenario(_cut(), File(CONTENT, etag=ETAG))) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        assert _ranges(exchange) == [(None, None), (f"bytes={CUT}-", ETAG)]
        # No byte was served twice.
        await _sent(exchange, [CUT, len(CONTENT) - CUT])
        assert exchange.peer.arrivals[1].header("Accept-Encoding") == "identity"
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        2,
        0,
    )
    calls = sink.calls
    assert _starts(sink) == [StartedOver(result.head, 0)]
    # The partial was read back, whole, after the first body and before the rest.
    read = calls.index(ReadBack(CUT))
    assert sum(call.size for call in calls[:read] if isinstance(call, Appended)) == CUT
    assert all(isinstance(call, Appended) for call in calls[read + 1 :])
    assert sink.promote(result) == CONTENT


async def test_a_resume_that_gains_bytes_uses_no_attempt(
    transport: OpenTransport,
) -> None:
    """Each request that brings bytes leaves the call's attempts as they were."""
    steps = (_cut(), File(CONTENT, etag=ETAG, send=CUT, end=End.CLOSE))
    async with transport(_scenario(*steps, File(CONTENT, etag=ETAG))) as exchange:
        recording = _Recording(exchange.transport)
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=recording)
        assert _ranges(exchange) == [
            (None, None),
            (f"bytes={CUT}-", ETAG),
            (f"bytes={2 * CUT}-", ETAG),
        ]
    assert [request.attempts_left for request in recording.requests] == [5, 5, 5]
    assert {request.deadline for request in recording.requests} == {DEADLINE}
    assert (result.attempts, result.restarts) == (3, 0)
    assert sink.promote(result) == CONTENT


async def test_a_range_answered_with_no_bytes_costs_one_attempt(
    transport: OpenTransport,
) -> None:
    """A resume that gains no byte is a failed attempt, and the next one asks again."""
    empty = File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY)
    async with transport(
        _scenario(_cut(), empty, File(CONTENT, etag=ETAG))
    ) as exchange:
        recording = _Recording(exchange.transport)
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=recording)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume, resume]
    left = [request.attempts_left for request in recording.requests]
    assert left == [MAX_ATTEMPTS, MAX_ATTEMPTS, MAX_ATTEMPTS - 1]
    assert {request.deadline for request in recording.requests} == {DEADLINE}
    assert (result.attempts, result.restarts) == (3, 0)
    assert sink.calls.count(ReadBack(CUT)) == 2
    assert sink.promote(result) == CONTENT


async def test_resumes_that_gain_nothing_end_with_retries_exhausted(
    transport: OpenTransport,
) -> None:
    """A server that answers every range with no bytes ends the call at five."""
    empty = File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY)
    async with transport(_scenario(_cut(), empty)) as exchange:
        recording = _Recording(exchange.transport)
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            RetriesExhaustedError,
            f'the download of "{url}" used {MAX_ATTEMPTS} attempts, and its last'
            " resume gained no byte",
        ):
            await _download(exchange, sink, through=recording, seen=seen)
        assert len(exchange.peer.arrivals) == 1 + MAX_ATTEMPTS
    assert [request.attempts_left for request in recording.requests] == [
        5,
        5,
        4,
        3,
        2,
        1,
    ]
    (error,) = seen
    assert (error.url, error.attempts_used) == (url, MAX_ATTEMPTS)
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None


async def test_failures_that_the_client_met_count_against_the_attempts(
    transport: OpenTransport,
) -> None:
    """Every attempt of a response counts but the one that brought bytes."""
    empty = File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY)
    async with transport(
        _scenario(_cut(), empty, File(CONTENT, etag=ETAG))
    ) as exchange:
        recording = _Recording(_Retrying(exchange.transport, used=2))
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=recording)
    # The first took 2 and brought bytes, so 1 counts; the empty range took 2,
    # and both count.
    assert [request.attempts_left for request in recording.requests] == [5, 4, 2]
    assert (result.attempts, result.restarts) == (6, 0)
    assert sink.promote(result) == CONTENT


async def test_a_partial_that_an_earlier_call_left_is_resumed(
    transport: OpenTransport,
) -> None:
    """The bytes held are hashed again first, so the digest covers the whole file."""
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        head = FileHead(
            url_sha256=url_sha256(exchange.url("main", TARGET)),
            length=len(CONTENT),
            etag=ETAG,
        )
        sink = InMemoryPartial(CONTENT[:CUT], head=head)
        result = await _download(exchange, sink, partial=sink.head)
        assert _ranges(exchange) == [(f"bytes={CUT}-", ETAG)]
    assert sink.calls[0] == ReadBack(CUT)
    assert _starts(sink) == []
    assert (result.raw_sha256, result.head, result.restarts) == (
        _digest(CONTENT),
        head,
        0,
    )
    assert sink.promote(result) == CONTENT


async def test_a_partial_that_began_at_another_url_restarts(
    transport: OpenTransport,
) -> None:
    """A range answered from another URL than the one that began it is refused.

    The head that an earlier call kept holds that URL's key, and the range
    comes with the same ETag and length, so only the keys tell the URLs apart.
    """
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        head = FileHead(
            url_sha256=url_sha256(exchange.url("main", "/files/elsewhere.bin")),
            length=len(CONTENT),
            etag=ETAG,
        )
        sink = InMemoryPartial(CONTENT[:CUT], head=head)
        result = await _download(exchange, sink, partial=head)
        assert _ranges(exchange) == [(f"bytes={CUT}-", ETAG), (None, None)]
    assert result.head.url_sha256 == url_sha256(exchange.url("main", TARGET))
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert _starts(sink) == [StartedOver(result.head, CUT)]
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "head",
    [
        None,
        {"length": len(CONTENT)},
        {"length": len(CONTENT), "etag": weak_etag("v1")},
        {"length": CUT, "etag": ETAG},
    ],
    ids=["no-head", "no-etag", "weak-etag", "held-to-its-length"],
)
async def test_bytes_held_that_cannot_be_resumed_are_started_over(
    transport: OpenTransport, head: dict[str, int | str] | None
) -> None:
    """The call asks for the whole file, and that first request is no restart."""
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        url = exchange.url("main", TARGET)
        partial = (
            None
            if head is None
            else FileHead(url_sha256=url_sha256(url), **untyped(head))
        )
        sink = InMemoryPartial(CONTENT[:CUT], head=partial)
        result = await _download(exchange, sink, partial=partial)
        assert _ranges(exchange) == [(None, None)]
    assert _starts(sink) == [StartedOver(result.head, CUT)]
    assert (result.attempts, result.restarts) == (1, 0)
    assert sink.promote(result) == CONTENT


# Restarts


@pytest.mark.parametrize("if_range", [True, False], ids=["answered-whole", "a-range"])
async def test_an_etag_changed_between_ranges_splices_nothing(
    transport: OpenTransport, *, if_range: bool
) -> None:
    """The changed file comes whole, or its range is refused for its new ETag."""
    changed = File(CHANGED, etag=CHANGED_ETAG, if_range=if_range)
    async with transport(_scenario(_cut(), changed)) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        expected = [(None, None), (f"bytes={CUT}-", ETAG)]
        if not if_range:
            # The range of the new file is refused, and the file asked for whole.
            expected.append((None, None))
        assert _ranges(exchange) == expected
        url = exchange.url("main", TARGET)
    assert result.head == FileHead(
        url_sha256=url_sha256(url), length=len(CHANGED), etag=CHANGED_ETAG
    )
    assert (result.raw_sha256, result.restarts) == (_digest(CHANGED), 1)
    assert sink.promote(result) == CHANGED


async def test_a_200_to_a_range_restarts_from_zero(transport: OpenTransport) -> None:
    """The partial is dropped, and that body is taken as the whole file."""
    ignored = File(CONTENT, etag=ETAG, ranges=RangeMode.IGNORE)
    async with transport(_scenario(_cut(), ignored)) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        assert _ranges(exchange) == [(None, None), (f"bytes={CUT}-", ETAG)]
        await _sent(exchange, [CUT, len(CONTENT)])
    assert _starts(sink) == [StartedOver(result.head, 0), StartedOver(result.head, CUT)]
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        2,
        1,
    )
    assert sink.promote(result) == CONTENT


async def test_an_earlier_partial_of_a_changed_file_restarts(
    transport: OpenTransport,
) -> None:
    """A first request that is a range, answered whole, is a restart."""
    async with transport(_scenario(File(CHANGED, etag=CHANGED_ETAG))) as exchange:
        head = FileHead(
            url_sha256=url_sha256(exchange.url("main", TARGET)),
            length=len(CONTENT),
            etag=ETAG,
        )
        sink = InMemoryPartial(CONTENT[:CUT], head=head)
        result = await _download(exchange, sink, partial=head)
        assert _ranges(exchange) == [(f"bytes={CUT}-", ETAG)]
    assert (result.raw_sha256, result.restarts) == (_digest(CHANGED), 1)
    assert sink.promote(result) == CHANGED


def _redirected(
    latest: tuple[str, ...], first: tuple[Step, ...], second: Step
) -> Scenario:
    # `LATEST` redirects each arrival to the target it lists, the last one
    # again after the list; `FIRST` and `SECOND` serve two versions.
    hops = tuple(redirect(302, OriginUrl("main", target)) for target in latest)
    return Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", LATEST, hops),
            Route("main", "GET", FIRST, first),
            Route("main", "GET", SECOND, (second,)),
        ),
    )


def _arrived(exchange: Exchange) -> list[tuple[str, str | None]]:
    return [
        (arrival.target, arrival.header("Range")) for arrival in exchange.peer.arrivals
    ]


async def test_a_resume_redirected_to_another_url_starts_over(
    transport: OpenTransport,
) -> None:
    """Two files with one strong ETag and one length are never spliced.

    The resume is redirected to another file that answers its range, with the
    same ETag, so only the final URL tells the two apart.
    """
    first = File(CONTENT, etag=ETAG, send=CUT, end=End.CLOSE)
    other = File(CHANGED, etag=ETAG)
    scenario = _redirected((FIRST, SECOND), (first,), other)
    async with transport(scenario) as exchange:
        following = _Following(exchange.transport, list(exchange.origins.values()))
        request = replace(_request(exchange), url=exchange.url("main", LATEST))
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=following, request=request)
        resume = f"bytes={CUT}-"
        assert _arrived(exchange) == [
            (LATEST, None),
            (FIRST, None),
            (LATEST, resume),
            (SECOND, resume),
            (LATEST, None),
            (SECOND, None),
        ]
        assert result.head.url_sha256 == url_sha256(exchange.url("main", SECOND))
    assert (result.raw_sha256, result.restarts) == (_digest(CHANGED), 1)
    assert _starts(sink) == [
        StartedOver(
            replace(result.head, url_sha256=url_sha256(exchange.url("main", FIRST))),
            0,
        ),
        StartedOver(result.head, CUT),
    ]
    assert sink.promote(result) == CHANGED


async def test_a_resume_redirected_to_the_same_url_resumes(
    transport: OpenTransport,
) -> None:
    """A file that a host serves through a redirect still resumes."""
    first = (
        File(CONTENT, etag=ETAG, send=CUT, end=End.CLOSE),
        File(CONTENT, etag=ETAG),
    )
    scenario = _redirected((FIRST,), first, File(CHANGED, etag=ETAG))
    async with transport(scenario) as exchange:
        following = _Following(exchange.transport, list(exchange.origins.values()))
        request = replace(_request(exchange), url=exchange.url("main", LATEST))
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=following, request=request)
        resume = f"bytes={CUT}-"
        assert _arrived(exchange) == [
            (LATEST, None),
            (FIRST, None),
            (LATEST, resume),
            (FIRST, resume),
        ]
        assert result.head.url_sha256 == url_sha256(exchange.url("main", FIRST))
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 0)
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "content_range",
    [
        f"bytes 0-{len(CONTENT) - 1}/{len(CONTENT)}",
        f"bytes {CUT}-{len(CONTENT) - 2}/{len(CONTENT)}",
        f"bytes {CUT}-{len(CONTENT) - 1}/{len(CONTENT) + 1}",
        f"bytes {CUT}-{len(CONTENT) - 1}/*",
        f"bytes={CUT}-{len(CONTENT) - 1}/{len(CONTENT)}",
    ],
    ids=["first-byte", "last-byte", "total", "no-total", "form"],
)
async def test_a_206_with_a_wrong_content_range_restarts(
    transport: OpenTransport, content_range: str
) -> None:
    """The range is refused unread, and the file is asked for whole."""
    wrong = File(CONTENT, etag=ETAG, content_range=content_range)
    async with transport(_scenario(_cut(), wrong)) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume, (None, None)]
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        3,
        1,
    )
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "reply",
    [
        Reply(206, headers=(RIGHT_RANGE,), body=CONTENT[CUT:]),
        Reply(206, headers=(RIGHT_RANGE, ("ETag", CHANGED_ETAG)), body=CONTENT[CUT:]),
        Reply(
            206,
            headers=(RIGHT_RANGE, ("ETag", ETAG), ("ETag", ETAG)),
            body=CONTENT[CUT:],
        ),
        Reply(
            206, headers=(RIGHT_RANGE, RIGHT_RANGE, ("ETag", ETAG)), body=CONTENT[CUT:]
        ),
        Reply(206, headers=(RIGHT_RANGE, ("ETag", ETAG)), body=CONTENT[CUT:-1]),
        Reply(206, headers=(RIGHT_RANGE, ("ETag", ETAG)), body=CONTENT[CUT:] + b"x"),
    ],
    ids=[
        "no-etag",
        "another-etag",
        "two-etags",
        "two-ranges",
        "length-short",
        "length-long",
    ],
)
async def test_a_206_that_fails_a_check_restarts(
    transport: OpenTransport, reply: Reply
) -> None:
    """Its ETag must be the one sent, and a stated length the range's size."""
    async with transport(
        _scenario(_cut(), reply, File(CONTENT, etag=ETAG))
    ) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume, (None, None)]
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert sink.promote(result) == CONTENT


async def test_a_416_restarts(transport: OpenTransport) -> None:
    """A range the server cannot satisfy drops the partial."""
    unsatisfiable = File(CONTENT, etag=ETAG, ranges=RangeMode.UNSATISFIABLE)
    async with transport(_scenario(_cut(), unsatisfiable)) as exchange:
        recording = _Recording(exchange.transport)
        sink = InMemoryPartial()
        result = await _download(exchange, sink, through=recording)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume, (None, None)]
    # The 416 gained no byte, so it used an attempt.
    assert [request.attempts_left for request in recording.requests] == [5, 5, 4]
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert sink.promote(result) == CONTENT


async def test_a_416_that_uses_the_last_attempt_ends_with_retries_exhausted(
    transport: OpenTransport,
) -> None:
    """A refused resume gained no byte, so it can spend the call's last attempt."""
    unsatisfiable = File(
        CONTENT, etag=ETAG, ranges=RangeMode.UNSATISFIABLE, send=CUT, end=End.CLOSE
    )
    async with transport(_scenario(unsatisfiable)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            RetriesExhaustedError,
            f'the download of "{url}" used 2 attempts, and its last resume gained'
            " no byte",
        ):
            await _download(
                exchange, sink, request=_request(exchange, attempts=2), seen=seen
            )
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume] * 2
    (error,) = seen
    assert error.attempts_used == 2
    assert sink.promoted is None


@pytest.mark.parametrize(
    "cut",
    [
        _cut(etag=weak_etag("v1")),
        _cut(etag=None),
        _cut(etag="v1"),
        File(CONTENT, etag=ETAG, headers=(("ETag", ETAG),), send=CUT, end=End.CLOSE),
    ],
    ids=["weak", "none", "unquoted", "twice"],
)
async def test_without_one_strong_etag_a_cut_body_restarts(
    transport: OpenTransport, cut: File
) -> None:
    """A body cut short is never resumed without a strong ETag."""
    async with transport(_scenario(cut, File(CONTENT))) as exchange:
        sink = InMemoryPartial()
        result = await _download(exchange, sink)
        assert _ranges(exchange) == [(None, None), (None, None)]
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "resume", [ResumeRule.NEVER, None], ids=["never-resumes", "api-host"]
)
async def test_a_host_that_does_not_resume_restarts_every_time(
    transport: OpenTransport, resume: ResumeRule | None
) -> None:
    """A strong ETag is not enough where the host's policy never resumes."""
    async with transport(_scenario(_cut(), File(CONTENT, etag=ETAG))) as exchange:
        sink = InMemoryPartial()
        policy = _policy(exchange, resume=resume)
        result = await _download(exchange, sink, policy=policy)
        assert _ranges(exchange) == [(None, None), (None, None)]
    assert (result.raw_sha256, result.restarts) == (_digest(CONTENT), 1)
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "bound", [Numbers().max_restarts, 0, 1], ids=["policy", "none", "one"]
)
async def test_restarts_past_the_bound_fail(
    transport: OpenTransport, bound: int
) -> None:
    """A file cut short every time ends after its restarts, completing nothing."""
    async with transport(_scenario(_cut(etag=weak_etag("v1")))) as exchange:
        sink = InMemoryPartial()
        policy = _policy(exchange, numbers=Numbers(max_restarts=bound))
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            ResumeFailedError,
            f'the download of "{url}" needed more than {bound} restarts',
        ):
            await _download(exchange, sink, policy=policy, seen=seen)
        assert _ranges(exchange) == [(None, None)] * (bound + 1)
    (error,) = seen
    # Every request brought bytes, so none used an attempt.
    assert (error.url, error.attempts_used) == (url, 0)
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None


async def test_a_server_that_answers_every_range_with_416_ends_at_the_bound(
    transport: OpenTransport,
) -> None:
    """Every 416 costs an attempt and a restart, and the restarts run out first."""
    step = File(
        CONTENT, etag=ETAG, ranges=RangeMode.UNSATISFIABLE, send=CUT, end=End.CLOSE
    )
    async with transport(_scenario(step)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        bound = Numbers().max_restarts
        with raises_exactly(
            ResumeFailedError,
            f'the download of "{url}" needed more than {bound} restarts',
        ):
            await _download(exchange, sink, seen=seen)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None), resume] * (bound + 1)
    (error,) = seen
    assert error.attempts_used == bound + 1
    assert sink.promoted is None


async def test_a_server_that_answers_every_range_whole_ends_at_the_bound(
    transport: OpenTransport,
) -> None:
    """Every 200 to a range is a restart, and the one past the bound is not read."""
    step = File(CONTENT, etag=ETAG, ranges=RangeMode.IGNORE, send=CUT, end=End.CLOSE)
    async with transport(_scenario(step)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        bound = Numbers().max_restarts
        with raises_exactly(
            ResumeFailedError,
            f'the download of "{url}" needed more than {bound} restarts',
        ):
            await _download(exchange, sink, seen=seen)
        resume = (f"bytes={CUT}-", ETAG)
        assert _ranges(exchange) == [(None, None)] + [resume] * (bound + 1)
    (error,) = seen
    # Every answer brought bytes but the last, which counts as it is refused.
    assert error.attempts_used == 1
    assert len(_starts(sink)) == bound + 1
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None


# Revalidation


async def _revalidate(  # noqa: PLR0913 - the download's parts, each a keyword
    exchange: Exchange,
    sink: InMemoryPartial,
    *,
    etag: str,
    through: Transport | None = None,
    request: Request | None = None,
    partial: FileHead | None = None,
) -> Downloaded | NotModified:
    with anyio.fail_after(HANG_GUARD):
        return await download(
            through or exchange.transport,
            request or _request(exchange),
            policy=_policy(exchange),
            sink=sink,
            limit=LIMIT,
            partial=partial,
            revalidate=etag,
        )


def _conditions(exchange: Exchange) -> list[tuple[str | None, str | None]]:
    # What each request asked: the ETag it revalidated with, and its range.
    return [
        (arrival.header("If-None-Match"), arrival.header("Range"))
        for arrival in exchange.peer.arrivals
    ]


async def test_a_304_that_states_the_etag_sent_writes_nothing(
    transport: OpenTransport,
) -> None:
    """The stored file is not modified: one request, no body, and the sink untouched."""
    async with transport(_scenario(Reply(304, headers=(("ETag", ETAG),)))) as exchange:
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=ETAG)
        assert _conditions(exchange) == [(ETAG, None)]
        await _sent(exchange, [0])
    assert result == NotModified(etag=ETAG, attempts=1)
    assert sink.calls == ()


@pytest.mark.parametrize(
    "stated",
    [(CHANGED_ETAG,), (), (weak_etag("v1"),), (ETAG, ETAG)],
    ids=["another", "none", "weak", "twice"],
)
async def test_a_304_that_states_another_etag_is_sent_again_without_it(
    transport: OpenTransport, stated: tuple[str, ...]
) -> None:
    """It vouches for nothing, so the file comes whole, and the 304 cost an attempt."""
    reply = Reply(304, headers=tuple(("ETag", etag) for etag in stated))
    async with transport(_scenario(reply, File(CONTENT, etag=ETAG))) as exchange:
        recording = _Recording(exchange.transport)
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=ETAG, through=recording)
        assert _conditions(exchange) == [(ETAG, None), (None, None)]
    assert isinstance(result, Downloaded)
    assert [request.attempts_left for request in recording.requests] == [5, 4]
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        2,
        0,
    )
    assert _starts(sink) == [StartedOver(result.head, 0)]
    assert sink.promote(result) == CONTENT


async def test_a_304_that_states_the_etag_sent_counts_every_attempt_of_its_send(
    transport: OpenTransport,
) -> None:
    """The failures that the client met before the 304 count, as for a whole file."""
    async with transport(_scenario(Reply(304, headers=(("ETag", ETAG),)))) as exchange:
        recording = _Recording(_Retrying(exchange.transport, used=2))
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=ETAG, through=recording)
    assert [request.attempts_left for request in recording.requests] == [5]
    assert result == NotModified(etag=ETAG, attempts=2)
    assert sink.calls == ()


async def test_a_304_that_states_another_etag_costs_every_attempt_of_its_send(
    transport: OpenTransport,
) -> None:
    """It gained no byte, so both its attempts count, as does the first of the 200."""
    reply = Reply(304, headers=(("ETag", CHANGED_ETAG),))
    async with transport(_scenario(reply, File(CONTENT, etag=ETAG))) as exchange:
        recording = _Recording(_Retrying(exchange.transport, used=2))
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=ETAG, through=recording)
    # The 304 took 2, and both count; the 200 took 2 and brought bytes, so 1
    # counts.
    assert [request.attempts_left for request in recording.requests] == [5, 3]
    assert isinstance(result, Downloaded)
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        4,
        0,
    )
    assert sink.promote(result) == CONTENT


async def test_a_304_that_states_another_etag_with_no_attempt_left_ends_the_call(
    transport: OpenTransport,
) -> None:
    """The call's last attempt went to the 304, so nothing more is sent."""
    reply = Reply(304, headers=(("ETag", CHANGED_ETAG),))
    async with transport(_scenario(reply)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        with raises_exactly(
            RetriesExhaustedError,
            f'the download of "{url}" used 1 attempts, and a 304 to its revalidation'
            " did not confirm the ETag sent",
        ):
            await _revalidate(
                exchange, sink, etag=ETAG, request=_request(exchange, attempts=1)
            )
        assert _conditions(exchange) == [(ETAG, None)]
    assert sink.calls == ()


async def test_a_304_from_a_redirect_target_is_not_taken(
    transport: OpenTransport,
) -> None:
    """The ETag was sent to the request's own URL, so a 304 from elsewhere is none.

    The hop asks without `If-None-Match`, as the client's does, and its target
    answers with a 304 that states the ETag all the same. The request goes
    again without the header and fetches the file whole.
    """
    not_modified = Reply(304, headers=(("ETag", ETAG),))
    first = (not_modified, File(CONTENT, etag=ETAG))
    scenario = _redirected((FIRST,), first, File(CHANGED, etag=ETAG))
    async with transport(scenario) as exchange:
        following = _Following(exchange.transport, list(exchange.origins.values()))
        recording = _Recording(following)
        request = replace(_request(exchange), url=exchange.url("main", LATEST))
        sink = InMemoryPartial()
        result = await _revalidate(
            exchange, sink, etag=ETAG, through=recording, request=request
        )
        assert [
            (arrival.target, arrival.header("If-None-Match"))
            for arrival in exchange.peer.arrivals
        ] == [(LATEST, ETAG), (FIRST, None), (LATEST, None), (FIRST, None)]
        final = url_sha256(exchange.url("main", FIRST))
    assert isinstance(result, Downloaded)
    assert [request.attempts_left for request in recording.requests] == [5, 4]
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        2,
        0,
    )
    assert result.head.url_sha256 == final
    assert sink.promote(result) == CONTENT


@pytest.mark.parametrize(
    "etag", [weak_etag("v1"), "v1", '"v 1"'], ids=["weak", "unquoted", "space"]
)
async def test_a_weak_etag_is_never_revalidated(
    transport: OpenTransport, etag: str
) -> None:
    """Only a strong ETag promises the same bytes, so the file is fetched whole."""
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=etag)
        assert _conditions(exchange) == [(None, None)]
    assert isinstance(result, Downloaded)
    assert sink.promote(result) == CONTENT


async def test_a_revalidation_answered_whole_resumes_without_the_header(
    transport: OpenTransport,
) -> None:
    """Once a 200 began the changed file, its resume carries `If-Range` alone."""
    steps = (_cut(CHANGED, CHANGED_ETAG), File(CHANGED, etag=CHANGED_ETAG))
    async with transport(_scenario(*steps)) as exchange:
        sink = InMemoryPartial()
        result = await _revalidate(exchange, sink, etag=ETAG)
        assert _conditions(exchange) == [(ETAG, None), (None, f"bytes={CUT}-")]
        assert _ranges(exchange) == [(None, None), (f"bytes={CUT}-", CHANGED_ETAG)]
    assert isinstance(result, Downloaded)
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CHANGED),
        2,
        0,
    )
    assert result.head.strong_etag == CHANGED_ETAG
    assert sink.promote(result) == CHANGED


@pytest.mark.parametrize(
    "ranges", [RangeMode.HONOR, RangeMode.UNSATISFIABLE], ids=["resumed", "refused"]
)
async def test_a_download_that_resumes_a_partial_never_revalidates(
    transport: OpenTransport, ranges: RangeMode
) -> None:
    """The range carries `If-Range`, and the request after a refused one nothing."""
    async with transport(
        _scenario(File(CONTENT, etag=ETAG, ranges=ranges))
    ) as exchange:
        head = FileHead(
            url_sha256=url_sha256(exchange.url("main", TARGET)),
            length=len(CONTENT),
            etag=ETAG,
        )
        sink = InMemoryPartial(CONTENT[:CUT], head=head)
        result = await _revalidate(exchange, sink, etag=ETAG, partial=head)
        resumed = [(None, f"bytes={CUT}-")]
        refused = [*resumed, (None, None)]
        assert _conditions(exchange) == (
            resumed if ranges is RangeMode.HONOR else refused
        )
    assert isinstance(result, Downloaded)
    assert result.raw_sha256 == _digest(CONTENT)
    assert sink.promote(result) == CONTENT


# Answers that end the download


async def test_a_file_above_the_cap_is_refused_before_the_sink_is_touched(
    transport: OpenTransport,
) -> None:
    """The cap comes from the caller, and the bytes held stay as they were."""
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        sink = InMemoryPartial(b"bytes of another call")
        url = exchange.url("main", TARGET)
        limit = len(CONTENT) - 1
        with raises_exactly(
            ResponseTooLargeError,
            f'the response from "{url}" declares a length above its cap of {limit}'
            " bytes",
        ):
            await _download(exchange, sink, limit=limit)
        assert len(exchange.peer.arrivals) == 1
    assert sink.calls == ()
    assert sink.data == b"bytes of another call"


async def test_a_partial_of_a_file_above_the_cap_is_not_resumed(
    transport: OpenTransport,
) -> None:
    """The file's own head, asked for whole, meets the cap before any byte is read."""
    async with transport(_scenario(File(CONTENT, etag=ETAG))) as exchange:
        url = exchange.url("main", TARGET)
        head = FileHead(url_sha256=url_sha256(url), length=len(CONTENT), etag=ETAG)
        sink = InMemoryPartial(CONTENT[:CUT], head=head)
        limit = len(CONTENT) - 1
        with raises_exactly(
            ResponseTooLargeError,
            f'the response from "{url}" declares a length above its cap of {limit}'
            " bytes",
        ):
            await _download(exchange, sink, limit=limit, partial=head)
        assert _ranges(exchange) == [(None, None)]
    assert sink.calls == ()
    assert sink.data == CONTENT[:CUT]


@pytest.mark.parametrize(
    "steps",
    [
        (Reply(404, body=html_page(404)),),
        (Reply(410, body=html_page(410)),),
        (Reply(500, body=html_page(500)),),
        (Reply(204),),
        (Reply(304, headers=(("ETag", ETAG),)),),
        (Reply(206, headers=(RIGHT_RANGE, ("ETag", ETAG)), body=CONTENT[CUT:]),),
        (Reply(416, headers=(("Content-Range", f"bytes */{len(CONTENT)}"),)),),
        (_cut(), Reply(404, body=html_page(404))),
        (_cut(), Reply(304, headers=(("ETag", ETAG),))),
    ],
    ids=[
        "404",
        "410",
        "500",
        "204",
        "304",
        "206",
        "416",
        "404-to-a-range",
        "304-to-a-range",
    ],
)
async def test_an_answer_that_delivers_no_file_is_an_upstream_error(
    transport: OpenTransport, steps: tuple[Step, ...]
) -> None:
    """A status that is neither a file nor a part of one ends the download."""
    async with transport(_scenario(*steps)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        last = steps[-1]
        assert isinstance(last, Reply)
        error = await _upstream_error(
            exchange,
            sink,
            f'the download of "{url}" was answered with status {last.status}, which'
            " it cannot use",
        )
        assert error.status == last.status
        assert len(exchange.peer.arrivals) == len(steps)
    assert sink.data == (CONTENT[:CUT] if len(steps) > 1 else b"")
    assert sink.promoted is None


@pytest.mark.parametrize("framing", [Framing.CHUNKED, Framing.CLOSE])
async def test_a_200_that_declares_no_length_is_an_upstream_error(
    transport: OpenTransport, framing: Framing
) -> None:
    """No download can complete a file whose length it does not know."""
    reply = Reply(200, headers=(("ETag", ETAG),), body=CONTENT, framing=framing)
    async with transport(_scenario(reply)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        error = await _upstream_error(
            exchange,
            sink,
            f'the download of "{url}" was answered with status 200 and no'
            " Content-Length, which it needs",
        )
    assert error.status == 200
    assert sink.calls == ()


async def test_a_body_that_breaks_with_no_attempt_left_raises_its_failure(
    transport: OpenTransport,
) -> None:
    """Plain requests that each gain no byte end with the last one's error."""
    step = File(CONTENT, etag=ETAG, send=0, end=End.CLOSE)
    async with transport(_scenario(step)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            ProtocolError, f'the response to "{url}" broke the HTTP protocol'
        ):
            await _download(
                exchange, sink, request=_request(exchange, attempts=2), seen=seen
            )
        assert _ranges(exchange) == [(None, None), (None, None)]
    (error,) = seen
    assert (error.url, error.attempts_used) == (url, 2)
    assert sink.promoted is None


async def test_a_connection_that_fails_after_a_failed_resume_states_the_attempts(
    transport: OpenTransport,
) -> None:
    """An error before a head states every attempt that the call has counted."""
    origin = Origin(
        "main", connections=(OnConnect.SERVE, OnConnect.SERVE, OnConnect.RESET)
    )
    empty = File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY)
    async with transport(_scenario(_cut(), empty, origin=origin)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            ConnectFailedError,
            f'could not connect to {exchange.origins["main"]} for "{url}"',
        ):
            await _download(exchange, sink, seen=seen)
        assert len(exchange.peer.arrivals) == 2
    (error,) = seen
    assert error.attempts_used == 1
    assert sink.promoted is None


async def test_a_first_request_that_cannot_connect_fails_as_it_is(
    transport: OpenTransport,
) -> None:
    """An error before any attempt counted is the transport's own."""
    origin = Origin("main", listening=False)
    async with transport(_scenario(File(CONTENT), origin=origin)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        seen: list[NetworkError] = []
        with raises_exactly(
            ConnectFailedError,
            f'could not connect to {exchange.origins["main"]} for "{url}"',
        ):
            await _download(exchange, sink, seen=seen)
    (error,) = seen
    assert error.attempts_used == 0
    assert sink.calls == ()


@pytest.mark.parametrize("stated", [0, 1], ids=["uncounted", "counted"])
async def test_a_deadline_that_passes_mid_body_ends_the_download(
    transport: OpenTransport, stated: int
) -> None:
    """A deadline ends the call, as it ends an API read; nothing resumes after it."""
    step = File(CONTENT, etag=ETAG, chunk=1000)
    async with transport(_scenario(step)) as exchange:
        sink = InMemoryPartial()
        url = exchange.url("main", TARGET)
        message = f'the deadline of {DEADLINE:g} s passed for "{url}"'
        error = DeadlineExceededError(
            message, url=RedactedUrl(url), attempts_used=stated
        )
        seen: list[NetworkError] = []
        with raises_exactly(DeadlineExceededError, message):
            await _download(
                exchange,
                sink,
                through=_DeadlinePasses(exchange.transport, error),
                seen=seen,
            )
        assert len(exchange.peer.arrivals) == 1
    assert seen[0].attempts_used == 1
    assert sink.data == CONTENT[:1000]
    assert sink.promoted is None


class _FillingSink(InMemoryPartial):
    """A sink whose disk fills once it holds more than a given count."""

    def __init__(self, room: int) -> None:
        super().__init__()
        self._room = room

    @override
    def append(self, data: bytes) -> None:
        super().append(data)
        if self.held() > self._room:
            msg = "the disk is full"
            raise StoreError(msg)


async def test_a_sink_that_fails_mid_body_ends_the_download(
    transport: OpenTransport,
) -> None:
    """The store's error ends the call, nothing is completed, the connection goes."""
    content = seeded_bytes("a file larger than the disk", 600_000)
    async with transport(_scenario(File(content, etag=ETAG, chunk=1000))) as exchange:
        sink = _FillingSink(room=100_000)
        with raises_exactly(StoreError, "the disk is full"):
            await _download(exchange, sink)
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.CLIENT]
            )
        )
    assert content.startswith(sink.data)
    assert sink.promoted is None


async def test_a_download_canceled_midway_completes_nothing(
    transport: OpenTransport,
) -> None:
    """The sink keeps the bytes that came, never promoted; the connection is let go."""
    held = File(CONTENT, etag=ETAG, send=CUT, end=End.HOLD)
    async with transport(_scenario(held)) as exchange:
        sink = InMemoryPartial()
        results: list[Downloaded] = []
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as group:

                async def cancel_once_bytes_came() -> None:
                    await eventually(lambda: sink.held() == CUT)
                    scope.cancel()

                group.start_soon(cancel_once_bytes_came)
                results.append(await _download(exchange, sink))
        assert scope.cancelled_caught
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.CLIENT]
            )
        )
    assert results == []
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None

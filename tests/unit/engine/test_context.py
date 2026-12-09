# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the adapter's context, `provsnap._engine.context`.

Each test composes a run as the engine does: the fixture server on a data
tree of the test's own, routed beside another origin, under one real
`PoliteClient` on the fake clock, and the in-memory store. A recording
transport of the test's own witnesses what reached each origin, and the
client's events what reached the client. The run's other adapter's origin
is never served: a request that reached it would fail the test. Where a
test needs a redirect, a fake upstream of its own answers both origins,
and the recorder of the other origin witnesses that nothing reached it.
"""

import hashlib
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest
from exact_errors import raises_exactly, untyped

from fakes.blob_store import Damage, MemoryStorage
from fakes.clock import START_WALL, FakeClock
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fault.harness import Steady, expect, info, policy_table, run_scenario
from provsnap._core.adapters import ContentEncoding, PlannedRequest, ResponseClass
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._engine.context import (
    FILE_DEADLINE,
    UNKNOWN_SIZE_DEADLINE,
    Retrieval,
    RetrievalKind,
    RunContext,
    file_deadline,
)
from provsnap._engine.fixture_server import FIXTURE_HOST, FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.routing import RoutingTransport
from provsnap._net.client import PoliteClient
from provsnap._net.errors import (
    RedactedUrl,
    RedirectRefusedError,
    ResponseTooLargeError,
    UrlNotAllowedError,
)
from provsnap._net.limiter import Politeness
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    AdapterContext,
    Headers,
    Method,
    Request,
    Response,
    Transport,
)
from provsnap._store.errors import BlobMismatchError

pytestmark = pytest.mark.anyio

OTHER = UrlOrigin("other.provsnap.invalid")
OTHER_HOST = str(OTHER)
LIMIT = 1 << 20
LISTING = b'{"releases": ["2026-01", "2026-02"]}\n'
ITEMS = bytes(range(256)) * 40
NOT_ALLOWED = "is not allowed: its origin is not one that this client may reach"


class Recorder:
    """A transport of the test's own that records each request it is sent.

    It hands each on to the transport it wraps, or fails the test when it
    wraps none, as for an origin that no request may reach.
    """

    def __init__(self, inner: Transport | None) -> None:
        """Wrap a transport.

        Args:
            inner: The transport that answers, or `None`.
        """
        self.requests: list[Request] = []
        self._inner = inner

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Record the request and hand it on.

        Args:
            request: The request.

        Returns:
            The wrapped transport's exchange.

        Raises:
            AssertionError: If the recorder wraps no transport.
        """
        self.requests.append(request)
        if self._inner is None:
            msg = f"a request reached an origin that none may reach: {request.url}"
            raise AssertionError(msg)
        return self._inner.send(request)


class Upstream:
    """A transport of the test's own: the fixture's origin redirects to the other.

    A request to the fixture's origin is answered with a 302 whose
    `Location` is a URL on the other adapter's origin, but for `/hop`, whose
    redirect stays on the fixture's origin. A request to the other origin is
    answered with a canary, which no read may return.
    """

    def __init__(self, location: str) -> None:
        """Redirect to one URL.

        Args:
            location: The URL on the other origin.
        """
        self._location = location

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Answer the request.

        Args:
            request: The request.

        Returns:
            The exchange.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        url = parse_url(request.url, {FIXTURE_ORIGIN, OTHER})
        if url.origin == FIXTURE_ORIGIN:
            target = f"{FIXTURE_HOST}/away" if url.path == "/hop" else self._location
            fields = (("Location", target), ("Content-Length", "0"))
            yield _response(url.text, 302, fields, b"")
            return
        yield _response(url.text, 200, (("Content-Length", "6"),), b"canary")


def _response(
    url: str, status: int, fields: tuple[tuple[str, str], ...], data: bytes
) -> Response:
    return Response(
        status=status,
        headers=Headers(fields),
        content_encoding=ContentEncoding.IDENTITY,
        body=_chunks(data),
        attempts_used=1,
        url=url,
    )


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    if data:
        yield data


@dataclass
class Rig:
    """One run's context, with the witnesses of what it sent."""

    context: RunContext
    served: list[Request]
    other: list[Request]
    sink: ListSink
    storage: MemoryStorage = field(repr=False)


@asynccontextmanager
async def _rig(  # noqa: PLR0913 - what a test may vary, each a keyword after the first three
    root: Path,
    clock: FakeClock,
    storage: MemoryStorage,
    *,
    hosts: tuple[str, ...],
    max_bytes: int,
    upstream: Transport | None,
) -> AsyncGenerator[Rig]:
    served = Recorder(FixtureServer(root) if upstream is None else upstream)
    other = Recorder(upstream)
    origins = (FIXTURE_ORIGIN, OTHER)
    routing = RoutingTransport(other, local={FIXTURE_ORIGIN: served}, origins=origins)
    table = policy_table({"fixture": FIXTURE_ORIGIN, "other": OTHER})
    sink = ListSink()
    client = PoliteClient(
        routing,
        origins=origins,
        policies=table,
        politeness=Politeness(),
        stored=InMemoryStoredTime(),
        clock=clock,
        source=Steady(0.5),
        sink=sink,
        info=info(),
    )
    async with storage.run() as blobs, client:
        context = RunContext(
            source="fixture",
            hosts=hosts,
            client=client,
            policies=table,
            blobs=blobs,
            clock=clock,
            max_bytes=max_bytes,
        )
        yield Rig(context, served.requests, other.requests, sink, storage)


async def _run(  # noqa: PLR0913 - what a test may vary, each a keyword after the first two
    root: Path,
    work: Callable[[Rig], Awaitable[None]],
    *,
    storage: MemoryStorage | None = None,
    hosts: tuple[str, ...] = (FIXTURE_HOST,),
    max_bytes: int = LIMIT,
    upstream: Transport | None = None,
) -> None:
    # One run, as the fake clock's one participant. An upstream of the
    # test's own answers both origins in place of the fixture server.
    clock = FakeClock()
    kept = MemoryStorage() if storage is None else storage

    async def participant() -> None:
        async with _rig(
            root, clock, kept, hosts=hosts, max_bytes=max_bytes, upstream=upstream
        ) as rig:
            await work(rig)

    await run_scenario(clock, participant)


async def _read(context: RunContext, raw_sha256: str) -> bytes:
    return b"".join([chunk async for chunk in context.read_blob(raw_sha256)])


def _api(path: str) -> PlannedRequest:
    return PlannedRequest(
        url=f"{FIXTURE_HOST}{path}", response_class=ResponseClass.API, normalized=True
    )


def _file(path: str, *, size: int | None, artifact: str | None) -> PlannedRequest:
    return PlannedRequest(
        url=f"{FIXTURE_HOST}{path}",
        response_class=ResponseClass.FILE,
        normalized=True,
        size=size,
        artifact=artifact,
    )


def _retrieval(  # noqa: PLR0913 - a row's parts that vary, each a keyword after the first three
    kind: RetrievalKind,
    path: str,
    data: bytes,
    artifact: str | None = None,
    *,
    started: float = 0.0,
    finished: float = 0.0,
) -> Retrieval:
    return Retrieval(
        source="fixture",
        kind=kind,
        url=RedactedUrl(f"{FIXTURE_HOST}{path}"),
        raw_sha256=digest(data),
        content_sha256=digest(data),
        size=len(data),
        content_encoding=ContentEncoding.IDENTITY,
        artifact=artifact,
        started_at=START_WALL + timedelta(seconds=started),
        finished_at=START_WALL + timedelta(seconds=finished),
        healed=False,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A data tree of the test's own: a listing and a file of items."""
    tree = tmp_path / "data"
    (tree / "files").mkdir(parents=True)
    (tree / "listing.json").write_bytes(LISTING)
    (tree / "files" / "items.bin").write_bytes(ITEMS)
    return tree


def test_a_file_deadline_grows_with_its_declared_size() -> None:
    """Ten minutes, and a second for every 256 KiB; an hour for an unknown size."""
    assert file_deadline(0) == FILE_DEADLINE == 600.0
    assert file_deadline(256 * 1024 * 60) == 660.0
    assert file_deadline(None) == UNKNOWN_SIZE_DEADLINE == 3600.0


async def test_the_context_is_what_an_adapter_works_through(root: Path) -> None:
    """`ty` checks, by these bindings, that the context meets the protocols."""

    async def work(rig: Rig) -> None:
        context: AdapterContext = rig.context
        transport: Transport = context.transport
        retrieved = await context.read_api(_api("/listing.json"))
        assert rig.context.issued(retrieved)
        assert context.clock is rig.context.clock
        assert transport is rig.context.transport

    await _run(root, work)


async def test_a_redirect_to_another_adapter_s_host_is_refused(
    root: Path,
) -> None:
    """The client refuses the hop before it sends it: nothing reaches that host.

    Each request names the adapter's hosts as its origins, and a request of
    the adapter's own that names the other host too names only its own.
    """
    location = f"{OTHER_HOST}/secret.json"
    message = (
        f'the redirect to "{location}" is refused: its origin is not one that'
        " this request may reach"
    )

    async def sent(transport: Transport) -> None:
        request = Request(
            method=Method.GET,
            url=f"{FIXTURE_HOST}/listing.json",
            response_class=ResponseClass.API,
            origins=frozenset({FIXTURE_ORIGIN, OTHER}),
        )
        async with transport.send(request):
            pass

    async def work(rig: Rig) -> None:
        file = _file("/files/items.bin", size=len(ITEMS), artifact="items.bin")
        reads: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: rig.context.read_api(_api("/listing.json")),
            lambda: rig.context.download(file),
            lambda: sent(rig.context.transport),
            # A hop on the adapter's own host is followed, under its origins.
            lambda: rig.context.read_api(_api("/hop")),
        )
        for read in reads:
            error = await expect(RedirectRefusedError, message, read)
            assert error.attempts_used == 1
        assert rig.other == []
        assert [request.origins for request in rig.served] == [
            frozenset({FIXTURE_ORIGIN})
        ] * 5
        assert rig.context.retrievals == ()

    await _run(root, work, upstream=Upstream(location))


async def test_a_read_while_planning_is_stored_and_recorded(root: Path) -> None:
    """A URL read outside the plan is a planning read, its body stored as served."""

    async def work(rig: Rig) -> None:
        retrieved = await rig.context.read_api(f"{FIXTURE_HOST}/listing.json")
        assert retrieved.request is None
        assert retrieved.body == LISTING
        assert retrieved.shown_url == f"{FIXTURE_HOST}/listing.json"
        assert retrieved.raw_sha256 == digest(LISTING)
        assert await _read(rig.context, retrieved.raw_sha256) == LISTING
        assert rig.context.issued(retrieved)
        assert rig.context.retrievals == (
            _retrieval(RetrievalKind.PLANNING, "/listing.json", LISTING),
        )
        (request,) = rig.served
        assert (request.method, request.response_class) == (
            Method.GET,
            ResponseClass.API,
        )
        assert request.deadline == 120.0

    await _run(root, work)


async def test_every_read_while_planning_is_a_planning_read(root: Path) -> None:
    """The phase decides, even for a planned request that names an artifact."""

    async def work(rig: Rig) -> None:
        await rig.context.read_api(_api("/listing.json"))
        await rig.context.download(
            _file("/files/items.bin", size=len(ITEMS), artifact="items.bin")
        )
        assert [(row.kind, row.artifact) for row in rig.context.retrievals] == [
            (RetrievalKind.PLANNING, None),
            (RetrievalKind.PLANNING, None),
        ]

    await _run(root, work)


async def test_a_planned_read_after_planning_is_pinned_or_observed(root: Path) -> None:
    """A request that names an artifact is pinned, and any other observed."""

    async def work(rig: Rig) -> None:
        rig.context.begin_fetch()
        notes = await rig.context.read_api(_api("/listing.json"))
        items = await rig.context.download(
            _file("/files/items.bin", size=len(ITEMS), artifact="items.bin")
        )
        assert items.body is None
        assert items.request is not None
        assert await _read(rig.context, items.raw_sha256) == ITEMS
        assert rig.context.issued(notes)
        assert rig.context.issued(items)
        assert rig.context.retrievals == (
            _retrieval(RetrievalKind.OBSERVED, "/listing.json", LISTING),
            # The second request waits its turn at the group's rate, five a
            # second, on the fake clock.
            _retrieval(
                RetrievalKind.PINNED,
                "/files/items.bin",
                ITEMS,
                "items.bin",
                finished=0.2,
            ),
        )
        _, sent = rig.served
        assert (sent.method, sent.response_class) == (Method.GET, ResponseClass.FILE)
        assert sent.deadline == file_deadline(len(ITEMS))

    await _run(root, work)


async def test_a_url_read_after_planning_is_observed(root: Path) -> None:
    """Only a planned request names an artifact."""

    async def work(rig: Rig) -> None:
        rig.context.begin_fetch()
        await rig.context.read_api(f"{FIXTURE_HOST}/listing.json")
        assert [row.kind for row in rig.context.retrievals] == [RetrievalKind.OBSERVED]
        with raises_exactly(InternalError, "a context's fetch begins once"):
            rig.context.begin_fetch()

    await _run(root, work)


async def test_a_stored_file_is_revalidated(root: Path) -> None:
    """The next run sends the file's ETag, and a 304 hands back the stored blob."""
    storage = MemoryStorage()
    request = _file("/files/items.bin", size=len(ITEMS), artifact="items.bin")
    found: list[str] = []

    async def first(rig: Rig) -> None:
        found.append((await rig.context.download(request)).raw_sha256)

    async def second(rig: Rig) -> None:
        again = await rig.context.download(request)
        assert again.raw_sha256 == found[0]
        assert again.content_encoding is ContentEncoding.IDENTITY
        (sent,) = rig.served
        etag = f'"{hashlib.sha256(ITEMS).hexdigest()}"'
        assert sent.headers.get("If-None-Match") == etag
        assert [row.healed for row in rig.context.retrievals] == [False]

    await _run(root, first, storage=storage)
    await _run(root, second, storage=storage)


async def test_a_heal_is_recorded(root: Path) -> None:
    """A blob that failed its check is downloaded again, and the heal recorded."""
    storage = MemoryStorage()
    request = _file("/files/items.bin", size=len(ITEMS), artifact="items.bin")
    found: list[str] = []

    async def first(rig: Rig) -> None:
        found.append((await rig.context.download(request)).raw_sha256)

    async def second(rig: Rig) -> None:
        with raises_exactly(
            BlobMismatchError,
            f"the blob {found[0]} holds {len(ITEMS) - 1} bytes, not the"
            f" {len(ITEMS)} of its row",
        ):
            await _read(rig.context, found[0])
        await rig.context.download(request)
        assert [row.healed for row in rig.context.retrievals] == [True]

    await _run(root, first, storage=storage)
    storage.damage(found[0], Damage.TRUNCATE)
    await _run(root, second, storage=storage)


async def test_a_file_over_its_declared_size_is_refused(root: Path) -> None:
    """The declared size caps the file, and nothing is recorded."""

    async def work(rig: Rig) -> None:
        with raises_exactly(
            ResponseTooLargeError,
            f'the response from "{FIXTURE_HOST}/files/items.bin" declares a length'
            f" above its cap of {len(ITEMS) - 1} bytes",
        ):
            await rig.context.download(
                _file("/files/items.bin", size=len(ITEMS) - 1, artifact=None)
            )
        assert rig.context.retrievals == ()

    await _run(root, work)


async def test_a_file_of_unknown_size_is_capped_by_the_run(root: Path) -> None:
    """The run's byte ceiling caps it, and its deadline is an hour."""

    async def small(rig: Rig) -> None:
        with raises_exactly(
            ResponseTooLargeError,
            f'the response from "{FIXTURE_HOST}/files/items.bin" declares a length'
            f" above its cap of {len(ITEMS) - 1} bytes",
        ):
            await rig.context.download(
                _file("/files/items.bin", size=None, artifact=None)
            )

    async def large(rig: Rig) -> None:
        await rig.context.download(_file("/files/items.bin", size=None, artifact=None))
        (sent,) = rig.served
        assert sent.deadline == UNKNOWN_SIZE_DEADLINE

    await _run(root, small, max_bytes=len(ITEMS) - 1)
    await _run(root, large, max_bytes=len(ITEMS))


async def test_an_api_status_other_than_200_is_upstream(root: Path) -> None:
    """Exit 6, carrying the status, and nothing is stored."""

    async def work(rig: Rig) -> None:
        error = await expect(
            UpstreamError,
            f'the API read of "{FIXTURE_HOST}/absent.json?key=REDACTED" was'
            " answered with status 404, which it cannot use",
            lambda: rig.context.read_api(f"{FIXTURE_HOST}/absent.json?key=secret"),
        )
        assert error.status == 404
        assert rig.context.retrievals == ()

    await _run(root, work)


async def test_a_download_status_other_than_200_is_upstream(root: Path) -> None:
    """The download's own rule, with the status."""

    async def work(rig: Rig) -> None:
        with raises_exactly(
            UpstreamError,
            f'the download of "{FIXTURE_HOST}/absent.bin" was answered with status'
            " 404, which it cannot use",
        ):
            await rig.context.download(_file("/absent.bin", size=3, artifact=None))
        assert rig.context.retrievals == ()

    await _run(root, work)


async def test_another_adapters_host_is_refused_before_the_client(root: Path) -> None:
    """The client may reach it, and the context refuses it first."""

    async def work(rig: Rig) -> None:
        opened = rig.sink.events
        url = f"{OTHER_HOST}/listing.json?key=secret"
        shown = f'the URL "{OTHER_HOST}/listing.json?key=REDACTED" {NOT_ALLOWED}'
        with raises_exactly(UrlNotAllowedError, shown):
            await rig.context.read_api(url)
        with raises_exactly(UrlNotAllowedError, shown):
            await rig.context.download(
                PlannedRequest(
                    url=url, response_class=ResponseClass.FILE, normalized=False
                )
            )
        request = Request(method=Method.GET, url=url, response_class=ResponseClass.API)
        with raises_exactly(UrlNotAllowedError, shown):
            async with rig.context.transport.send(request):
                pass
        assert rig.other == []
        assert rig.served == []
        assert rig.sink.events == opened

    await _run(root, work)


async def test_the_bound_transport_sends_the_adapters_own_hosts(root: Path) -> None:
    """A request through `transport` goes through the run's one client."""

    async def work(rig: Rig) -> None:
        request = Request(
            method=Method.GET,
            url=f"{FIXTURE_HOST}/listing.json",
            response_class=ResponseClass.API,
            deadline=120.0,
        )
        async with rig.context.transport.send(request) as response:
            assert response.status == 200
        assert len(rig.served) == 1
        assert len(rig.sink.events) > 1

    await _run(root, work)


async def test_the_origin_of_a_planned_request_is_canonical(root: Path) -> None:
    """As the network edge writes it, with a port other than 443."""

    async def work(rig: Rig) -> None:
        context = rig.context
        assert context.origin_of(_api("/listing.json")) == FIXTURE_HOST
        upper = PlannedRequest(
            url="https://FIXTURES.provsnap.invalid:443/x",
            response_class=ResponseClass.API,
            normalized=True,
        )
        assert context.origin_of(upper) == FIXTURE_HOST
        ported = PlannedRequest(
            url="https://other.provsnap.invalid:8443/x",
            response_class=ResponseClass.API,
            normalized=True,
        )
        assert context.origin_of(ported) == "https://other.provsnap.invalid:8443"
        with raises_exactly(
            UrlNotAllowedError, f'the URL "{OTHER_HOST}/x" {NOT_ALLOWED}'
        ):
            context.origin_of(
                PlannedRequest(
                    url=f"{OTHER_HOST}/x",
                    response_class=ResponseClass.API,
                    normalized=True,
                )
            )
        with raises_exactly(InternalError, "expected a PlannedRequest, not str"):
            context.origin_of(untyped("https://fixtures.provsnap.invalid/x"))

    await _run(root, work, hosts=(FIXTURE_HOST, "https://other.provsnap.invalid:8443"))


async def test_an_equal_artifact_was_not_issued(root: Path) -> None:
    """Only the very object that the context returned was issued by it."""

    async def work(rig: Rig) -> None:
        retrieved = await rig.context.read_api(f"{FIXTURE_HOST}/listing.json")
        copy = type(retrieved)(
            request=retrieved.request,
            shown_url=retrieved.shown_url,
            raw_sha256=retrieved.raw_sha256,
            content_sha256=retrieved.content_sha256,
            size=retrieved.size,
            content_encoding=retrieved.content_encoding,
            body=retrieved.body,
        )
        assert rig.context.issued(retrieved)
        assert not rig.context.issued(copy)

    await _run(root, work)


async def test_a_request_of_the_wrong_class_is_misuse(root: Path) -> None:
    """Each method takes its own response class, and nothing is sent."""

    async def work(rig: Rig) -> None:
        with raises_exactly(
            InternalError, "read_api takes an api request, not one of class file"
        ):
            await rig.context.read_api(_file("/x", size=1, artifact=None))
        with raises_exactly(
            InternalError, "download takes a file request, not one of class api"
        ):
            await rig.context.download(_api("/x"))
        with raises_exactly(
            InternalError, "expected a PlannedRequest or a URL, not bytes"
        ):
            await rig.context.read_api(untyped(b"https://x"))
        with raises_exactly(InternalError, "expected a PlannedRequest, not str"):
            await rig.context.download(untyped(f"{FIXTURE_HOST}/x"))
        assert rig.served == []

    await _run(root, work)


@pytest.mark.parametrize(
    ("hosts", "max_bytes", "message"),
    [
        (
            ("https://Fixtures.provsnap.invalid",),
            LIMIT,
            "a context's hosts are each the canonical text of an origin",
        ),
        (
            ("https://fixtures.provsnap.invalid:443",),
            LIMIT,
            "a context's hosts are each the canonical text of an origin",
        ),
        (
            (FIXTURE_HOST,),
            -1,
            "a context's byte ceiling is a whole number of bytes, zero or more",
        ),
    ],
    ids=["case", "default-port", "ceiling"],
)
async def test_a_context_is_bound_to_canonical_hosts(
    root: Path, hosts: tuple[str, ...], max_bytes: int, message: str
) -> None:
    """Discovery checked the hosts, so another form is a defect."""

    async def work(rig: Rig) -> None:
        with raises_exactly(InternalError, message):
            RunContext(
                source="fixture",
                hosts=hosts,
                client=rig.context.transport,
                policies=policy_table({"fixture": FIXTURE_ORIGIN}),
                blobs=untyped(None),
                clock=rig.context.clock,
                max_bytes=max_bytes,
            )

    await _run(root, work)

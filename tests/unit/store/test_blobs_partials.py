# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for a download's partial file: its key, its sink, its takeover, its end.

A download's partial is keyed by the SHA-256 of its request URL's canonical
text, as the download keys it. Its row stores the head that began it,
written through the event loop behind the catalog's limiter before the first
body byte (ADR 0074, ADR 0075). A later run takes over a partial that no one
holds, and resumes it once the disk has room for what it lacks (ADR 0076).
The run's close removes every temporary file it holds, except, when the run
ends by anything but its own normal return, a partial that a later run
could resume (ADR 0075).
"""

import contextlib
import errno
import os
import random
import sqlite3
import threading
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import override

import anyio
import anyio.lowlevel
import pytest
from anyio import from_thread, to_thread
from exact_errors import raises_exactly, untyped

from fakes.clock import START_WALL, FakeClock
from fakes.disk import Fail, Hold, Run, ScriptedDisk, Step
from fakes.transport import FakeTransport, fake_ports
from fault.harness import eventually, origins_of, policy_table
from fault.scenarios import File, Origin, Reply, Route, Scenario, strong_etag
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._net.download import Downloaded, FileHead, download, url_sha256
from provsnap._net.policy import GroupPolicy, Host, HostKind, ResumeRule
from provsnap._net.urls import ParsedUrl, parse_url
from provsnap._ports import (
    Clock,
    ContentEncoding,
    Method,
    NotModified,
    PartialRow,
    Request,
    ResponseClass,
)
from provsnap._store.blobs import StoreBlobs, StoreDownloadOfRun
from provsnap._store.catalog import BUSY_RETRY, CatalogSettings, SqliteCatalog
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import IoFailedError, NoSpaceError
from provsnap._store.files import StoreFiles
from provsnap._store.layout import HOME_VARIABLE, TMP
from provsnap._store.store import RunOptions, RunStore, open_run
from storecheck import Temporary, check_store

pytestmark = pytest.mark.anyio

SEED = 20261203
CHUNK = 7
FILES = "files.example.org"
NEVER = "never.example.org"
POLICY = GroupPolicy(
    name="files",
    hosts=(
        Host(host=FILES, kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG),
        Host(host=NEVER, kind=HostKind.FILE, resume=ResumeRule.NEVER),
    ),
    rate=1.0,
    connections=2,
)
STRONG = '"v1"'
WEAK = 'W/"v1"'
LARGE = bytes(range(256)) * 8
PLAIN = b"a file whose download starts over\n"
OTHER = b"another file whose download starts over\n"


def url(path: str, host: str = FILES) -> ParsedUrl:
    """Parse a URL on one of the policy's hosts.

    Args:
        path: The path.
        host: The host.

    Returns:
        The URL.
    """
    return parse_url(f"https://{host}{path}", POLICY.origins)


A = url("/a.bin")
B = url("/b.bin")


def head_of(target: ParsedUrl, data: bytes, *, etag: str | None = STRONG) -> FileHead:
    """Give the head of a 200 from the request's own URL.

    Args:
        target: The request's URL.
        data: The file.
        etag: Its ETag, or `None`.

    Returns:
        The head.
    """
    return FileHead(url_sha256=url_sha256(target.text), length=len(data), etag=etag)


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
    source: random.Random = field(default_factory=lambda: random.Random(SEED))  # noqa: S311 - names, not secrets

    @property
    def location(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def run(
        self,
        *,
        disk: Disk | None = None,
        clock: Clock | None = None,
        user: int | None = None,
        catalog: CatalogSettings | None = None,
    ) -> AbstractAsyncContextManager[RunStore]:
        """Open one run on the store.

        Args:
            disk: The disk, the system's by default.
            clock: The clock, a fake one by default.
            user: The user who runs it, the process's own by default; another
                one opens the store as a member of a shared store.
            catalog: How the catalog is opened.

        Returns:
            The run's context.
        """
        options = RunOptions(
            disk=disk or SystemDisk(), chunk_size=CHUNK, catalog=catalog
        )
        access = (
            Access(user=os.geteuid())
            if user is None
            else Access(user=user, shared=True)
        )
        return open_run(
            {HOME_VARIABLE: str(self.location)},
            platform="linux",
            home=self.base,
            access=access,
            clock=clock or FakeClock(),
            source=self.source,
            notice=lambda notice: notice,
            options=options,
        )

    def temporaries(self) -> list[str]:
        """List the names in `tmp/`.

        Returns:
            The names, sorted.
        """
        return sorted(entry.name for entry in (self.location / TMP).iterdir())


class _RunFailedError(UpstreamError):
    """An upstream error that ends a run in a test."""


def failed() -> _RunFailedError:
    """Give the error that ends a run in a test.

    Returns:
        The error.
    """
    msg = "the test's run failed"
    return _RunFailedError(msg, status=503)


@asynccontextmanager
async def failing(place: Place) -> AsyncGenerator[RunStore]:
    """Run a run that ends by an error once its block ends.

    Args:
        place: The store's place.

    Yields:
        The run's store.
    """
    with contextlib.suppress(_RunFailedError):
        async with place.run() as run:
            yield run
            raise failed()


async def write(
    download: StoreDownloadOfRun, data: bytes, head: FileHead | None = None
) -> None:
    """Write into a download's partial file as a download does.

    Args:
        download: The store's side of the download.
        data: The bytes to append.
        head: The head to start the partial over with first, or `None`.
    """
    sink = download.sink

    def run() -> None:
        if head is not None:
            sink.start_over(head)
        sink.append(data)

    await to_thread.run_sync(run)


async def held(download: StoreDownloadOfRun) -> bytes:
    """Read back what a download's partial file holds.

    Args:
        download: The store's side of the download.

    Returns:
        The bytes.
    """
    sink = download.sink

    def run() -> bytes:
        data = b"".join(sink.read_back())
        assert len(data) == sink.held()
        return data

    return await to_thread.run_sync(run)


async def keep_partial(
    place: Place, target: ParsedUrl, data: bytes, head: FileHead
) -> None:
    """Leave a partial that a later run could resume, as a failed run does.

    Args:
        place: The store's place.
        target: The request's URL.
        data: The bytes that the partial holds.
        head: The head that began them.
    """
    async with (
        failing(place) as run,
        run.blobs.open_download(target, policy=POLICY) as opened,
    ):
        await write(opened, data, head)


async def test_the_stores_key_is_the_downloads_own(tmp_path: Path) -> None:
    """The store keys a request as the download does, from the URL's canonical text.

    The download's head names the URL that answered by the same key, and a
    later run's revalidation of the request is answered by the download.
    """
    etag = strong_etag("k1")
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route(
                "main",
                "GET",
                "/a.bin",
                (File(PLAIN, etag=etag), Reply(304, headers=(("ETag", etag),))),
            ),
        ),
    )
    ports = fake_ports(scenario)
    origins = origins_of({"main": ports["main"]})
    table = policy_table(origins)
    policy = table.group_for(origins["main"])
    fake = FakeTransport(scenario, ports=ports, policies=table)
    # A spelling that is not canonical, which the URL rules make canonical.
    spelled = f"https://LOCALHOST:{origins['main'].port}/./x/../a.bin"
    request = Request(
        method=Method.GET, url=spelled, response_class=ResponseClass.FILE, deadline=60.0
    )
    parsed = parse_url(spelled, policy.origins)
    place = Place(tmp_path)
    async with (
        place.run() as run,
        run.blobs.open_download(parsed, policy=policy) as opened,
    ):
        assert opened.request_key == url_sha256(
            parse_url(request.url, policy.origins).text
        )
        result = await download(
            fake, request, policy=policy, sink=opened.sink, limit=1 << 20
        )
        assert isinstance(result, Downloaded)
        assert result.head.url_sha256 == opened.request_key
        await opened.promote(result)
    async with (
        place.run() as run,
        run.blobs.open_download(parsed, policy=policy) as opened,
    ):
        assert opened.etag == etag
        answer = await download(
            fake,
            request,
            policy=policy,
            sink=opened.sink,
            limit=1 << 20,
            partial=opened.partial,
            revalidate=opened.etag,
        )
        assert answer == NotModified(etag=etag, attempts=1)
        assert (await opened.take_stored(answer)).raw_sha256 == digest(PLAIN)
    fake.check()
    assert [arrival.header("If-None-Match") for arrival in fake.arrivals] == [
        None,
        etag,
    ]


async def test_starting_over_stores_the_head_before_the_first_body_byte(
    tmp_path: Path,
) -> None:
    """The partial's row holds its new head as soon as the sink starts over."""
    place = Place(tmp_path)
    head = FileHead(
        url_sha256=url_sha256(url("/moved/a.bin").text),
        length=len(LARGE),
        etag=STRONG,
        last_modified="Tue, 01 Dec 2026 00:00:00 GMT",
    )
    async with (
        place.run() as run,
        run.blobs.open_download(A, policy=POLICY) as opened,
    ):
        await write(opened, b"", head)
        (name,) = place.temporaries()
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == (
            PartialRow(
                name=name,
                request_key=url_sha256(A.text),
                length=len(LARGE),
                etag=STRONG,
                last_modified="Tue, 01 Dec 2026 00:00:00 GMT",
                final_url_key=head.url_sha256,
                created=START_WALL,
            ),
        )
        assert await held(opened) == b""


class SteppingClock:
    """A clock whose every wait ends at once, moving its time to the wait's end.

    It records each wait, so that a test sees that the catalog waited through
    the clock, on any backend and from any task.
    """

    def __init__(self) -> None:
        """Start at time zero, with no wait recorded."""
        self.now = 0.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        """Return the time.

        Returns:
            The time.
        """
        return self.now

    def wall(self) -> datetime:
        """Return a fixed wall-clock time.

        Returns:
            The time.
        """
        return START_WALL + timedelta(seconds=self.now)

    async def wait_until(self, when: float) -> None:
        """Record a wait, and end it at once.

        Args:
            when: Its end.
        """
        self.waits.append(when - self.now)
        self.now = max(self.now, when)
        await anyio.lowlevel.checkpoint()


def _busy() -> sqlite3.Error:
    error = sqlite3.OperationalError("database is locked, as the test says")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    error.sqlite_errorname = "SQLITE_BUSY"
    return error


@dataclass
class Statements:
    """What a scripted connection saw: who wrote partial rows, and how many at once."""

    busy: int = 1
    active: int = 0
    most: int = 0
    writers: list[int] = field(default_factory=list)
    _guard: threading.Lock = field(default_factory=threading.Lock)

    def factory(self) -> type[sqlite3.Connection]:
        """Make a connection that records its statements and fails one as busy.

        Returns:
            The class.
        """
        seen = self

        class Scripted(sqlite3.Connection):
            @override
            def execute(self, sql: str, parameters: object = (), /) -> sqlite3.Cursor:
                writes = sql.startswith("INSERT INTO partials")
                with seen._guard:
                    seen.active += 1
                    seen.most = max(seen.most, seen.active)
                    fail = writes and seen.busy > 0
                    if writes:
                        seen.busy -= int(fail)
                        seen.writers.append(threading.get_ident())
                try:
                    if fail:
                        raise _busy()
                    return super().execute(sql, untyped(parameters))
                finally:
                    with seen._guard:
                        seen.active -= 1

        return Scripted


async def test_two_downloads_that_start_over_at_once_write_their_rows_in_turn(
    tmp_path: Path,
) -> None:
    """Each sink's row is written on the event loop, one call at a time.

    The first write meets a busy catalog, waits through the clock, and stores
    its head before its download's first body byte.
    """
    place = Place(tmp_path)
    statements = Statements()
    clock = SteppingClock()
    disk = ScriptedDisk(SystemDisk())
    sinks: list[int] = []

    def truncated() -> None:
        sinks.append(threading.get_ident())

    for nth in (1, 2):
        disk.on(Step.TRUNCATE, Run(truncated), nth=nth)
    stored: dict[str, tuple[PartialRow, ...]] = {}
    settings = CatalogSettings(factory=statements.factory())
    async with place.run(disk=disk, clock=clock, catalog=settings) as run:
        catalog = run.blobs.catalog

        async def start(
            opened: StoreDownloadOfRun, target: ParsedUrl, data: bytes
        ) -> None:
            sink, key = opened.sink, url_sha256(target.text)

            def work() -> None:
                sink.start_over(head_of(target, data))
                stored[target.text] = from_thread.run(partial(catalog.partials, key))
                sink.append(data)

            await to_thread.run_sync(work)

        async with (
            run.blobs.open_download(A, policy=POLICY) as first,
            run.blobs.open_download(B, policy=POLICY) as second,
            anyio.create_task_group() as group,
        ):
            group.start_soon(partial(start, first, A, PLAIN))
            group.start_soon(partial(start, second, B, OTHER))
    assert statements.most == 1
    assert clock.waits == [BUSY_RETRY]
    assert [row.length for row in stored[A.text]] == [len(PLAIN)]
    assert [row.length for row in stored[B.text]] == [len(OTHER)]
    # Each row was written in a thread of the catalog's own, never in the
    # sink's, which waited for it.
    assert len(statements.writers) == 3
    assert not set(statements.writers) & set(sinks)


async def test_a_kept_partial_is_taken_over_and_resumed(tmp_path: Path) -> None:
    """A later run takes over a kept partial, with its head, its bytes, and its time."""
    place = Place(tmp_path)
    head = head_of(A, LARGE)
    await keep_partial(place, A, LARGE[:1000], head)
    later = FakeClock(wall=START_WALL + timedelta(days=1))
    async with place.run(clock=later) as run:
        async with run.blobs.open_download(A, policy=POLICY) as opened:
            assert (opened.partial, opened.etag) == (head, None)
            assert await held(opened) == LARGE[:1000]
            # Starting over keeps the time at which the partial was made.
            await write(opened, LARGE[:10], head)
            (row,) = await run.blobs.catalog.partials(url_sha256(A.text))
            assert row.created == START_WALL
            await write(opened, LARGE[10:])
            promoted = await opened.promote(
                Downloaded(
                    raw_sha256=digest(LARGE),
                    head=head,
                    content_encoding=ContentEncoding.IDENTITY,
                    attempts=1,
                    restarts=0,
                )
            )
        assert promoted.blob.raw_sha256 == digest(LARGE)
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == ()
    assert place.temporaries() == []
    assert check_store(place.location, root_created=True) == []


async def test_a_partial_longer_than_its_head_is_offered_with_no_head(
    tmp_path: Path,
) -> None:
    """A partial that holds more than its head's length is no part of that file."""
    place = Place(tmp_path)
    head = head_of(A, PLAIN)
    await keep_partial(place, A, PLAIN, head)
    (name,) = place.temporaries()
    path = place.location / TMP / name
    path.write_bytes(PLAIN + b"and more")
    async with (
        place.run() as run,
        run.blobs.open_download(A, policy=POLICY) as opened,
    ):
        assert (opened.partial, opened.etag) == (None, None)
        assert await held(opened) == PLAIN + b"and more"
        await write(opened, b"", head)
        assert await held(opened) == b""


async def test_a_row_whose_file_is_missing_is_deleted(tmp_path: Path) -> None:
    """A partial row whose file is gone is deleted, and the run starts its own."""
    place = Place(tmp_path)
    await keep_partial(place, A, LARGE[:100], head_of(A, LARGE))
    (name,) = place.temporaries()
    (place.location / TMP / name).unlink()
    async with (
        place.run() as run,
        run.blobs.open_download(A, policy=POLICY) as opened,
    ):
        assert opened.partial is None
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == ()
        assert place.temporaries() != [name]


async def test_a_partial_that_another_user_owns_is_left_alone(tmp_path: Path) -> None:
    """In a shared store, a member does not take over another member's partial."""
    place = Place(tmp_path)
    head = head_of(A, LARGE)
    await keep_partial(place, A, LARGE[:100], head)
    (name,) = place.temporaries()
    async with (
        place.run(user=os.geteuid() + 1) as run,
        run.blobs.open_download(A, policy=POLICY) as opened,
    ):
        assert opened.partial is None
        assert await held(opened) == b""
        assert name in place.temporaries()
    assert place.temporaries() == [name]


async def test_a_resumed_partial_needs_what_it_lacks_and_its_unpacked_size(
    tmp_path: Path,
) -> None:
    """A partial is resumed only when the disk has the rest of its length and more."""
    place = Place(tmp_path)
    await keep_partial(place, A, LARGE[:1000], head_of(A, LARGE))
    need = len(LARGE) - 1000 + 10
    short = ScriptedDisk(SystemDisk(), free_space=need - 1)
    message = (
        f"the store's tmp has {need - 1} bytes free, fewer than the {need} bytes needed"
    )
    with contextlib.suppress(_RunFailedError):
        async with place.run(disk=short) as run:
            with raises_exactly(NoSpaceError, message):
                async with run.blobs.open_download(A, policy=POLICY, unpacked=10):
                    pass
            raise failed()
    async with (
        place.run(disk=ScriptedDisk(SystemDisk(), free_space=need)) as run,
        run.blobs.open_download(A, policy=POLICY, unpacked=10) as opened,
    ):
        assert await held(opened) == LARGE[:1000]


async def test_starting_over_needs_the_length_and_the_unpacked_size(
    tmp_path: Path,
) -> None:
    """A partial starts over only when the disk has its length and unpacked size."""
    need = len(PLAIN) + 10
    disk = ScriptedDisk(SystemDisk(), free_space=need - 1)
    message = (
        f"the store's tmp has {need - 1} bytes free, fewer than the {need} bytes needed"
    )
    async with (
        Place(tmp_path).run(disk=disk) as run,
        run.blobs.open_download(A, policy=POLICY, unpacked=10) as opened,
    ):
        with raises_exactly(NoSpaceError, message):
            await write(opened, b"", head_of(A, PLAIN))
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == ()


async def _stop(scope: anyio.CancelScope, ending: str) -> None:
    if ending == "cancellation":
        scope.cancel()
        await anyio.lowlevel.checkpoint()
    elif ending == "interrupt":
        raise KeyboardInterrupt
    elif ending == "error":
        raise failed()


@pytest.mark.parametrize("ending", ["return", "error", "interrupt", "cancellation"])
async def test_the_close_keeps_only_resumable_partials_on_any_end_but_a_return(
    tmp_path: Path, ending: str
) -> None:
    """A run's close removes its temporaries, but a failed run keeps a resumable one.

    Only a partial with a strong ETag, from a host that resumes, with its head
    stored, is kept, with its row.
    """
    place = Place(tmp_path)
    never = url("/c.bin", NEVER)
    resumable = head_of(A, LARGE)
    kept: list[str] = []
    with (
        anyio.CancelScope() as scope,
        contextlib.suppress(_RunFailedError, KeyboardInterrupt),
    ):
        async with place.run() as run:
            store = run.blobs
            async with store.open_download(A, policy=POLICY) as opened:
                await write(opened, LARGE[:100], resumable)
            async with store.open_download(B, policy=POLICY) as opened:
                await write(opened, LARGE[:100], head_of(B, LARGE, etag=WEAK))
            async with store.open_download(never, policy=POLICY) as opened:
                await write(opened, LARGE[:100], head_of(never, LARGE))
            async with store.open_download(url("/d.bin"), policy=POLICY):
                pass
            names = place.temporaries()
            assert len(names) == 4
            rows = await store.catalog.partials(url_sha256(A.text))
            kept.extend(row.name for row in rows)
            await _stop(scope, ending)
    assert scope.cancel_called is (ending == "cancellation")
    if ending == "return":
        assert place.temporaries() == []
        assert check_store(place.location, root_created=True) == []
        return
    assert len(kept) == 1
    assert place.temporaries() == kept
    assert (
        check_store(place.location, temporaries=(Temporary.PARTIAL,), root_created=True)
        == []
    )
    async with place.run() as run:
        for target in (B, never):
            assert await run.blobs.catalog.partials(url_sha256(target.text)) == ()
        async with run.blobs.open_download(A, policy=POLICY) as opened:
            assert opened.partial == resumable


async def test_the_close_passes_over_a_removal_past_its_bound(tmp_path: Path) -> None:
    """A removal that hangs is passed over once the close's bound has passed.

    Only the blob store's own bound is short, so that no other part's close
    depends on how fast the disk is.
    """
    place = Place(tmp_path)
    disk = ScriptedDisk(SystemDisk())
    hold = Hold()
    disk.on(
        Step.REMOVE,
        hold,
        match=lambda name: name is not None and name.startswith("partial-"),
    )
    clock = FakeClock()
    root = StoreRoot.open(disk, place.location, Access(user=os.geteuid()))
    try:
        files = StoreFiles(root, place.source, chunk_size=CHUNK)
        files.check_directories(create=True)
        async with await SqliteCatalog.open(root, place.location, clock=clock) as real:
            store = StoreBlobs(files, real, clock=clock, close_grace=0.05)
            try:
                async with store.open_download(A, policy=POLICY):
                    pass
                await store.close(returned=True)
                # The close returned with the removal held, wherever its
                # abandoned thread was when the bound passed.
                await eventually(hold.reached.is_set)
                assert len(place.temporaries()) == 1
            finally:
                hold.release()
            # The removal passed over finishes once it is let go.
            await eventually(lambda: not place.temporaries())
    finally:
        root.close()


async def run_holding_a_partial(place: Place, disk: Disk, *, fails: bool) -> None:
    """Run a run that opens one download, ends it with nothing, and then ends.

    Args:
        place: The store's place.
        disk: The store's disk.
        fails: Whether the run ends by an error, rather than its own return.

    Raises:
        _RunFailedError: When the run fails.
    """
    async with place.run(disk=disk) as run:
        async with run.blobs.open_download(A, policy=POLICY):
            pass
        if fails:
            raise failed()


def _failing_removals() -> ScriptedDisk:
    disk = ScriptedDisk(SystemDisk())
    disk.on(
        Step.REMOVE,
        Fail(errno.EIO),
        match=lambda name: name is not None and name.startswith("partial-"),
    )
    return disk


async def test_a_close_that_fails_is_raised_after_a_return(tmp_path: Path) -> None:
    """A temporary that cannot be removed fails a run that returned."""
    place = Place(tmp_path)
    # The run draws its ID, 32 bits, and then the partial's name, 128 bits.
    probe = random.Random()  # noqa: S311 - names, not secrets
    probe.setstate(place.source.getstate())
    probe.getrandbits(32)
    name = f"partial-{probe.getrandbits(128):032x}"
    message = f"the store's tmp/{name} cannot be removed (EIO)"
    with raises_exactly(IoFailedError, message):
        await run_holding_a_partial(place, _failing_removals(), fails=False)


async def test_a_close_that_fails_after_a_failed_run_is_passed_over(
    tmp_path: Path,
) -> None:
    """After a failed run, a failure to remove a temporary leaves the run's error."""
    place = Place(tmp_path)
    with pytest.raises(ExceptionGroup) as caught:
        await run_holding_a_partial(place, _failing_removals(), fails=True)
    assert [type(error) for error in caught.value.exceptions] == [_RunFailedError]


async def test_a_sink_refuses_a_head_of_another_type(tmp_path: Path) -> None:
    """A sink is started over with a `FileHead` and nothing else."""
    async with (
        Place(tmp_path).run() as run,
        run.blobs.open_download(A, policy=POLICY) as opened,
    ):
        sink = opened.sink
        with raises_exactly(InternalError, "expected a FileHead, not dict"):
            await to_thread.run_sync(lambda: sink.start_over(untyped({})))
        with raises_exactly(InternalError, "a temporary file is given bytes to append"):
            await to_thread.run_sync(lambda: sink.append(untyped("text")))

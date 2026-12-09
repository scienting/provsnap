# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for a run journal's sink, its writer, and its close, `provsnap._store.journal`.

The sink takes each event of the network edge without waiting, and the
writer drains them into the file in batches. A stream that fills up, a
second client, and a call on the file that fails each end the run with its
error from the writer's task. The journal's context raises it in a group,
which these tests rank as a run's composer does (ADR 0070). The close
writes what is left, the client's `closed` event last, on every way out of
the run, within a bound.

The tests run on the in-memory disk of `fakes.disk`, wrapped in its
scripted disk where a test holds, fails, or stalls a call, and one test
composes a real network client over the fake transport.
"""

import errno
import os
import random
import threading
from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import NoReturn, override

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.disk import Fail, Hold, MemoryDisk, Run, ScriptedDisk, Step
from fakes.sinks import ListSink
from fault.harness import Rig, Spec, fetch, get, open_fake, run_scenario, table
from fault.scenarios import Origin, Reply, Route, Scenario
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._engine.groups import one_error
from provsnap._net.errors import RedactedUrl
from provsnap._net.events import (
    EVENTS,
    AttemptEvent,
    ClosedEvent,
    EventSink,
    GroupRate,
    HeaderState,
    HopEvent,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
    ThrottleStatus,
    TransportInfo,
    TrustSource,
    WaitEvent,
    WaitReason,
)
from provsnap._ports import Method
from provsnap._store.disk import Access, StoreRoot
from provsnap._store.errors import IoFailedError, NoSpaceError
from provsnap._store.journal import QUEUE_EVENTS, Journal, open_journal
from provsnap._store.layout import JOURNAL_NAME, ROOT, RUNS, make_run_id

pytestmark = pytest.mark.anyio

STORE = Path("/home/ada/store")
WALL = datetime(2026, 12, 3, 10, 15, 0, tzinfo=UTC)
SEED = 20261203
WAIT = 30.0
"""The most seconds a test waits for a held call to be reached, which only
keeps a defect from hanging the suite."""

INFO = TransportInfo(
    contact="hello@scient.ing",
    default_contact=True,
    trust_source=TrustSource.OPENSSL_DEFAULT,
    ca_bundle_added=False,
    library="httpx2",
    library_version="2.17.0",
)
TARGET = RedactedUrl("/rest/v1/core/entry/4HHB?key=REDACTED")
ORIGIN = "https://data.rcsb.org"


def _opened(seq: int = 0) -> OpenedEvent:
    return OpenedEvent(
        seq=seq,
        monotonic=float(seq),
        wall=WALL,
        transport=INFO,
        rates=(GroupRate(group="rcsb-api", rate=10.0),),
    )


def _attempt(seq: int) -> AttemptEvent:
    return AttemptEvent(
        seq=seq,
        monotonic=float(seq),
        wall=WALL,
        origin=ORIGIN,
        method=Method.GET,
        target=TARGET,
        attempt=1,
        status=200,
        body_bytes=seq,
    )


def _closed(seq: int) -> ClosedEvent:
    return ClosedEvent(seq=seq, monotonic=float(seq), wall=WALL)


A_RUN: tuple[NetEvent, ...] = (
    _opened(),
    _attempt(1),
    HopEvent(
        seq=2,
        monotonic=2.0,
        wall=WALL,
        origin=ORIGIN,
        method=Method.GET,
        target=RedactedUrl("/next"),
        attempt=1,
        hop=1,
        status=None,
        body_bytes=0,
        byte_range="bytes=100-",
        error="net.connect_failed",
        throttling=HeaderState.MISSING,
    ),
    WaitEvent(
        seq=3,
        monotonic=3.0,
        wall=WALL,
        origin=ORIGIN,
        method=Method.POST,
        target=TARGET,
        attempt=2,
        group="rcsb-api",
        reason=WaitReason.RETRY,
        seconds=0.25,
    ),
    ThrottleEvent(
        seq=4,
        monotonic=4.0,
        wall=WALL,
        group="rcsb-api",
        status=ThrottleStatus.YELLOW,
        rate=5.0,
    ),
    _closed(5),
)
"""One event of each kind, as one client records them."""


def _source() -> random.Random:
    return random.Random(SEED)  # noqa: S311 - a seeded source for a test, not a secret


RUN_ID = make_run_id(FakeClock(wall=WALL), _source())
"""The ID of every run of these tests."""

JOURNAL = PurePosixPath("runs", RUN_ID, JOURNAL_NAME)
SUBJECT = f"the store's runs/{RUN_ID}/run.jsonl"


@pytest.fixture
def memory() -> Iterator[MemoryDisk]:
    """A memory disk with `/home/ada` made, which leaks no descriptor.

    Yields:
        The disk.
    """
    disk = MemoryDisk()
    disk.make_tree("/home/ada")
    yield disk
    assert disk.open_handles == 0


@pytest.fixture
def disk(memory: MemoryDisk) -> ScriptedDisk:
    """A scripted disk over the memory disk.

    Args:
        memory: The memory disk.

    Returns:
        The scripted disk.
    """
    return ScriptedDisk(memory)


@contextmanager
def _root(disk: ScriptedDisk | MemoryDisk) -> Generator[StoreRoot]:
    root = StoreRoot.open(disk, STORE, Access(user=1000))
    try:
        yield root
    finally:
        root.close()


async def _run(
    root: StoreRoot,
    body: Callable[[Journal], Awaitable[object]],
    *,
    bound: int = QUEUE_EVENTS,
    close_grace: float = 5.0,
) -> None:
    """Run a body inside a journal, and raise one error in place of the group.

    The group's first error by the order of ADR 0070 is raised, as the code
    that composes a run raises it.
    """
    try:
        async with open_journal(
            root,
            clock=FakeClock(wall=WALL),
            source=_source(),
            bound=bound,
            close_grace=close_grace,
        ) as journal:
            assert journal.run_id == RUN_ID
            assert journal.path == JOURNAL
            await body(journal)
    except BaseExceptionGroup as group:
        error = one_error(group)
    else:
        return
    raise error


def _lines(memory: MemoryDisk) -> list[bytes]:
    # The journal's lines after the first.
    first, *rest = memory.read_file(STORE / JOURNAL).splitlines(keepends=True)
    assert first.startswith(b'{"format_version":1,')
    return rest


def _line(event: NetEvent) -> bytes:
    return EVENTS.dump_json(event) + b"\n"


async def _reached(event: threading.Event) -> None:
    # Waits in a worker thread, so that the event loop runs the writer.
    assert await anyio.to_thread.run_sync(lambda: event.wait(WAIT))


async def _until_canceled(canceled: list[str]) -> None:
    # The rest of a run, which the journal's failure cancels. The
    # cancellation itself is recorded, so that a test tells a run canceled
    # from one ended by the bound, which only keeps a defect from hanging
    # the suite.
    try:
        with anyio.fail_after(WAIT):
            await anyio.sleep_forever()
    except anyio.get_cancelled_exc_class():
        canceled.append("canceled")
        raise


def _calls_on_the_journal(disk: ScriptedDisk) -> list[Step]:
    return [
        call.step
        for call in disk.calls
        if call.name == JOURNAL_NAME
        and call.step in {Step.WRITE, Step.SYNC, Step.CLOSE}
    ]


def _stall() -> None:
    # Stands for a disk that does not answer: waits on the event loop until
    # the writer is canceled, which only the close's bound does. The thread
    # sees the cancellation as an error of its backend's, passed over here,
    # so that the call then goes on as a slow disk's would. A wait that
    # outlasts its own bound, which only keeps a defect from hanging the
    # suite, fails the call instead, and so the test.
    try:
        anyio.from_thread.run(partial(anyio.sleep, WAIT))
    except BaseException:  # noqa: BLE001 - the cancellation, of either backend's class
        return
    raise OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))


# The lines.


async def test_each_event_is_one_line_as_the_events_serialize_it(
    memory: MemoryDisk,
) -> None:
    """The file holds the first line and the events, in order, and nothing else."""

    async def body(journal: Journal) -> None:
        for event in A_RUN:
            journal.sink(event)

    with _root(memory) as root:
        await _run(root, body)
    lines = _lines(memory)
    assert lines == [_line(event) for event in A_RUN]
    assert [EVENTS.validate_json(line) for line in lines] == list(A_RUN)
    assert lines[-1] == _line(_closed(5))


async def test_a_journal_with_no_event_holds_its_first_line(memory: MemoryDisk) -> None:
    """A run that sent nothing still has a journal."""

    async def body(journal: Journal) -> None:
        del journal

    with _root(memory) as root:
        await _run(root, body)
    assert _lines(memory) == []


async def test_many_events_reach_the_file_in_order(memory: MemoryDisk) -> None:
    """Events handed over between the writer's batches all arrive, in order."""
    events = [_opened(), *(_attempt(seq) for seq in range(1, 2500)), _closed(2500)]

    async def body(journal: Journal) -> None:
        for index, event in enumerate(events):
            journal.sink(event)
            if index % 97 == 0:
                await anyio.lowlevel.checkpoint()

    with _root(memory) as root:
        await _run(root, body)
    assert _lines(memory) == [_line(event) for event in events]


async def test_the_writer_writes_in_batches_and_syncs_once_at_the_close(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """Events that arrive while a write is held go in one later write, with no sync."""
    hold = Hold(timeout=WAIT)

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, hold, match=JOURNAL_NAME)
        journal.sink(A_RUN[0])
        await _reached(hold.reached)
        for event in A_RUN[1:]:
            journal.sink(event)
        hold.release()

    with _root(disk) as root:
        await _run(root, body)
    # The first line's write, the held batch, the batch of the rest, then
    # the close's sync and close.
    assert _calls_on_the_journal(disk) == [
        Step.WRITE,
        Step.WRITE,
        Step.WRITE,
        Step.SYNC,
        Step.CLOSE,
    ]
    assert _lines(memory) == [_line(event) for event in A_RUN]


# A writer that cannot keep up.


async def test_a_full_stream_fails_the_run_and_the_file_ends_before_it(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """A writer held while one event more than the stream holds arrives fails the run.

    The held batch is written, and then nothing more: no line of the events
    that waited, and none of the one that did not fit, or of any after it.
    """
    hold = Hold(timeout=WAIT)
    after: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, hold, match=JOURNAL_NAME)
        journal.sink(_opened())
        await _reached(hold.reached)
        for seq in range(1, QUEUE_EVENTS + 2):
            journal.sink(_attempt(seq))
        journal.sink(_closed(QUEUE_EVENTS + 2))
        hold.release()
        try:
            await _until_canceled(after)
        finally:
            journal.sink(_closed(QUEUE_EVENTS + 3))

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: {QUEUE_EVENTS} events waited to"
            " be written, as many as the journal holds, so the run stops rather than"
            " lose one",
        ),
    ):
        await _run(root, body)
    assert after == ["canceled"]
    assert _lines(memory) == [_line(_opened())]
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


async def test_a_short_stream_that_a_test_passes_fills_the_same_way(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """The bound is the caller's to pass, and the sink drops every event past it."""
    hold = Hold(timeout=WAIT)
    canceled: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, hold, match=JOURNAL_NAME)
        journal.sink(_opened())
        await _reached(hold.reached)
        for seq in range(1, 6):
            journal.sink(_attempt(seq))
        hold.release()
        await _until_canceled(canceled)

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: 2 events waited to be written,"
            " as many as the journal holds, so the run stops rather than lose one",
        ),
    ):
        await _run(root, body, bound=2)
    assert canceled == ["canceled"]
    assert _lines(memory) == [_line(_opened())]
    # The first line, the held batch, then the close's sync and close.
    assert _calls_on_the_journal(disk) == [
        Step.WRITE,
        Step.WRITE,
        Step.SYNC,
        Step.CLOSE,
    ]


async def test_a_stream_that_holds_its_events_fails_nothing(memory: MemoryDisk) -> None:
    """As many events as the stream holds, handed over at once, are all written."""
    events = [_opened(), *(_attempt(seq) for seq in range(1, 4))]

    async def body(journal: Journal) -> None:
        for event in events:
            journal.sink(event)

    with _root(memory) as root:
        await _run(root, body, bound=len(events))
    assert _lines(memory) == [_line(event) for event in events]


# One client.


async def test_a_second_client_s_opened_event_is_a_defect(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """The run fails, and the file holds nothing from the second client on."""
    written = threading.Event()
    canceled: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(written.set), match=JOURNAL_NAME, after=True)
        journal.sink(_opened())
        journal.sink(_attempt(1))
        await _reached(written)
        journal.sink(_opened())
        journal.sink(_attempt(1))
        await _until_canceled(canceled)

    with (
        _root(disk) as root,
        raises_exactly(
            InternalError,
            f"a second network client opened in the run's journal, {SUBJECT}, which"
            " serves one client",
        ),
    ):
        await _run(root, body)
    assert canceled == ["canceled"]
    assert _lines(memory) == [_line(_opened()), _line(_attempt(1))]
    assert _calls_on_the_journal(disk) == [
        Step.WRITE,
        Step.WRITE,
        Step.SYNC,
        Step.CLOSE,
    ]


async def test_one_client_may_record_every_kind_of_event_once_opened(
    memory: MemoryDisk,
) -> None:
    """Only a second `opened` event is a second client, whatever comes between."""

    async def body(journal: Journal) -> None:
        for event in A_RUN:
            journal.sink(event)
        await anyio.lowlevel.checkpoint()
        journal.sink(_attempt(6))

    with _root(memory) as root:
        await _run(root, body)
    assert _lines(memory) == [*(_line(event) for event in A_RUN), _line(_attempt(6))]


# A call on the file that fails.


@pytest.mark.parametrize(
    ("number", "error", "reason"),
    [
        (errno.ENOSPC, NoSpaceError, ": the disk has no room (ENOSPC)"),
        (errno.EDQUOT, NoSpaceError, ": the disk has no room (EDQUOT)"),
        (errno.EIO, IoFailedError, " (EIO)"),
    ],
)
async def test_a_write_that_fails_ends_the_run(
    disk: ScriptedDisk,
    memory: MemoryDisk,
    number: int,
    error: type[NoSpaceError | IoFailedError],
    reason: str,
) -> None:
    """The rest of the run is canceled, the sink never raises, and the file syncs."""
    after: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Fail(number), match=JOURNAL_NAME)
        journal.sink(_opened())
        try:
            await _until_canceled(after)
        finally:
            journal.sink(_closed(1))

    with (
        _root(disk) as root,
        raises_exactly(error, f"{SUBJECT} cannot be written{reason}"),
    ):
        await _run(root, body)
    assert after == ["canceled"]
    assert _lines(memory) == []
    assert _calls_on_the_journal(disk) == [
        Step.WRITE,
        Step.WRITE,
        Step.SYNC,
        Step.CLOSE,
    ]


class _DefectError(Exception):
    """An error that is not provsnap's, as a defect below the writer would raise."""


def _defect() -> NoReturn:
    raise _DefectError


async def test_a_defect_below_the_writer_fails_the_run(disk: ScriptedDisk) -> None:
    """The error is the group's, the file is still synced, and nothing leaks."""
    after: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(_defect), match=JOURNAL_NAME)
        journal.sink(_opened())
        try:
            await _until_canceled(after)
        finally:
            journal.sink(_closed(1))

    with (
        _root(disk) as root,
        raises_exactly(
            InternalError,
            "an exception that is not provsnap's: _DefectError, from the module"
            f" {__name__}",
        ),
    ):
        await _run(root, body)
    assert after == ["canceled"]
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


class _AbortError(BaseException):
    """What stops a task and is not an error, as an interrupt raised there would."""


def _abort() -> NoReturn:
    raise _AbortError


async def test_what_is_not_an_error_below_the_writer_skips_the_syncs(
    disk: ScriptedDisk,
) -> None:
    """It goes on at once with no sync, and the sink still never raises."""
    after: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(_abort), match=JOURNAL_NAME)
        journal.sink(_opened())
        try:
            await _until_canceled(after)
        finally:
            journal.sink(_closed(1))

    with (
        _root(disk) as root,
        raises_exactly(
            InternalError,
            "an exception that is not provsnap's: _AbortError, from the module"
            f" {__name__}",
        ),
    ):
        await _run(root, body)
    assert after == ["canceled"]
    assert Step.SYNC not in _calls_on_the_journal(disk)


async def test_after_a_failed_write_a_failed_sync_is_passed_over(
    disk: ScriptedDisk,
) -> None:
    """The run fails with the error of its write, and the file is still closed."""
    canceled: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Fail(errno.EIO), match=JOURNAL_NAME)
        disk.on(Step.SYNC, Fail(errno.ENOSPC), match=JOURNAL_NAME)
        journal.sink(_opened())
        await _until_canceled(canceled)

    with (
        _root(disk) as root,
        raises_exactly(IoFailedError, f"{SUBJECT} cannot be written (EIO)"),
    ):
        await _run(root, body)
    assert canceled == ["canceled"]
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


@pytest.mark.parametrize(
    ("number", "error", "reason"),
    [
        (errno.ENOSPC, NoSpaceError, ": the disk has no room (ENOSPC)"),
        (errno.EIO, IoFailedError, " (EIO)"),
    ],
)
async def test_a_sync_that_fails_fails_the_close(
    disk: ScriptedDisk,
    memory: MemoryDisk,
    number: int,
    error: type[NoSpaceError | IoFailedError],
    reason: str,
) -> None:
    """Every line is written, the file is still closed, and the run fails."""

    async def body(journal: Journal) -> None:
        disk.on(Step.SYNC, Fail(number), match=JOURNAL_NAME)
        for event in A_RUN:
            journal.sink(event)

    with (
        _root(disk) as root,
        raises_exactly(error, f"{SUBJECT} cannot be synced{reason}"),
    ):
        await _run(root, body)
    assert _lines(memory) == [_line(event) for event in A_RUN]


async def test_a_close_that_fails_fails_the_run(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """The file was synced first, so every line is there."""

    async def body(journal: Journal) -> None:
        disk.on(Step.CLOSE, Fail(errno.EIO), match=JOURNAL_NAME, after=True)
        for event in A_RUN:
            journal.sink(event)

    with (
        _root(disk) as root,
        raises_exactly(IoFailedError, f"{SUBJECT} cannot be closed (EIO)"),
    ):
        await _run(root, body)
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]
    assert _lines(memory) == [_line(event) for event in A_RUN]


# The journal's name.


def _inode(memory: MemoryDisk, path: PurePosixPath) -> tuple[int, int]:
    status = memory.lstat(STORE / path)
    assert status is not None
    return status.device, status.inode


def _syncs(disk: ScriptedDisk) -> list[tuple[int, int] | None]:
    return [call.file for call in disk.calls if call.step is Step.SYNC]


@pytest.mark.parametrize("made_runs", [True, False])
async def test_the_close_makes_the_journal_s_name_durable(
    disk: ScriptedDisk, memory: MemoryDisk, *, made_runs: bool
) -> None:
    """After the file, its directory, `runs/`, and the root when `runs/` is new.

    Each directory that this run made is synced in its parent, so the name
    of each survives as the file's bytes do.
    """
    if not made_runs:
        memory.make_tree(STORE / RUNS)

    async def body(journal: Journal) -> None:
        journal.sink(_opened())

    with _root(disk) as root:
        await _run(root, body)
    expected = [
        _inode(memory, JOURNAL),
        _inode(memory, JOURNAL.parent),
        _inode(memory, RUNS),
    ]
    if made_runs:
        expected.append(_inode(memory, ROOT))
    assert _syncs(disk) == expected


@pytest.mark.parametrize(
    ("number", "error", "reason"),
    [
        (errno.ENOSPC, NoSpaceError, ": the disk has no room (ENOSPC)"),
        (errno.EIO, IoFailedError, " (EIO)"),
    ],
)
async def test_a_directory_s_sync_that_fails_fails_the_close(
    disk: ScriptedDisk,
    number: int,
    error: type[NoSpaceError | IoFailedError],
    reason: str,
) -> None:
    """The file's own sync came first, and every descriptor is still closed."""

    async def body(journal: Journal) -> None:
        disk.on(Step.SYNC, Fail(number), match=RUN_ID)
        journal.sink(_opened())

    with (
        _root(disk) as root,
        raises_exactly(error, f"the store's runs/{RUN_ID} cannot be synced{reason}"),
    ):
        await _run(root, body)
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


async def test_a_directory_that_cannot_be_closed_fails_the_close(
    disk: ScriptedDisk,
) -> None:
    """Every sync was made, and the other descriptors are closed all the same."""

    async def body(journal: Journal) -> None:
        disk.on(Step.CLOSE, Fail(errno.EIO), match=RUN_ID, after=True)
        journal.sink(_opened())

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError, f"the store's runs/{RUN_ID} cannot be closed (EIO)"
        ),
    ):
        await _run(root, body)
    assert len(_syncs(disk)) == 4


# The close.


async def test_a_canceled_run_s_journal_ends_with_the_client_s_last_event(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """The writer is not canceled with the run, so the close writes what is left.

    The client records `closed` as its context exits, after the run was
    canceled, and the journal's close comes after it.
    """
    written = threading.Event()

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(written.set), match=JOURNAL_NAME, after=True)
        journal.sink(_opened())
        await _reached(written)
        journal.sink(_attempt(1))
        try:
            scope.cancel()
            await anyio.sleep_forever()
        finally:
            journal.sink(_closed(2))

    with _root(disk) as root, anyio.CancelScope() as scope:
        await _run(root, body)
    assert scope.cancelled_caught
    assert _lines(memory) == [_line(_opened()), _line(_attempt(1)), _line(_closed(2))]
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


async def test_a_run_that_fails_keeps_its_journal_whole(memory: MemoryDisk) -> None:
    """The run's own error is raised, and the journal still ends with `closed`."""

    async def body(journal: Journal) -> NoReturn:
        journal.sink(_opened())
        journal.sink(_attempt(1))
        journal.sink(_closed(2))
        msg = "the host failed"
        raise UpstreamError(msg)

    with _root(memory) as root, raises_exactly(UpstreamError, "the host failed"):
        await _run(root, body)
    assert _lines(memory) == [_line(_opened()), _line(_attempt(1)), _line(_closed(2))]


async def test_a_close_that_passes_its_bound_fails_the_run(
    disk: ScriptedDisk,
) -> None:
    """A writer still busy when the bound passes is canceled, and the run fails.

    The disk stalls the writer's last batch until the writer is canceled, so
    the run cannot end in any other way; the descriptor is closed all the
    same.
    """

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(_stall), match=JOURNAL_NAME)
        journal.sink(_opened())

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: the journal was not written out"
            " and closed within 0.05 s of the run's end",
        ),
    ):
        await _run(root, body, close_grace=0.05)
    assert Step.SYNC not in _calls_on_the_journal(disk)


async def test_the_bound_skips_the_directories_not_yet_synced(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """A directory's sync that stalls past the bound is the last call made."""

    async def body(journal: Journal) -> None:
        disk.on(Step.SYNC, Run(_stall), match=RUN_ID)
        journal.sink(_opened())

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: the journal was not written out"
            " and closed within 0.05 s of the run's end",
        ),
    ):
        await _run(root, body, close_grace=0.05)
    assert _syncs(disk) == [_inode(memory, JOURNAL), _inode(memory, JOURNAL.parent)]
    assert _calls_on_the_journal(disk)[-2:] == [Step.SYNC, Step.CLOSE]


async def test_the_bound_passes_over_the_lateness_of_a_failed_run(
    disk: ScriptedDisk, memory: MemoryDisk
) -> None:
    """A run that failed on its journal keeps its own error when the sync stalls."""
    hold = Hold(timeout=WAIT)
    canceled: list[str] = []

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, hold, match=JOURNAL_NAME)
        disk.on(Step.SYNC, Run(_stall), match=JOURNAL_NAME)
        journal.sink(_opened())
        await _reached(hold.reached)
        for seq in range(1, 4):
            journal.sink(_attempt(seq))
        hold.release()
        await _until_canceled(canceled)

    with (
        _root(disk) as root,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: 2 events waited to be written,"
            " as many as the journal holds, so the run stops rather than lose one",
        ),
    ):
        await _run(root, body, bound=2, close_grace=0.05)
    assert canceled == ["canceled"]
    assert _syncs(disk) == [_inode(memory, JOURNAL)]


async def test_a_canceled_run_s_close_is_bounded_too(disk: ScriptedDisk) -> None:
    """The close's own wait is shielded, so its bound holds as the run is canceled.

    Were the wait canceled with the run, nothing would cancel the stalled
    writer, and the close would wait for it with no bound.
    """

    async def body(journal: Journal) -> None:
        disk.on(Step.WRITE, Run(_stall), match=JOURNAL_NAME)
        journal.sink(_opened())
        scope.cancel()
        await anyio.sleep_forever()

    with (
        _root(disk) as root,
        anyio.CancelScope() as scope,
        raises_exactly(
            IoFailedError,
            f"{SUBJECT} cannot keep up with the run: the journal was not written out"
            " and closed within 0.05 s of the run's end",
        ),
    ):
        await _run(root, body, close_grace=0.05)


async def test_an_event_after_the_close_is_dropped(memory: MemoryDisk) -> None:
    """The sink still never raises, and the closed file is left as it was."""
    with _root(memory) as root:
        async with open_journal(
            root, clock=FakeClock(wall=WALL), source=_source()
        ) as journal:
            journal.sink(_opened())
            journal.sink(_closed(1))
        assert journal.sink(_attempt(2)) is None
    assert _lines(memory) == [_line(_opened()), _line(_closed(1))]


# A real client.


class _Both(ListSink):
    """A list sink that also hands each event to another sink."""

    def __init__(self, other: EventSink) -> None:
        super().__init__()
        self._other = other

    @override
    def __call__(self, event: NetEvent) -> None:
        super().__call__(event)
        self._other(event)


@pytest.mark.parametrize("way", ["normal", "cancel"])
async def test_the_file_equals_what_a_real_client_recorded(
    memory: MemoryDisk, way: str
) -> None:
    """Event for event, with `closed` last, whether the run ends or is canceled."""
    rig = Rig()
    scenario = Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (Reply(200),)),)
    )
    with _root(memory) as root:
        async with open_fake(
            scenario, policies=table(Spec(("main",))), clock=rig.clock
        ) as wire:

            async def work() -> None:
                with anyio.CancelScope() as scope:
                    async with open_journal(
                        root, clock=FakeClock(wall=WALL), source=_source()
                    ) as journal:
                        rig.sink = _Both(journal.sink)
                        async with rig.client(wire) as client:
                            await fetch(client, get(wire.url("main", "/x")))
                            if way == "cancel":
                                scope.cancel()
                                await anyio.lowlevel.checkpoint()

            await run_scenario(rig.clock, work)
    recorded = rig.sink.events
    assert [type(event) for event in recorded] == [
        OpenedEvent,
        AttemptEvent,
        ClosedEvent,
    ]
    assert _lines(memory) == [_line(event) for event in recorded]

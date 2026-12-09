# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Each run's journal: its run ID, its file, and the sink that feeds it.

ADR 0079 gives each run one journal, `runs/<run_id>/run.jsonl` below the
store's root, which a failed run keeps where it can be read, and which the
snapshot writer links from the snapshot of a successful run.

**The run.**
`open_journal` draws the run's ID from the time at which it starts and the
random source that its caller passes in (ADR 0078). It creates the run's
directory with the store's directory mode, and a run whose directory exists
draws again, up to `provsnap._store.layout.NAME_DRAWS` draws in all, past
which the source of random bits is broken and the store is unusable. In the
new directory it creates the journal exclusively, without following a link,
with mode 0600 in any store (ADR 0073).

**The lines.**
The first line names the journal's format version, the run ID, and
provsnap's version, as one JSON object of `JournalHeader`. Every later line
is one event of the network edge as `provsnap._net.events.EVENTS`
serializes it, in UTF-8 and ending in a newline, so the same adapter reads
each one back. The journal adds no line and no URL of its own: an event
holds a URL only in redacted form (ADR 0065), and so does the file.

**The sink.**
The sink of ADR 0066 is `Journal.sink`, which the code that composes a run
hands to its one network client. The client calls it on the event loop,
and it never waits and never raises: it puts each event on a memory stream
that holds at most `QUEUE_EVENTS` events (ADR 0009). When the stream is
full, the sink drops that event and every later one, and the writer fails
the run with `store.io_failed`, naming a journal that cannot keep up, so
that no line is lost without the run failing. A journal serves one client,
whose events alone carry one count of sequence numbers. So a second
`opened` event is a defect: the sink drops it and every later event, and
the writer fails the run with an `InternalError`. In both cases the writer
writes nothing more, not even the events that the stream still holds, so
that the run fails as soon as it can and the file holds no line from the
dropped event on.

**The writer.**
One task of the run drains the stream in batches, and writes each batch in
one short worker-thread call through the store's disk seam, with no sync
for a batch. A write that fails, and each problem that the sink found, stop
the writer at once: it cancels the rest of the run through the task group
of the journal's context, and raises its error once the journal has closed.
So the context raises the group of what failed, for the run's composer to
rank by ADR 0070. The writer runs shielded, so that a cancellation of the
run does not stop it before the run's last events are written.

**The close.**
The context's exit is the journal's close, on every way out of the run. The
run's network client is opened inside the context and closed before its
exit, so that the journal's last line is the client's `closed` event
whenever the client closed. The exit stops the sink, and the writer writes
every event that the stream holds, unless it stopped on an error. The
writer then syncs the file and makes its name durable, since a new file's
name may need a sync of its directory too, as ADR 0037 quotes from LWN. It
syncs `runs/<run_id>/`, which holds the file's name, and `runs/`, which
holds the run's new directory, and the store's root when this run created
`runs/`. Then it closes them. It does so on every way out, after an error
below it too, a defect's included, since a failed run's journal is what
explains it. After an error, a sync that fails is passed over, since the
run fails with the first error. Two ways out skip the syncs: the close's
bound passing, below, and what stops the writer without being an error,
such as an interrupt raised in its task, which goes on at once.

The exit waits for all of that in a shielded scope, bounded by the time that
a canceled run gives its connections to close, 5 seconds by default
(ADR 0064). A writer that is not done by then is canceled, after the call
that it is in, so the syncs that it has not begun are skipped, and its
descriptors are closed. Unless it had failed already, it then fails the run
with `store.io_failed`, since the file may miss events that the client
recorded, or may not be durable.

**What a failed run leaves.**
Nothing removes what a run leaves in `runs/`, since `gc` never removes a
journal (ADR 0080). Besides whole journals, a reader of `runs/` may find a
run's directory with no journal, when the journal could not be created. It
may find a journal whose first line is missing or cut short, when its write
failed, and one whose last line is cut short, when a write failed midway or
the process was killed. And it may find a journal with no `closed` line,
when the run failed on its journal, its close passed its bound, or the
process was killed.
"""

import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from pathlib import PurePosixPath
from typing import Annotated

import anyio
import anyio.to_thread
from pydantic import Field

import provsnap
from provsnap._core.errors import InternalError, StoreError
from provsnap._core.model import Model
from provsnap._net.events import (
    EVENTS,
    EventSink,
    LibraryVersion,
    NetEvent,
    OpenedEvent,
)
from provsnap._net.policy import POLICIES
from provsnap._ports import Clock
from provsnap._store.disk import (
    PRIVATE_FILE_MODE,
    OpenedDirectory,
    StoreRoot,
    describe,
)
from provsnap._store.errors import IoFailedError, StoreUnusableError
from provsnap._store.layout import (
    NAME_DRAWS,
    ROOT,
    RUN_ID_PATTERN,
    RUNS,
    RandomSource,
    journal_path,
    make_run_id,
    run_directory,
)

FORMAT_VERSION = 1
"""The version of the journal's format, which its first line names."""

QUEUE_EVENTS = 10_000
"""The most events that wait in a journal's stream for its writer (ADR 0079).

It is one of the store's numbers: a run whose writer falls this far behind
fails, rather than hold more of its events in memory or lose one."""

_CLOSE_GRACE = POLICIES.default.numbers.close_grace


class JournalHeader(Model):
    """The first line of a run's journal (ADR 0079).

    Attributes:
        format_version: The version of the journal's format, from 1.
        run_id: The ID of the run that wrote the journal.
        provsnap_version: The version of provsnap that wrote it.
    """

    format_version: Annotated[int, Field(ge=1)]
    run_id: Annotated[str, Field(pattern=f"^{RUN_ID_PATTERN}$")]
    provsnap_version: LibraryVersion


@dataclass(frozen=True, slots=True, kw_only=True)
class Journal:
    """A run's journal, open, as `open_journal` yields it.

    Attributes:
        run_id: The run's ID.
        path: The journal's path below the store's root,
            `runs/<run_id>/run.jsonl`, which the snapshot writer links once
            the journal is closed.
        sink: The sink of ADR 0066, for the run's one network client. It
            never waits and never raises; an event handed to it after the
            journal closed is dropped, since no file is open to hold it.
    """

    run_id: str
    path: PurePosixPath
    sink: EventSink


@asynccontextmanager
async def open_journal(
    root: StoreRoot,
    *,
    clock: Clock,
    source: RandomSource,
    bound: int = QUEUE_EVENTS,
    close_grace: float = _CLOSE_GRACE,
) -> AsyncGenerator[Journal]:
    """Open a new run's journal, and close it on every way out of the context.

    Open the run's network client inside the context, and close it before
    the context exits, so that its `closed` event is the journal's last
    line.

    Args:
        root: The store's root, open, which the caller keeps open until the
            context has exited.
        clock: The clock, whose wall-clock time is the run's start.
        source: The source of the run ID's random bits.
        bound: The most events that may wait for the writer, `QUEUE_EVENTS`
            unless a test passes a smaller one.
        close_grace: How long the close may wait for the writer, in seconds:
            the default policy's time for a canceled run to close its
            connections, unless a test passes another.

    Yields:
        The journal, whose first line is written.

    Raises:
        InternalError: If `bound` is not a whole number of one or more,
            `close_grace` is not a positive, finite number, or the clock or
            the source misbehaves.
        StoreUnusableError: If no run ID could be drawn, or the run's
            directory or its journal cannot be created.
        NoSpaceError: If the disk has no room for the first line.
        IoFailedError: If any other call fails as the journal opens.
        BaseExceptionGroup: Once the journal is open, the group that the
            context's task group raises: what the block raised, and the
            writer's error. The writer raises a `NoSpaceError` or an
            `IoFailedError` when a call on the file or on its directories
            fails, and an `IoFailedError` when the journal cannot keep up
            with the run or its close passes its bound. It raises an
            `InternalError` when a second network client opened.
    """
    if type(bound) is not int or bound < 1:
        msg = "a journal's stream holds one event or more"
        raise InternalError(msg)
    if not (
        type(close_grace) in {int, float}
        and math.isfinite(close_grace)
        and close_grace > 0
    ):
        msg = "close_grace must be a positive, finite number of seconds"
        raise InternalError(msg)
    held = _Held(root)
    try:
        opened = await _create(root, clock, source, held)
    except BaseException:
        await _release(held)
        raise
    writer = _Writer(root, held, opened, bound=bound, grace=close_grace)
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(partial(writer.run, group.cancel_scope))
            try:
                yield Journal(
                    run_id=opened.run_id, path=opened.path, sink=writer.accept
                )
            finally:
                await writer.close()
    finally:
        # Only a writer that never ran leaves a descriptor open here.
        await _release(held)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Opened:
    # A journal as its open leaves it: the descriptors of its file and of
    # the two directories whose syncs make its name durable.
    run_id: str
    path: PurePosixPath
    file: int
    offset: int
    run: int
    runs: int
    made_runs: bool


class _Held:
    # The descriptors that a journal holds from its open to its close. Each
    # is closed once, even when its close fails, since another thread may
    # already have its number again. Its methods run in worker threads, one
    # at a time.

    def __init__(self, root: StoreRoot) -> None:
        self._root = root
        self._open: list[tuple[int, PurePosixPath]] = []

    @property
    def empty(self) -> bool:
        return not self._open

    def hold(self, handle: int, path: PurePosixPath) -> None:
        self._open.append((handle, path))

    def close(self) -> None:
        # Closes the last held first, so the file before its directories,
        # and raises the first failure; `close_quietly` closes the rest.
        while self._open:
            handle, path = self._open.pop()
            self._root.close_handle(handle, path)

    def close_quietly(self) -> None:
        while self._open:
            handle, path = self._open.pop()
            with suppress(StoreError):
                self._root.close_handle(handle, path)


async def _release(held: _Held) -> None:
    # Closes what is still held, on a way out that failed already, so a
    # failure of a close is passed over.
    if held.empty:
        return
    with anyio.CancelScope(shield=True):
        await anyio.to_thread.run_sync(held.close_quietly)


async def _create(
    root: StoreRoot, clock: Clock, source: RandomSource, held: _Held
) -> _Opened:
    # Draws on the event loop, so that the draws from a shared source keep
    # their order, and makes the files in worker threads, each of which
    # holds what it opens before it returns.
    runs, made_runs = await anyio.to_thread.run_sync(partial(_open_runs, root, held))
    for _ in range(NAME_DRAWS):
        run_id = make_run_id(clock, source)
        header = JournalHeader(
            format_version=FORMAT_VERSION,
            run_id=run_id,
            provsnap_version=provsnap.__version__,
        )
        line = header.model_dump_json().encode() + b"\n"
        made = await anyio.to_thread.run_sync(partial(_make, root, run_id, line, held))
        if made is not None:
            run, file = made
            return _Opened(
                run_id=run_id,
                path=journal_path(run_id),
                file=file,
                offset=len(line),
                run=run,
                runs=runs,
                made_runs=made_runs,
            )
    msg = (
        f"no run ID can be drawn: each of the {NAME_DRAWS} IDs drawn names a"
        f" directory that exists in {describe(RUNS)}, as only a broken source of"
        " random bits would draw"
    )
    raise StoreUnusableError(msg)


def _walk(root: StoreRoot, path: PurePosixPath) -> OpenedDirectory:
    opened = root.directory(path, create=True)
    # A walk that creates never returns `None`; the check narrows the type.
    if opened is None:  # pragma: no cover
        msg = f"the walk to {describe(path)} neither found nor created it"
        raise InternalError(msg)
    return opened


def _open_runs(root: StoreRoot, held: _Held) -> tuple[int, bool]:
    # Opens `runs/`, creating it if it is missing, and says whether it did.
    opened = _walk(root, RUNS)
    held.hold(opened.handle, RUNS)
    return opened.handle, RUNS in opened.created


def _make(
    root: StoreRoot, run_id: str, line: bytes, held: _Held
) -> tuple[int, int] | None:
    # Creates the run's directory and its journal with the first line, and
    # returns their descriptors, or `None` when the directory exists.
    directory = run_directory(run_id)
    opened = _walk(root, directory)
    if directory not in opened.created:
        root.close_handle(opened.handle, directory)
        return None
    held.hold(opened.handle, directory)
    path = journal_path(run_id)
    handle = root.create_file(
        opened.handle, path, PRIVATE_FILE_MODE, remove_on_failure=True
    )
    if handle is None:
        msg = (
            f"{describe(path)} cannot be created (EEXIST), though its run's directory"
            " was just made"
        )
        raise StoreUnusableError(msg)
    held.hold(handle, path)
    root.write(handle, path, line, 0)
    return opened.handle, handle


class _Problem(Enum):
    # What the sink found, which the writer fails the run with.
    OVERFLOW = auto()
    SECOND_CLIENT = auto()


class _Writer:
    # The sink's state, and the one task that drains its stream into the
    # file. Every method runs on the event loop, and hands its calls on the
    # files to worker threads, one at a time.

    def __init__(
        self,
        root: StoreRoot,
        held: _Held,
        opened: _Opened,
        *,
        bound: int,
        grace: float,
    ) -> None:
        self._root = root
        self._held = held
        self._opened = opened
        self._path = opened.path
        self._offset = opened.offset
        self._bound = bound
        self._grace = grace
        self._send, self._receive = anyio.create_memory_object_stream[NetEvent](
            max_buffer_size=bound
        )
        self._accepting = True
        self._client = False
        self._problem: _Problem | None = None
        self._scope = anyio.CancelScope(shield=True)
        self._closing = anyio.Event()
        self._done = anyio.Event()

    def accept(self, event: NetEvent) -> None:
        # The sink, which never waits and never raises.
        if not self._accepting:
            return
        if isinstance(event, OpenedEvent):
            if self._client:
                self._stop(_Problem.SECOND_CLIENT)
                return
            self._client = True
        try:
            self._send.send_nowait(event)
        except anyio.WouldBlock:
            self._stop(_Problem.OVERFLOW)
        except anyio.BrokenResourceError:
            # The writer ended on what is not an error, such as an interrupt,
            # which ends the run already.
            self._accepting = False

    def _stop(self, problem: _Problem) -> None:
        # Closing the stream wakes a writer that waits for an event.
        self._problem = problem
        self._accepting = False
        self._send.close()

    async def run(self, run: anyio.CancelScope) -> None:
        # The writer's task. Its scope is shielded, so that only the close's
        # bound cancels it. An error, a defect's included, cancels the rest
        # of the run at once, through the scope of the context's task group.
        # The writer then waits for the close, syncs the files, closes them,
        # and raises it.
        failure: Exception | None = None
        try:
            with self._receive, self._scope:
                try:
                    await self._drain()
                except Exception as error:  # noqa: BLE001 - raised below, once the files are synced and closed
                    failure = error
                    self._accepting = False
                    run.cancel()
                    await self._closing.wait()
                await self._sync(failed=failure is not None)
                if failure is None:
                    await anyio.to_thread.run_sync(self._held.close)
        finally:
            await _release(self._held)
            self._done.set()
        if failure is not None:
            raise failure
        if self._scope.cancelled_caught:
            msg = (
                f"{describe(self._path)} cannot keep up with the run: the journal was"
                f" not written out and closed within {self._grace:g} s of the run's end"
            )
            raise IoFailedError(msg)

    async def close(self) -> None:
        # The journal's close: stops the sink, and waits a bounded time for
        # the writer, which drains what the stream holds, then syncs.
        self._accepting = False
        self._closing.set()
        self._send.close()
        with anyio.move_on_after(self._grace, shield=True):
            await self._done.wait()
        if not self._done.is_set():
            self._scope.cancel()

    async def _drain(self) -> None:
        while True:
            try:
                first = await self._receive.receive()
            except anyio.EndOfStream:
                break
            batch = (first, *self._waiting())
            self._check()
            self._offset += await anyio.to_thread.run_sync(
                partial(self._write, batch, self._offset)
            )
        self._check()

    def _waiting(self) -> list[NetEvent]:
        taken: list[NetEvent] = []
        while True:
            try:
                taken.append(self._receive.receive_nowait())
            except (anyio.WouldBlock, anyio.EndOfStream):
                return taken

    def _check(self) -> None:
        if self._problem is _Problem.OVERFLOW:
            msg = (
                f"{describe(self._path)} cannot keep up with the run: {self._bound}"
                " events waited to be written, as many as the journal holds, so the"
                " run stops rather than lose one"
            )
            raise IoFailedError(msg)
        if self._problem is _Problem.SECOND_CLIENT:
            msg = (
                "a second network client opened in the run's journal,"
                f" {describe(self._path)}, which serves one client"
            )
            raise InternalError(msg)

    def _write(self, events: tuple[NetEvent, ...], offset: int) -> int:
        data = b"".join(EVENTS.dump_json(event) + b"\n" for event in events)
        self._root.write(self._opened.file, self._path, data, offset)
        return len(data)

    async def _sync(self, *, failed: bool) -> None:
        # The file, then each directory that holds an entry this run made:
        # one call each, so that the close's bound cancels the writer
        # between them. After a failure, a failed sync ends the syncs quietly.
        opened = self._opened
        syncs = [
            (opened.file, self._path),
            (opened.run, run_directory(opened.run_id)),
            (opened.runs, RUNS),
        ]
        if opened.made_runs:
            syncs.append((self._root.handle, ROOT))
        for handle, path in syncs:
            try:
                await anyio.to_thread.run_sync(partial(self._root.sync, handle, path))
            except StoreError:
                if not failed:
                    raise
                return

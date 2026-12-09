# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the catalog's calls: busy databases, one call at a time, and cancellation.

A scripted connection, a subclass of `sqlite3.Connection` that the catalog is
given in place of the plain one, records each statement and can hold one,
rewrite one, or raise an error that SQLite could raise there. Waits run on
virtual time through the fake clock, so no verdict depends on wall time. The
two-process test opens one fresh catalog from two processes at once, on the
system's clock, and its verdict holds however the two interleave.
"""

import errno
import json
import os
import random
import sqlite3
import subprocess
import sys
import textwrap
import threading
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
)
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import override

import anyio
import pytest
from anyio import from_thread, to_thread
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from fakes.disk import Fail, Hold, ScriptedDisk, Step
from fault.server import environment_with_paths, installs_the_guard
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._ports import BlobRecord, ContentEncoding, PartialRow
from provsnap._store import catalog as catalog_module
from provsnap._store.catalog import (
    BUSY_BOUND,
    BUSY_RETRY,
    PROGRESS_STEPS,
    SCHEMA,
    CatalogSettings,
    SqliteCatalog,
)
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import (
    CatalogUnusableError,
    IoFailedError,
    NoSpaceError,
    StoreLockedError,
    StoreUnusableError,
)

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
D = "sha256:" + "d" * 64
BLOB = BlobRecord(raw_sha256=A, size=5, content_sha256=D)
CATALOG_FILE = "catalog.sqlite"
SEED = 2026
REPOSITORY = Path(__file__).resolve().parents[3]
WAL = b"\x02\x02"
SELECT_BLOB = "SELECT raw_sha256, size, content_sha256 FROM blobs"
CREATE_TABLE = "CREATE TABLE"
TABLES = 7
"""The tables of the schema of version 2, which one creation makes."""
TABLE_NAMES = [
    "blobs",
    "encodings",
    "partials",
    "record_sets",
    "revalidations",
    "snapshot_record_sets",
    "snapshots",
]
"""Their names, sorted."""
WAIT = 60.0
"""The longest a test waits for a thread to reach a point, which only a
failing test reaches."""


def sqlite_error(
    kind: type[sqlite3.Error], code: int | None, name: str | None
) -> sqlite3.Error:
    """Make an error as SQLite raises it, with its result code and name.

    Args:
        kind: The class.
        code: The extended result code, or `None` for none.
        name: The code's name, or `None` for none.

    Returns:
        The error.
    """
    error = kind("an error that the test raised")
    if code is not None:
        error.sqlite_errorcode = code
    if name is not None:
        error.sqlite_errorname = name
    return error


def busy_recovery() -> sqlite3.Error:
    """Make the busy error that a process meets while another recovers the WAL.

    Returns:
        The error, `SQLITE_BUSY_RECOVERY`, whose primary code is `SQLITE_BUSY`.
    """
    return sqlite_error(
        sqlite3.OperationalError, sqlite3.SQLITE_BUSY_RECOVERY, "SQLITE_BUSY_RECOVERY"
    )


@dataclass
class _Rule:
    prefix: str
    nth: int | None  # `None` acts at every matching statement
    action: "Callable[[], str | None]"
    seen: int = 0


@dataclass
class Script:
    """What scripted connections do at their statements, and what they saw.

    Attributes:
        statements: Each statement begun, in order.
        busy: Set once a statement met a busy database.
        connections: Each connection made, in order.
        active: How many statements run now.
        most_active: The most statements that ever ran at once.
        polls: How many times a gated progress handler was called.
    """

    statements: list[str] = field(default_factory=list)
    busy: threading.Event = field(default_factory=threading.Event)
    connections: list[sqlite3.Connection] = field(default_factory=list)
    active: int = 0
    most_active: int = 0
    polls: int = 0
    _rules: list[_Rule] = field(default_factory=list)
    _guard: threading.Lock = field(default_factory=threading.Lock)
    _gate: threading.Semaphore | None = None
    _polled: threading.Event = field(default_factory=threading.Event)

    def raising(
        self, prefix: str, make: Callable[[], sqlite3.Error], *, nth: int = 1
    ) -> None:
        """Raise an error in place of the `nth` statement that starts with `prefix`.

        Args:
            prefix: How the statement starts.
            make: What makes the error.
            nth: Which of the matching statements, from 1.
        """

        def act() -> str | None:
            raise make()

        self._rules.append(_Rule(prefix, nth, act))

    def holding(self, prefix: str, hold: Hold, *, nth: int = 1) -> None:
        """Hold the `nth` statement that starts with `prefix` until it is released.

        Args:
            prefix: How the statement starts.
            hold: The hold.
            nth: Which of the matching statements, from 1.
        """

        def act() -> str | None:
            hold.wait()
            return None

        self._rules.append(_Rule(prefix, nth, act))

    def rewriting(self, prefix: str, texts: list[str]) -> None:
        """Run, for each statement that starts with `prefix`, the next text in turn.

        Args:
            prefix: How the statement starts.
            texts: The statements to run in its place, in turn, from the first
                matching statement on, around again at the end.
        """
        turns: list[int] = []

        def act() -> str | None:
            turns.append(1)
            return texts[(len(turns) - 1) % len(texts)]

        self._rules.append(_Rule(prefix, None, act))

    def gate(self) -> None:
        """Hold each later poll of the progress handler until a step lets it go."""
        self._gate = threading.Semaphore(0)

    def gate_off(self) -> None:
        """Let every later poll of the progress handler go on at once."""
        self._gate = None

    def step(self) -> None:
        """Let one held poll go on."""
        assert self._gate is not None
        self._polled.clear()
        self._gate.release()

    def wait_for_poll(self) -> None:
        """Wait until a poll is held, or until `poll_reached` is called."""
        assert self._polled.wait(WAIT)

    def poll_reached(self) -> None:
        """Wake a test that waits for a poll, as when the statement ended."""
        self._polled.set()

    def factory(self) -> type[sqlite3.Connection]:
        """Make a connection class that follows this script.

        Returns:
            The class.
        """
        script = self

        class Scripted(sqlite3.Connection):
            @override
            def set_progress_handler(
                self, progress_handler: Callable[[], int | None] | None, n: int
            ) -> None:
                script.connections.append(self)
                super().set_progress_handler(script.gated(progress_handler), n)

            @override
            def execute(self, sql: str, parameters: object = (), /) -> sqlite3.Cursor:
                text = script.begin(sql)
                try:
                    return super().execute(text, untyped(parameters))
                except sqlite3.Error as error:
                    if (
                        getattr(error, "sqlite_errorcode", 0) & 0xFF
                        == sqlite3.SQLITE_BUSY
                    ):
                        script.busy.set()
                    raise
                finally:
                    script.end()

        return Scripted

    def begin(self, sql: str) -> str:
        """Record a statement as it begins, and act on it.

        Args:
            sql: The statement.

        Returns:
            The statement to run in its place.
        """
        actions: list[Callable[[], str | None]] = []
        with self._guard:
            self.statements.append(sql)
            self.active += 1
            self.most_active = max(self.most_active, self.active)
            for rule in self._rules:
                if sql.startswith(rule.prefix):
                    rule.seen += 1
                    if rule.nth is None or rule.seen == rule.nth:
                        actions.append(rule.action)
        text = sql
        try:
            for action in actions:
                text = action() or text
        except BaseException:
            self.end()
            raise
        return text

    def end(self) -> None:
        """Record that a statement ended."""
        with self._guard:
            self.active -= 1

    def gated(
        self, handler: Callable[[], int | None] | None
    ) -> Callable[[], int | None] | None:
        """Wrap a progress handler so that a gate can hold its polls.

        Args:
            handler: The catalog's handler.

        Returns:
            The wrapped handler.
        """
        if handler is None:
            return None

        def poll() -> int | None:
            gate = self._gate
            if gate is not None:
                self.polls += 1
                self._polled.set()
                if not gate.acquire(timeout=WAIT):
                    return 1
            return handler()

        return poll


@contextmanager
def store(
    tmp_path: Path, disk: Disk | None = None
) -> Generator[tuple[StoreRoot, Path]]:
    """Open a private store in a fresh directory, and close its root afterward.

    Args:
        tmp_path: The test's temporary directory.
        disk: The disk, or `None` for the system's.

    Yields:
        The open root and its location.
    """
    location = tmp_path / "store"
    root = StoreRoot.open(disk or SystemDisk(), location, Access(user=os.geteuid()))
    try:
        yield root, location
    finally:
        root.close()


@asynccontextmanager
async def opened(
    tmp_path: Path,
    clock: FakeClock,
    script: Script | None = None,
    *,
    progress_steps: int = PROGRESS_STEPS,
) -> AsyncGenerator[tuple[SqliteCatalog, Path]]:
    """Open a catalog in a fresh store, and close both afterward.

    Args:
        tmp_path: The test's temporary directory.
        clock: The clock.
        script: The script of its connection, or `None` for a plain one.
        progress_steps: The steps between two polls of the progress handler.

    Yields:
        The catalog and its file.
    """
    settings = CatalogSettings(
        factory=script.factory() if script else sqlite3.Connection,
        progress_steps=progress_steps,
    )
    with store(tmp_path) as (root, location):
        catalog = await SqliteCatalog.open(
            root, location, clock=clock, settings=settings
        )
        async with catalog:
            yield catalog, location / CATALOG_FILE


def writer(path: Path) -> closing[sqlite3.Connection]:
    """Open a second connection to a catalog, as another process would.

    Args:
        path: The catalog's file.

    Returns:
        A context that holds the connection and closes it.
    """
    return closing(sqlite3.connect(path, autocommit=True, timeout=0))


def as_participant(
    clock: FakeClock, work: Callable[[], Awaitable[object]]
) -> Callable[[], Coroutine[object, object, None]]:
    """Run work as a participant of the fake clock.

    Args:
        clock: The clock.
        work: The work.

    Returns:
        A function that runs it as a participant.
    """

    async def run() -> None:
        async with clock.participant():
            await work()

    return run


async def wait_in_thread(event: threading.Event) -> None:
    """Wait for a thread's event without blocking the event loop.

    Args:
        event: The event.
    """
    assert await to_thread.run_sync(lambda: event.wait(WAIT))


# A busy database: waited for through the clock, then `store.locked`.


@pytest.mark.anyio
async def test_a_second_writer_waits_for_the_first_and_then_succeeds(
    tmp_path: Path,
) -> None:
    """A write that meets a busy catalog runs again once the first writer commits."""
    clock = FakeClock()
    done: list[float] = []
    async with opened(tmp_path, clock) as (catalog, path):
        with writer(path) as first:
            first.execute("BEGIN IMMEDIATE")

            async def commit_later() -> None:
                await clock.wait_until(1.0)
                first.execute("COMMIT")

            async def write() -> None:
                await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
                done.append(clock.monotonic())

            await clock.run_participants(commit_later, write)
        assert await catalog.blob(A) == BLOB
    (finished,) = done
    assert 1.0 <= finished < 1.0 + BUSY_RETRY + 1e-9


@pytest.mark.anyio
async def test_a_catalog_busy_past_its_bound_is_locked(tmp_path: Path) -> None:
    """A write that meets a busy catalog for 60 seconds fails with `store.locked`."""
    clock = FakeClock()
    ended: list[float] = []
    async with opened(tmp_path, clock) as (catalog, path):
        with writer(path) as first:
            first.execute("BEGIN IMMEDIATE")

            async def write() -> None:
                with raises_exactly(
                    StoreLockedError,
                    "the store's catalog.sqlite stayed busy for 60 seconds, held by"
                    " another connection",
                ):
                    await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
                ended.append(clock.monotonic())

            await clock.run_participants(write)
            first.execute("ROLLBACK")
        assert await catalog.blob(A) is None
    (end,) = ended
    assert BUSY_BOUND <= end < BUSY_BOUND + BUSY_RETRY


@pytest.mark.anyio
async def test_a_busy_recovery_at_the_open_is_retried(tmp_path: Path) -> None:
    """`SQLITE_BUSY_RECOVERY` is busy by its primary code, so the open waits for it."""
    clock = FakeClock()
    script = Script()
    script.raising("PRAGMA quick_check", busy_recovery)
    opened_at: list[float] = []

    async def open_it() -> None:
        async with opened(tmp_path, clock, script) as (catalog, _):
            opened_at.append(clock.monotonic())
            assert await catalog.blob(A) is None

    await clock.run_participants(open_it)
    assert opened_at == [BUSY_RETRY]
    assert script.statements.count("PRAGMA quick_check") == 2


@pytest.mark.anyio
async def test_a_busy_recovery_at_a_write_is_retried(tmp_path: Path) -> None:
    """A write whose `BEGIN IMMEDIATE` meets `SQLITE_BUSY_RECOVERY` runs again."""
    clock = FakeClock()
    script = Script()
    written: list[float] = []

    async def write() -> None:
        async with opened(tmp_path, clock, script) as (catalog, _):
            script.raising("BEGIN IMMEDIATE", busy_recovery)
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
            written.append(clock.monotonic())
            assert await catalog.blob(A) == BLOB

    await clock.run_participants(write)
    assert written == [BUSY_RETRY]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "name"),
    [
        (sqlite3.SQLITE_LOCKED, "SQLITE_LOCKED"),
        (sqlite3.SQLITE_IOERR_READ, "SQLITE_IOERR_READ"),
    ],
)
async def test_an_error_of_another_primary_code_is_not_retried(
    tmp_path: Path, code: int, name: str
) -> None:
    """An error that is not busy by its primary code fails at once."""
    clock = FakeClock()
    script = Script()
    async with opened(tmp_path, clock, script) as (catalog, _):
        script.raising(
            "BEGIN IMMEDIATE",
            lambda: sqlite_error(sqlite3.OperationalError, code, name),
        )
        with raises_exactly(
            IoFailedError, f"the store's catalog.sqlite cannot be used ({name})"
        ):
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
        assert clock.monotonic() == 0.0
        assert await catalog.blob(A) is None


# The open race: two openers of one fresh catalog.


@pytest.mark.anyio
async def test_two_connections_open_a_fresh_catalog_at_once(tmp_path: Path) -> None:
    """One creates the schema while the other, held busy, waits through the clock.

    Both open, the schema is created once, and the catalog runs in WAL mode.
    Meanwhile, another process cannot write: the second open in this process
    leaves the first connection's locks in place, so no write is lost.
    """
    clock = FakeClock()
    first, second = Script(), Script()
    hold = Hold(timeout=WAIT)
    first.holding("PRAGMA user_version = 2", hold)
    catalogs: list[SqliteCatalog] = []
    with store(tmp_path) as (root, location):

        async def open_with(script: Script) -> None:
            settings = CatalogSettings(factory=script.factory())
            catalogs.append(
                await SqliteCatalog.open(root, location, clock=clock, settings=settings)
            )

        async with anyio.create_task_group() as group:
            # A failed check lets the held statement go, so the test ends.
            try:
                group.start_soon(as_participant(clock, partial(open_with, first)))
                await wait_in_thread(hold.reached)
                group.start_soon(as_participant(clock, partial(open_with, second)))
                await wait_in_thread(second.busy)
                await anyio.wait_all_tasks_blocked()
                assert clock.waiting == 1
                path = location / CATALOG_FILE
                outcome = await to_thread.run_sync(partial(write_elsewhere, path))
                assert outcome == "SQLITE_BUSY"
            finally:
                hold.release()
        for catalog in catalogs:
            assert await catalog.blob(A) is None
            await catalog.close()
        with writer(location / CATALOG_FILE) as check:
            assert check.execute("PRAGMA quick_check").fetchall() == [("ok",)]
            names = check.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        assert sorted(name for (name,) in names) == TABLE_NAMES
        creations = [
            statement
            for statement in first.statements + second.statements
            if statement.startswith(CREATE_TABLE)
        ]
        assert len(creations) == TABLES
        assert (location / CATALOG_FILE).read_bytes()[18:20] == WAL
    assert clock.monotonic() == BUSY_RETRY


@pytest.mark.anyio
async def test_a_creation_whose_commit_meets_a_busy_database_rolls_back_whole(
    tmp_path: Path,
) -> None:
    """A busy `COMMIT` rolls back in its own call, and the creation runs again.

    In the rollback-journal mode of a new file, another connection's read
    keeps the creation's `COMMIT` from taking the file; the call rolls back,
    leaves no table and no open transaction, and the whole creation succeeds
    once the read ends.
    """
    clock = FakeClock()
    script = Script()
    gate = anyio.Event()
    catalogs: list[SqliteCatalog] = []
    with store(tmp_path) as (root, location):
        path = location / CATALOG_FILE
        path.write_bytes(b"")
        path.chmod(0o600)
        with writer(path) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_master").fetchone()

            async def open_it() -> None:
                settings = CatalogSettings(factory=script.factory())
                catalogs.append(
                    await SqliteCatalog.open(
                        root, location, clock=clock, settings=settings
                    )
                )

            async with anyio.create_task_group() as group:
                group.start_soon(as_participant(clock, gate.wait))
                await anyio.wait_all_tasks_blocked()
                group.start_soon(as_participant(clock, open_it))
                await wait_in_thread(script.busy)
                await anyio.wait_all_tasks_blocked()
                (connection,) = script.connections
                assert not connection.in_transaction
                assert script.statements[-2:] == ["COMMIT", "ROLLBACK"]
                reader.execute("COMMIT")
                assert reader.execute(
                    "SELECT count(*) FROM sqlite_master"
                ).fetchone() == (0,)
                gate.set()
        (catalog,) = catalogs
        async with catalog:
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
            assert await catalog.blob(A) == BLOB
        assert path.read_bytes()[18:20] == WAL
    creations = [
        statement
        for statement in script.statements
        if statement.startswith(CREATE_TABLE)
    ]
    assert len(creations) == 2 * TABLES


def _environment() -> dict[str, str]:
    # This process's environment, with the tests and the package first on
    # the path.
    return environment_with_paths(REPOSITORY / "tests", REPOSITORY / "src")


def _open_in_a_child(location: Path) -> subprocess.Popen[str]:
    code = textwrap.dedent(
        """
        import json
        import os
        import sqlite3
        import sys
        from pathlib import Path

        import anyio

        from provsnap._clock import SystemClock
        from provsnap._store.catalog import CatalogSettings, SqliteCatalog
        from provsnap._store.disk import Access, StoreRoot, SystemDisk

        # A creation counts once its last statement succeeds: one that met
        # the other process's read rolls back, and is tried again.
        made = []
        begun = []


        class Counting(sqlite3.Connection):
            def execute(self, sql, parameters=(), /):
                cursor = super().execute(sql, parameters)
                if sql.startswith("CREATE TABLE"):
                    begun.append(sql)
                elif sql == "COMMIT" and begun:
                    made.append(len(begun))
                    begun.clear()
                elif sql == "ROLLBACK":
                    begun.clear()
                return cursor


        async def main(location):
            root = StoreRoot.open(SystemDisk(), location, Access(user=os.geteuid()))
            try:
                settings = CatalogSettings(factory=Counting)
                catalog = await SqliteCatalog.open(
                    root, location, clock=SystemClock(), settings=settings
                )
                await catalog.close()
            finally:
                root.close()


        location = Path(sys.argv[1])
        sys.stdin.readline()
        anyio.run(lambda: main(location))
        print(json.dumps({"creations": made}))
        """
    )
    return subprocess.Popen(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-c", code, str(location)],
        env=_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_a_child_that_opens_the_catalog_keeps_the_network_guard() -> None:
    """A child that opens the catalog keeps the session's path, with the guard."""
    assert installs_the_guard(_environment())


@pytest.mark.parametrize("attempt", range(8))
def test_two_processes_open_one_fresh_catalog_at_once(
    tmp_path: Path, attempt: int
) -> None:
    """Both processes open, one creation of the schema lasts, and WAL mode is on."""
    location = tmp_path / f"store-{attempt}"
    location.mkdir(mode=0o700)
    location.chmod(0o700)
    children = [_open_in_a_child(location) for _ in range(2)]
    outputs: list[str] = []
    try:
        for child in children:
            assert child.stdin is not None
            child.stdin.write("go\n")
            child.stdin.flush()
        for child in children:
            out, err = child.communicate(timeout=120)
            assert child.returncode == 0, err
            outputs.append(out)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=60)
    made = [json.loads(out)["creations"] for out in outputs]
    assert sorted(made) == [[], [TABLES]]
    path = location / CATALOG_FILE
    assert path.read_bytes()[18:20] == WAL
    with writer(path) as check:
        assert check.execute("PRAGMA user_version").fetchone() == (2,)
        names = check.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    assert sorted(name for (name,) in names) == TABLE_NAMES


# One checked descriptor per catalog file in the process.


def _in_another_process(code: str, path: Path) -> str:
    # Run fixed code in a child process, given the catalog's path, and
    # return what it printed.
    child = subprocess.run(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-I", "-c", textwrap.dedent(code), str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    return child.stdout.strip()


def write_elsewhere(path: Path) -> str:
    """Try to write a catalog from another process, at once.

    Args:
        path: The catalog's file.

    Returns:
        `written`, or the name of the error that refused the write.
    """
    return _in_another_process(
        """
        import sqlite3
        import sys

        connection = sqlite3.connect(sys.argv[1], autocommit=True, timeout=0)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE intruder (x)")
            connection.execute("END")
            print("written")
        except sqlite3.Error as error:
            print(error.sqlite_errorname)
        connection.close()
        """,
        path,
    )


def lock_shared_range(path: Path) -> str:
    """Try, from another process, to take the bytes that SQLite's readers lock.

    SQLite's readers hold a shared POSIX lock on 510 bytes from offset
    1,073,741,826 of the database file; an exclusive lock there is refused
    while any reader holds it.

    Args:
        path: The catalog's file.

    Returns:
        `refused` or `granted`.
    """
    return _in_another_process(
        """
        import fcntl
        import os
        import sys

        handle = os.open(sys.argv[1], os.O_RDWR)
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 1073741826, 0)
        except OSError:
            print("refused")
        else:
            print("granted")
        os.close(handle)
        """,
        path,
    )


def checked_calls(disk: ScriptedDisk, step: Step) -> int:
    """Count the calls of one step on the catalog's file.

    Args:
        disk: The recording disk.
        step: The call.

    Returns:
        How many such calls reached `catalog.sqlite`.
    """
    return sum(call.step is step and call.name == CATALOG_FILE for call in disk.calls)


@pytest.mark.anyio
async def test_a_second_open_in_the_process_uses_the_descriptor_that_the_first_kept(
    tmp_path: Path,
) -> None:
    """One checked descriptor per file, closed when the last catalog closes."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk) as (root, location):
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        assert checked_calls(disk, Step.OPEN_FILE) == 1
        closed = checked_calls(disk, Step.CLOSE)
        second = await SqliteCatalog.open(root, location, clock=FakeClock())
        assert checked_calls(disk, Step.OPEN_FILE) == 1
        await first.close()
        assert checked_calls(disk, Step.CLOSE) == closed
        assert await second.blob(A) is None
        await second.close()
        assert checked_calls(disk, Step.CLOSE) == closed + 1
        third = await SqliteCatalog.open(root, location, clock=FakeClock())
        assert checked_calls(disk, Step.OPEN_FILE) == 2
        await third.close()
        assert checked_calls(disk, Step.CLOSE) == closed + 2


@pytest.mark.anyio
async def test_a_second_open_keeps_the_first_connections_locks(tmp_path: Path) -> None:
    """Another process cannot take the lock that a reader of this one holds.

    Closing any descriptor of a file drops every POSIX lock that the process
    holds on it, so a second open that closed its own would let another
    process take the first connection's lock, and write at the same time.
    """
    with store(tmp_path) as (root, location):
        path = location / CATALOG_FILE
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        try:
            await first.add_blob(BLOB, ContentEncoding.IDENTITY)
            assert await first.blob(A) == BLOB
            locked = await to_thread.run_sync(partial(lock_shared_range, path))
            assert locked == "refused"
            second = await SqliteCatalog.open(root, location, clock=FakeClock())
            locked = await to_thread.run_sync(partial(lock_shared_range, path))
            assert locked == "refused"
            await second.close()
            locked = await to_thread.run_sync(partial(lock_shared_range, path))
            assert locked == "refused"
            assert await first.blob(A) == BLOB
        finally:
            await first.close()


@pytest.mark.anyio
async def test_a_refused_open_closes_the_descriptor_it_kept(tmp_path: Path) -> None:
    """A catalog that an open refuses leaves no descriptor kept for it."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk) as (root, location):
        settings = CatalogSettings(history=(("CREATE TABLE other (x)",),))
        first = CatalogSettings(history=(SCHEMA,))
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock(), settings=first
        ):
            pass
        opened = checked_calls(disk, Step.OPEN_FILE)
        closed = checked_calls(disk, Step.CLOSE)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's (1)",
        ):
            await SqliteCatalog.open(
                root, location, clock=FakeClock(), settings=settings
            )
        assert checked_calls(disk, Step.OPEN_FILE) == opened + 1
        assert checked_calls(disk, Step.CLOSE) == closed + 1


@pytest.mark.anyio
async def test_a_second_open_checks_the_file_through_the_kept_descriptor(
    tmp_path: Path,
) -> None:
    """A second open refuses a file that fails its check, and keeps the first's."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk) as (root, location):
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        closed = checked_calls(disk, Step.CLOSE)
        (location / CATALOG_FILE).chmod(0o620)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite can be written by users other than its"
            " owner, and the store is not declared shared: its mode is 0620",
        ):
            await SqliteCatalog.open(root, location, clock=FakeClock())
        assert checked_calls(disk, Step.OPEN_FILE) == 1
        assert checked_calls(disk, Step.CLOSE) == closed
        await first.add_blob(BLOB, ContentEncoding.IDENTITY)
        await first.close()
        assert checked_calls(disk, Step.CLOSE) == closed + 1


@pytest.mark.anyio
async def test_a_descriptor_opened_in_a_race_is_kept_with_the_first(
    tmp_path: Path,
) -> None:
    """A second open that missed the kept descriptor hands its own over.

    The second open's look at the name finds nothing, as when the file is
    replaced and put back meanwhile. So it opens a descriptor of its own of
    a file that the process has open as a catalog, and both are closed only
    when the last catalog of the file closes.
    """
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk) as (root, location):
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        closed = checked_calls(disk, Step.CLOSE)
        disk.on(Step.STATUS_AT, Fail(errno.ENOENT), match=CATALOG_FILE)
        second = await SqliteCatalog.open(root, location, clock=FakeClock())
        assert checked_calls(disk, Step.OPEN_FILE) == 2
        await first.close()
        assert checked_calls(disk, Step.CLOSE) == closed
        await second.close()
        assert checked_calls(disk, Step.CLOSE) == closed + 2


@pytest.mark.anyio
async def test_the_last_close_reports_a_kept_descriptor_it_could_not_close(
    tmp_path: Path,
) -> None:
    """Every kept descriptor is closed, and the first failure is reported."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk) as (root, location):
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        disk.on(Step.STATUS_AT, Fail(errno.ENOENT), match=CATALOG_FILE)
        second = await SqliteCatalog.open(root, location, clock=FakeClock())
        await first.close()
        closed = checked_calls(disk, Step.CLOSE)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=CATALOG_FILE, after=True)
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be closed (EIO)"
        ):
            await second.close()
        assert checked_calls(disk, Step.CLOSE) == closed + 2


@pytest.mark.anyio
async def test_a_last_close_holds_the_registry_until_its_descriptors_are_closed(
    tmp_path: Path,
) -> None:
    """An open of the file waits for a pending close of its kept descriptor.

    The last catalog of a file closes the descriptor kept for it, and the
    close is held there, as when its thread loses the processor. Meanwhile,
    the registry stays locked, so a new open of the file cannot connect and
    take SQLite's lock only to lose it to the late close. Once both have
    run, another process is still refused the lock that the new reader
    holds.
    """
    disk = ScriptedDisk(SystemDisk())
    hold = Hold(timeout=WAIT)
    guard = catalog_module._CHECKED._guard  # noqa: SLF001 - the registry's lock is the control under test
    with store(tmp_path, disk) as (root, location):
        path = location / CATALOG_FILE
        first = await SqliteCatalog.open(root, location, clock=FakeClock())
        await first.add_blob(BLOB, ContentEncoding.IDENTITY)
        disk.on(Step.CLOSE, hold, match=CATALOG_FILE)
        opened: list[SqliteCatalog] = []

        async def open_second() -> None:
            opened.append(await SqliteCatalog.open(root, location, clock=FakeClock()))

        async with anyio.create_task_group() as group:
            # A failed check lets the held close go, so the test ends.
            try:
                group.start_soon(first.close)
                await wait_in_thread(hold.reached)
                taken = guard.acquire(blocking=False)
                if taken:
                    guard.release()
                assert not taken
                group.start_soon(open_second)
            finally:
                hold.release()
        (second,) = opened
        try:
            assert await second.blob(A) == BLOB
            locked = await to_thread.run_sync(partial(lock_shared_range, path))
            assert locked == "refused"
        finally:
            await second.close()


# Closing, bounded as a cleanup.


@pytest.mark.anyio
async def test_a_close_waits_its_grace_and_no_longer_for_a_call_in_progress(
    tmp_path: Path,
) -> None:
    """A close that a call keeps from the connection gives up after its grace.

    The call is held until the close has given up, so the verdict depends
    on no duration; the catalog stays open, and a later close closes it.
    """
    script = Script()
    hold = Hold(timeout=WAIT)
    with store(tmp_path) as (root, location):
        settings = CatalogSettings(factory=script.factory(), close_grace=0.05)
        catalog = await SqliteCatalog.open(
            root, location, clock=FakeClock(), settings=settings
        )
        script.holding(SELECT_BLOB, hold)
        async with anyio.create_task_group() as group:
            # A failed check lets the held statement go, so the test ends.
            try:
                group.start_soon(lambda: catalog.blob(A))
                await wait_in_thread(hold.reached)
                with raises_exactly(
                    StoreLockedError,
                    "the store's catalog.sqlite could not be closed: a call still"
                    " held its connection after 0.05 seconds",
                ):
                    await catalog.close()
            finally:
                hold.release()
        assert await catalog.blob(A) is None
        await catalog.close()
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.blob(A)


@pytest.mark.anyio
async def test_a_discard_waits_its_grace_and_no_longer_for_a_call_in_progress(
    tmp_path: Path,
) -> None:
    """A rebuild's new catalog that a call keeps is left in place, then removed."""
    script = Script()
    hold = Hold(timeout=WAIT)
    with store(tmp_path) as (root, location):
        settings = CatalogSettings(factory=script.factory(), close_grace=0.05)
        catalog = await SqliteCatalog.build(
            root,
            location,
            clock=FakeClock(),
            source=random.Random(SEED),  # noqa: S311 - a seeded source, for names the test can foresee
            settings=settings,
        )
        script.holding(SELECT_BLOB, hold)
        async with anyio.create_task_group() as group:
            # A failed check lets the held statement go, so the test ends.
            try:
                group.start_soon(lambda: catalog.blob(A))
                await wait_in_thread(hold.reached)
                with raises_exactly(
                    StoreLockedError,
                    f"the store's {catalog.path} could not be closed: a call still"
                    " held its connection after 0.05 seconds",
                ):
                    await catalog.discard()
            finally:
                hold.release()
        assert (location / catalog.path).exists()
        await catalog.discard()
        assert not (location / catalog.path).exists()


# One call at a time.


@pytest.mark.anyio
async def test_calls_run_one_at_a_time_behind_the_catalogs_limiter(
    tmp_path: Path,
) -> None:
    """A second call waits for the catalog's limiter while the first runs.

    The first call is held inside its statement. The second, started then,
    waits for the catalog's own limiter of one, so it takes no token of the
    worker threads' default limiter, and its statement starts only once the
    first has ended.
    """
    clock = FakeClock()
    script = Script()
    hold = Hold(timeout=WAIT)
    async with opened(tmp_path, clock, script) as (catalog, _):
        await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
        script.holding(SELECT_BLOB, hold)
        default = to_thread.current_default_thread_limiter()
        before = len(script.statements)
        async with anyio.create_task_group() as group:
            # A failed check lets the held statement go, so the test ends.
            try:
                group.start_soon(lambda: catalog.blob(A))
                await wait_in_thread(hold.reached)
                group.start_soon(lambda: catalog.blob(B))
                group.start_soon(lambda: catalog.encodings(A))
                await anyio.wait_all_tasks_blocked()
                assert default.statistics().borrowed_tokens == 0
                assert len(script.statements) == before + 1
            finally:
                hold.release()
        assert len(script.statements) == before + 3
        assert script.most_active == 1


@pytest.mark.anyio
async def test_calls_from_worker_threads_reach_the_catalog_through_the_event_loop(
    tmp_path: Path,
) -> None:
    """Writes made from worker threads run as ordinary calls, one at a time.

    A download calls its sink in a worker thread of its own, and a sink that
    writes a row reaches the catalog through `anyio.from_thread.run`, so the
    write runs behind the catalog's limiter like any other call.
    """
    clock = FakeClock()
    script = Script()
    names = [f"partial-{index:032x}" for index in range(4)]
    async with opened(tmp_path, clock, script) as (catalog, _):

        def start_over(name: str) -> None:
            row = PartialRow(
                name=name,
                request_key=A,
                length=10,
                etag='"v1"',
                last_modified=None,
                final_url_key=B,
                created=clock.wall(),
            )
            from_thread.run(lambda: catalog.put_partial(row))

        async def in_a_thread(name: str) -> None:
            await to_thread.run_sync(partial(start_over, name))

        async with anyio.create_task_group() as group:
            for name in names:
                group.start_soon(partial(in_a_thread, name))
        assert [row.name for row in await catalog.partials(A)] == names
        assert script.most_active == 1


# Cancellation through the progress handler.


@pytest.mark.anyio
async def test_a_canceled_call_ends_its_statement_at_the_next_poll(
    tmp_path: Path,
) -> None:
    """The statement runs in steps that the test releases; a cancellation ends it.

    Each poll of the progress handler waits for the test, so the statement
    moves one step at a time, and no duration is measured. Once the call is
    canceled, the next poll ends the statement, the call raises the
    cancellation, and the catalog answers the next call.
    """
    clock = FakeClock()
    script = Script()
    async with opened(tmp_path, clock, script, progress_steps=1) as (catalog, _):
        await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
        outcome: list[str] = []
        scopes: list[anyio.CancelScope] = []
        polls = 0

        async def read() -> None:
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await catalog.blob(A)
                outcome.append("finished")
            if scope.cancelled_caught:
                outcome.append("canceled")
            script.poll_reached()

        script.gate()
        async with anyio.create_task_group() as group:
            group.start_soon(read)
            await to_thread.run_sync(script.wait_for_poll)
            assert outcome == []
            for _ in range(3):
                script.step()
                await to_thread.run_sync(script.wait_for_poll)
            assert outcome == []
            polls = script.polls
            assert polls == 4
            scopes[0].cancel()
            script.step()
        assert outcome == ["canceled"]
        assert script.polls == polls
        (connection,) = script.connections
        assert not connection.in_transaction
        script.gate_off()
        assert await catalog.blob(A) == BLOB


# SQLite's errors, each a store error or a defect, none crossing the port.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (
            sqlite_error(sqlite3.OperationalError, sqlite3.SQLITE_FULL, "SQLITE_FULL"),
            NoSpaceError,
            (
                "the store's catalog.sqlite cannot be written: the disk has no room"
                " (SQLITE_FULL)"
            ),
        ),
        (
            sqlite_error(
                sqlite3.OperationalError,
                sqlite3.SQLITE_IOERR_WRITE,
                "SQLITE_IOERR_WRITE",
            ),
            IoFailedError,
            "the store's catalog.sqlite cannot be used (SQLITE_IOERR_WRITE)",
        ),
        (
            sqlite_error(
                sqlite3.OperationalError, sqlite3.SQLITE_CANTOPEN, "SQLITE_CANTOPEN"
            ),
            StoreUnusableError,
            "the store's catalog.sqlite cannot be opened (SQLITE_CANTOPEN)",
        ),
        (
            sqlite_error(
                sqlite3.DatabaseError, sqlite3.SQLITE_CORRUPT, "SQLITE_CORRUPT"
            ),
            CatalogUnusableError,
            (
                "the store's catalog.sqlite cannot be trusted: SQLite reported"
                " SQLITE_CORRUPT"
            ),
        ),
        (
            sqlite_error(sqlite3.OperationalError, None, None),
            CatalogUnusableError,
            (
                "the store's catalog.sqlite cannot be trusted: SQLite reported an"
                " unknown SQLite error"
            ),
        ),
        (
            sqlite_error(
                sqlite3.OperationalError, sqlite3.SQLITE_ERROR, "no such table: x"
            ),
            CatalogUnusableError,
            (
                "the store's catalog.sqlite cannot be trusted: SQLite reported an"
                " unknown SQLite error"
            ),
        ),
        (
            sqlite_error(
                sqlite3.ProgrammingError, sqlite3.SQLITE_MISUSE, "SQLITE_MISUSE"
            ),
            InternalError,
            (
                "the store's catalog.sqlite refused a statement of provsnap's"
                " (SQLITE_MISUSE)"
            ),
        ),
        (
            sqlite_error(sqlite3.InterfaceError, None, None),
            InternalError,
            (
                "the store's catalog.sqlite refused a statement of provsnap's (an"
                " unknown SQLite error)"
            ),
        ),
    ],
)
async def test_sqlites_errors_become_the_stores(
    tmp_path: Path, error: sqlite3.Error, expected: type[ProvsnapError], message: str
) -> None:
    """Each error becomes one of the store's, with no SQLite exception attached."""
    clock = FakeClock()
    script = Script()
    async with opened(tmp_path, clock, script) as (catalog, _):
        script.raising("INSERT INTO encodings", lambda: error)
        seen: list[ProvsnapError] = []
        try:
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
        except ProvsnapError as raised:
            seen.append(raised)
        (failure,) = seen
        assert failure.__cause__ is None
        assert failure.__context__ is None
        with raises_exactly(expected, message):
            raise failure
        (connection,) = script.connections
        assert not connection.in_transaction
        assert await catalog.blob(A) is None


@pytest.mark.anyio
async def test_a_rollback_that_fails_is_reported(tmp_path: Path) -> None:
    """A transaction that cannot be rolled back fails with the rollback's error."""
    clock = FakeClock()
    script = Script()
    async with opened(tmp_path, clock, script) as (catalog, _):
        script.raising(
            "INSERT INTO encodings",
            lambda: sqlite_error(
                sqlite3.OperationalError,
                sqlite3.SQLITE_IOERR_WRITE,
                "SQLITE_IOERR_WRITE",
            ),
        )
        script.raising(
            "ROLLBACK",
            lambda: sqlite_error(
                sqlite3.OperationalError, sqlite3.SQLITE_IOERR, "SQLITE_IOERR"
            ),
        )
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be used (SQLITE_IOERR)"
        ):
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)


@pytest.mark.anyio
async def test_an_interrupt_that_no_cancellation_asked_for_is_reported(
    tmp_path: Path,
) -> None:
    """An interrupted statement with no cancellation behind it is no busy catalog."""
    clock = FakeClock()
    script = Script()
    async with opened(tmp_path, clock, script) as (catalog, _):
        script.raising(
            SELECT_BLOB,
            lambda: sqlite_error(
                sqlite3.OperationalError, sqlite3.SQLITE_INTERRUPT, "SQLITE_INTERRUPT"
            ),
        )
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite cannot be trusted: SQLite reported"
            " SQLITE_INTERRUPT",
        ):
            await catalog.blob(A)


@pytest.mark.anyio
async def test_a_close_that_fails_is_reported_once(tmp_path: Path) -> None:
    """A connection whose close fails reports it, and is closed for good."""
    clock = FakeClock()
    with store(tmp_path) as (root, location):

        class Failing(sqlite3.Connection):
            @override
            def close(self) -> None:
                super().close()
                raise sqlite_error(
                    sqlite3.OperationalError,
                    sqlite3.SQLITE_IOERR_CLOSE,
                    "SQLITE_IOERR_CLOSE",
                )

        catalog = await SqliteCatalog.open(
            root, location, clock=clock, settings=CatalogSettings(factory=Failing)
        )
        with raises_exactly(
            IoFailedError,
            "the store's catalog.sqlite cannot be used (SQLITE_IOERR_CLOSE)",
        ):
            await catalog.close()
        await catalog.close()
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.blob(A)


# The open's own steps, rewritten.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("PRAGMA journal_mode=DELETE", "SQLite answered 'delete'"),
        ("SELECT 'odd'", "SQLite answered another mode"),
    ],
)
async def test_a_catalog_that_does_not_answer_wal_is_refused(
    tmp_path: Path, answer: str, message: str
) -> None:
    """The mode that `journal_mode` answers must be `wal`."""
    clock = FakeClock()
    script = Script()
    script.rewriting("PRAGMA journal_mode=WAL", [answer])
    with raises_exactly(
        CatalogUnusableError,
        f"the store's catalog.sqlite does not run in WAL mode: {message}",
    ):
        async with opened(tmp_path, clock, script):
            pass


@pytest.mark.anyio
async def test_a_version_that_keeps_changing_is_refused(tmp_path: Path) -> None:
    """An open whose version moves under it at every read gives up, and refuses it."""
    clock = FakeClock()
    with store(tmp_path) as (root, location):
        async with await SqliteCatalog.open(root, location, clock=clock):
            pass
        script = Script()
        script.rewriting("PRAGMA user_version", ["SELECT 2", "SELECT 0"])
        notes = ("CREATE TABLE notes (x)",)
        settings = CatalogSettings(
            factory=script.factory(), history=(*CatalogSettings().history, notes)
        )
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite changed its version while it was opened",
        ):
            await SqliteCatalog.open(root, location, clock=clock, settings=settings)


@pytest.mark.anyio
async def test_a_version_that_is_not_a_number_is_refused(tmp_path: Path) -> None:
    """A `user_version` that is not an integer is no version of the catalog."""
    clock = FakeClock()
    script = Script()
    script.rewriting("PRAGMA user_version", ["SELECT 'one'"])
    with raises_exactly(
        CatalogUnusableError,
        "the store's catalog.sqlite has a schema other than its version's",
    ):
        async with opened(tmp_path, clock, script):
            pass

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the store lock, `provsnap._store.lock`.

The tests of what the lock is run twice, against the system's own `flock`
on a temporary directory and against the in-memory disk of `fakes.disk`,
whose locks answer as the system's do. Each open of the store's root holds
its own open `store.lock`, so two opens contend as two processes would. A
run that waits does so on the virtual time of `fakes.clock`, so no verdict
depends on the wall clock; failures of the system are scripted at the disk
seam with `fakes.disk.ScriptedDisk`.
"""

import errno
import math
import os
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import override

import anyio
import anyio.lowlevel
import anyio.to_thread
import pytest
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from fakes.disk import Fail, Hold, MemoryDisk, Run, ScriptedDisk, Step
from provsnap._core.errors import InternalError
from provsnap._store.disk import (
    Access,
    Disk,
    FileKind,
    FileStatus,
    StoreRoot,
    SystemDisk,
)
from provsnap._store.errors import IoFailedError, StoreLockedError, StoreUnusableError
from provsnap._store.layout import STORE_LOCK
from provsnap._store.lock import (
    LOCK_RETRY,
    WAIT_NOTICE,
    StoreLock,
    exclusive_lock,
    shared_lock,
)

HELD = (
    "another provsnap process holds the store's store.lock, so the store cannot be"
    " held exclusively; try again once no other provsnap process uses it"
)
"""The whole message of `store.locked` when the lock is held elsewhere."""

LOCK_NAME = STORE_LOCK.name
"""The lock file's name, as the disk seam's calls carry it."""

BROKEN_RULE = 30.0
"""How long, on the event loop's own clock, a test lets a step take that a
broken rule would make wait without end; a correct rule never comes near it,
so no verdict rests on how long a step took."""


@dataclass
class World:
    """A disk, a directory on it that holds the store, and its user."""

    disk: Disk
    store: Path
    user: int
    memory: MemoryDisk | None

    def open(self, *, shared: bool = False, disk: Disk | None = None) -> StoreRoot:
        """Open the store's root, as one process would."""
        access = Access(user=self.user, shared=shared)
        return StoreRoot.open(disk or self.disk, self.store, access)

    def status(self, name: str) -> FileStatus | None:
        """Say what an entry of the store's root is, without following a link."""
        path = self.store / name
        if self.memory is not None:
            return self.memory.lstat(path)
        try:
            return FileStatus.of(path.lstat())
        except FileNotFoundError:
            return None


@pytest.fixture(params=["system", "memory"])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    """A store on the system's disk or in memory, with the umask 022.

    Args:
        request: Which disk.
        tmp_path: The test's directory, for the system's disk.

    Yields:
        The world; a memory disk must have no descriptor left open after it.
    """
    if request.param == "system":
        previous = os.umask(0o022)
        try:
            yield World(SystemDisk(), tmp_path / "store", os.geteuid(), None)
        finally:
            os.umask(previous)
        return
    memory = MemoryDisk()
    memory.make_tree("/home/ada")
    yield World(memory, Path("/home/ada/store"), memory.user, memory)
    assert memory.open_handles == 0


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


def _root(disk: Disk, memory: MemoryDisk, *, shared: bool = False) -> StoreRoot:
    access = Access(user=memory.user, shared=shared)
    return StoreRoot.open(disk, Path("/home/ada/store"), access)


@asynccontextmanager
async def _closing(root: StoreRoot) -> AsyncGenerator[StoreRoot]:
    try:
        yield root
    finally:
        root.close()


class _NoWaitClock(FakeClock):
    """A clock that fails a test whose run waits on it."""

    @override
    async def wait_until(self, when: float) -> None:
        del when
        pytest.fail("the run waited for a lock that it should have had at once")


class _CancelingClock:
    """A `Clock` that cancels a scope at the wait that `at` counts, then waits."""

    def __init__(self, clock: FakeClock, at: int) -> None:
        self.clock = clock
        self.at = at
        self.waits = 0
        self.scope = anyio.CancelScope()

    def monotonic(self) -> float:
        return self.clock.monotonic()

    def wall(self) -> datetime:
        return self.clock.wall()

    async def wait_until(self, when: float) -> None:
        self.waits += 1
        if self.waits == self.at:
            self.scope.cancel()
        await self.clock.wait_until(when)


class _Recording(MemoryDisk):
    """A memory disk that records how each file is opened, and may lose a race.

    When `race` is set, another process creates `store.lock` just before the
    first exclusive create of it, which then finds the name taken.
    """

    def __init__(self, *, race: bool) -> None:
        super().__init__()
        self.opened: list[tuple[str, bool]] = []
        self._race = race

    @override
    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        self.opened.append((name, write))
        return super().open_file(parent, name, write=write)

    @override
    def create_file(self, parent: int, name: str, mode: int) -> int:
        if self._race:
            self._race = False
            self.close(super().create_file(parent, name, mode))
            raise OSError(errno.EEXIST, os.strerror(errno.EEXIST))
        return super().create_file(parent, name, mode)


def _locks(disk: ScriptedDisk) -> int:
    return sum(call.step is Step.LOCK for call in disk.calls)


def test_the_lock_s_number() -> None:
    """A run tries a held lock again every 50 milliseconds (ADR 0080)."""
    assert LOCK_RETRY == 0.05


# The file.


@pytest.mark.anyio
@pytest.mark.parametrize(("shared", "mode"), [(False, 0o600), (True, 0o660)])
async def test_a_missing_lock_file_is_created_with_the_catalog_s_mode(
    world: World, *, shared: bool, mode: int
) -> None:
    """`store.lock` is made exclusively, with its exact mode whatever the umask."""
    async with _closing(world.open(shared=shared)) as root:
        assert world.status(LOCK_NAME) is None
        async with exclusive_lock(root) as lock:
            assert (lock.exclusive, lock.held) == (True, True)
        assert lock.held is False
    status = world.status(LOCK_NAME)
    assert status is not None
    assert (status.kind, status.mode, status.size) == (FileKind.REGULAR, mode, 0)


@pytest.mark.anyio
async def test_an_existing_lock_file_is_used_as_it_is(memory: MemoryDisk) -> None:
    """A `store.lock` that exists keeps its mode, its owner, and its bytes."""
    memory.make_tree("/home/ada/store")
    memory.plant_file("/home/ada/store/store.lock", b"left", mode=0o640, owner=7)
    async with (
        _closing(_root(memory, memory)) as root,
        shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail),
    ):
        pass
    status = memory.lstat("/home/ada/store/store.lock")
    assert status is not None
    assert (status.mode, status.owner) == (0o640, 7)
    assert memory.read_file("/home/ada/store/store.lock") == b"left"


@pytest.mark.anyio
@pytest.mark.parametrize("race", [False, True])
async def test_the_lock_file_is_opened_for_reading_and_writing(*, race: bool) -> None:
    """Every open is writable, as an exclusive `flock` on NFS needs.

    That includes the open after another process won the race to create it.
    """
    disk = _Recording(race=race)
    disk.make_tree("/home/ada")
    async with _closing(_root(disk, disk)) as root:
        async with exclusive_lock(root):
            pass
        async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
            pass
    # The exclusive holder's first open finds no file; after a lost race it
    # opens the other process's file, and the shared holder opens it again.
    opens = 3 if race else 2
    assert disk.opened == [(LOCK_NAME, True)] * opens
    assert disk.open_handles == 0


@pytest.mark.anyio
@pytest.mark.parametrize("exclusive", [False, True])
async def test_a_link_at_the_lock_file_is_refused_and_not_followed(
    world: World, *, exclusive: bool
) -> None:
    """A link in place of `store.lock` is never followed, so its target is untouched."""
    async with _closing(world.open()) as root:
        target = world.store.parent / "elsewhere"
        if world.memory is None:
            target.write_bytes(b"theirs")
            (world.store / LOCK_NAME).symlink_to(target)
        else:
            world.memory.plant_file(target, b"theirs")
            world.memory.plant_link(world.store / LOCK_NAME, str(target))
        with raises_exactly(
            StoreUnusableError,
            "the store's store.lock is a link, which the store never follows",
        ):
            if exclusive:
                async with exclusive_lock(root):
                    pass
            else:
                async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
                    pass
    if world.memory is None:
        assert target.read_bytes() == b"theirs"
    else:
        assert world.memory.read_file(target) == b"theirs"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["directory", "fifo"])
async def test_a_lock_file_that_is_not_a_regular_file_is_refused(
    world: World, kind: str
) -> None:
    """A directory or a FIFO in place of `store.lock` is refused."""
    async with _closing(world.open()) as root:
        path = world.store / LOCK_NAME
        if world.memory is None and kind == "directory":
            path.mkdir()
        elif world.memory is None:
            os.mkfifo(path)
        elif kind == "directory":
            world.memory.make_tree(path)
        else:
            world.memory.plant_fifo(path)
        with raises_exactly(
            StoreUnusableError, "the store's store.lock is not a regular file"
        ):
            async with exclusive_lock(root):
                pass


@pytest.mark.anyio
async def test_a_lock_file_made_meanwhile_by_another_process_is_used(
    memory: MemoryDisk,
) -> None:
    """A file that appears between the open and the exclusive create is opened."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        disk.on(
            Step.CREATE_FILE,
            Run(lambda: memory.plant_file("/home/ada/store/store.lock", mode=0o600)),
            match=LOCK_NAME,
        )
        async with exclusive_lock(root) as lock:
            assert lock.held
    opens = [call.step for call in disk.calls if call.name == LOCK_NAME]
    assert opens[:3] == [Step.OPEN_FILE, Step.CREATE_FILE, Step.OPEN_FILE]


@pytest.mark.anyio
async def test_a_lock_file_removed_as_it_was_made_is_refused(
    memory: MemoryDisk,
) -> None:
    """A file that comes and goes between the three calls leaves nothing to lock."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        disk.on(
            Step.CREATE_FILE,
            Run(lambda: memory.plant_file("/home/ada/store/store.lock")),
            match=LOCK_NAME,
        )
        disk.on(
            Step.OPEN_FILE,
            Run(lambda: memory.remove_entry("/home/ada/store/store.lock")),
            nth=2,
            match=LOCK_NAME,
        )
        with raises_exactly(
            StoreUnusableError, "the store's store.lock was removed as it was created"
        ):
            async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
                pass


@pytest.mark.anyio
@pytest.mark.parametrize("exclusive", [False, True])
async def test_a_lock_file_whose_mode_cannot_be_set_is_left_in_place(
    world: World, *, exclusive: bool
) -> None:
    """Another process may have opened the new `store.lock`, so its name stays."""
    disk = ScriptedDisk(world.disk)
    async with _closing(world.open(disk=disk)) as root:
        disk.on(Step.SET_MODE, Fail(errno.EIO), match=LOCK_NAME)
        with raises_exactly(
            IoFailedError, "the store's store.lock cannot be given its mode (EIO)"
        ):
            if exclusive:
                async with exclusive_lock(root):
                    pass
            else:
                async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
                    pass
    status = world.status(LOCK_NAME)
    assert status is not None
    assert status.kind is FileKind.REGULAR
    assert Step.REMOVE not in [call.step for call in disk.calls]


# Who holds it.


@pytest.mark.anyio
async def test_runs_share_the_lock_and_shut_out_gc(world: World) -> None:
    """Two runs hold it at once; `gc` then fails at once, and the runs keep it."""
    clock = _NoWaitClock()
    async with (
        _closing(world.open()) as first,
        _closing(world.open()) as second,
        _closing(world.open()) as maintenance,
    ):
        async with (
            shared_lock(first, clock=clock, notice=pytest.fail) as one,
            shared_lock(second, clock=clock, notice=pytest.fail) as two,
        ):
            assert (one.exclusive, two.exclusive) == (False, False)
            with anyio.fail_after(BROKEN_RULE), raises_exactly(StoreLockedError, HELD):
                async with exclusive_lock(maintenance):
                    pass
            assert (one.held, two.held) == (True, True)
            async with shared_lock(maintenance, clock=clock, notice=pytest.fail):
                pass
        async with exclusive_lock(maintenance) as lock:
            assert lock.exclusive


@pytest.mark.anyio
async def test_gc_fails_at_once_while_another_holds_the_lock_exclusively(
    world: World,
) -> None:
    """An exclusive holder shuts out a second one, in the same process too."""
    async with (
        _closing(world.open()) as first,
        _closing(world.open()) as second,
        exclusive_lock(first),
    ):
        with anyio.fail_after(BROKEN_RULE), raises_exactly(StoreLockedError, HELD):
            async with exclusive_lock(second):
                pass


@pytest.mark.anyio
async def test_a_refused_exclusive_lock_leaves_no_file_open(memory: MemoryDisk) -> None:
    """The file that `gc` opened is closed when it finds the lock held."""
    async with (
        _closing(_root(memory, memory)) as first,
        _closing(_root(memory, memory)) as second,
        shared_lock(first, clock=_NoWaitClock(), notice=pytest.fail),
    ):
        before = memory.open_handles
        with anyio.fail_after(BROKEN_RULE), raises_exactly(StoreLockedError, HELD):
            async with exclusive_lock(second):
                pass
        assert memory.open_handles == before


# A run that waits.


async def _hold_exclusively(root: StoreRoot, clock: FakeClock, until: float) -> None:
    async with exclusive_lock(root):
        await clock.wait_until(until)


@pytest.mark.anyio
async def test_a_run_waits_for_gc_and_then_goes_on(world: World) -> None:
    """The run gives its notice once, tries again through the clock, and proceeds."""
    clock = FakeClock()
    notices: list[str] = []
    entered: list[float] = []
    async with (
        _closing(world.open()) as maintenance,
        _closing(world.open()) as run,
    ):

        async def gc() -> None:
            await _hold_exclusively(maintenance, clock, 2.5)

        async def work() -> None:
            async with shared_lock(run, clock=clock, notice=notices.append, retry=1.0):
                entered.append(clock.monotonic())

        with anyio.fail_after(BROKEN_RULE):
            await clock.run_participants(gc, work)
    assert notices == [WAIT_NOTICE]
    assert entered == [3.0]
    assert clock.violations == ()


@pytest.mark.anyio
async def test_a_run_tries_again_every_lock_retry(memory: MemoryDisk) -> None:
    """With no retry given, the run's tries are `LOCK_RETRY` apart."""
    clock = FakeClock()
    disk = ScriptedDisk(memory)
    entered: list[float] = []
    async with (
        _closing(_root(disk, memory)) as maintenance,
        _closing(_root(disk, memory)) as run,
    ):

        async def gc() -> None:
            await _hold_exclusively(maintenance, clock, 2.5 * LOCK_RETRY)

        async def work() -> None:
            async with shared_lock(run, clock=clock, notice=lambda _: None):
                entered.append(clock.monotonic())

        with anyio.fail_after(BROKEN_RULE):
            await clock.run_participants(gc, work)
    assert entered == [pytest.approx(3 * LOCK_RETRY)]
    # One try by `gc`, and four by the run: at 0, 1, 2, and 3 times the retry.
    assert _locks(disk) == 5


@pytest.mark.anyio
async def test_a_run_that_finds_the_lock_free_neither_notices_nor_waits(
    world: World,
) -> None:
    """A run that has the lock at once says nothing and never waits."""
    async with (
        _closing(world.open()) as root,
        shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail) as lock,
    ):
        assert lock.held


@pytest.mark.anyio
async def test_a_cancellation_ends_the_wait(memory: MemoryDisk) -> None:
    """A run canceled while it waits gives up, closes its file, and holds nothing."""
    disk = ScriptedDisk(memory)
    clock = _CancelingClock(FakeClock(), at=3)
    notices: list[str] = []
    async with (
        _closing(_root(disk, memory)) as maintenance,
        _closing(_root(disk, memory)) as run,
    ):
        async with exclusive_lock(maintenance) as held:
            before = memory.open_handles
            with clock.scope:
                async with (
                    clock.clock.participant(),
                    shared_lock(run, clock=clock, notice=notices.append),
                ):
                    pytest.fail("the run had the lock while gc held it")
            assert clock.scope.cancelled_caught
            # One try by `gc`, and three by the run, before each of its waits.
            assert (clock.waits, _locks(disk), notices) == (3, 4, [WAIT_NOTICE])
            assert memory.open_handles == before
            assert held.held
        # The third wait was canceled before any time passed.
        assert clock.clock.monotonic() == 2 * LOCK_RETRY
        async with exclusive_lock(run):
            pass


@pytest.mark.anyio
async def test_a_notice_that_fails_ends_the_wait_and_closes_the_file(
    memory: MemoryDisk,
) -> None:
    """The caller's notice may raise; the run then gives up its file."""

    def refuse(_: str) -> None:
        msg = "the notice failed"
        raise RuntimeError(msg)

    async with (
        _closing(_root(memory, memory)) as maintenance,
        _closing(_root(memory, memory)) as run,
        exclusive_lock(maintenance),
    ):
        before = memory.open_handles
        with pytest.raises(RuntimeError, match=r"^the notice failed$"):
            async with shared_lock(run, clock=_NoWaitClock(), notice=refuse):
                pass
        assert memory.open_handles == before


# Letting it go.


async def _leave(ending: str, scope: anyio.CancelScope) -> None:
    # Ends a block in the way that `ending` names.
    if ending == "error":
        msg = "the block failed"
        raise RuntimeError(msg)
    if ending == "cancellation":
        scope.cancel()
        await anyio.lowlevel.checkpoint()


async def _fail_while_holding(root: StoreRoot) -> None:
    async with exclusive_lock(root):
        msg = "the block failed"
        raise RuntimeError(msg)


@pytest.mark.anyio
@pytest.mark.parametrize("exclusive", [False, True])
@pytest.mark.parametrize("ending", ["return", "error", "cancellation"])
async def test_the_lock_is_let_go_on_every_exit_path(
    world: World, *, exclusive: bool, ending: str
) -> None:
    """A return, an error, or a cancellation lets the lock go and closes its file."""
    async with _closing(world.open()) as root, _closing(world.open()) as other:
        held: list[StoreLock] = []
        with anyio.CancelScope() as scope:
            try:
                if exclusive:
                    context = exclusive_lock(root)
                else:
                    context = shared_lock(
                        root, clock=_NoWaitClock(), notice=pytest.fail
                    )
                async with context as lock:
                    held.append(lock)
                    await _leave(ending, scope)
            except RuntimeError:
                assert ending == "error"
        assert scope.cancelled_caught is (ending == "cancellation")
        assert [lock.held for lock in held] == [False]
        async with exclusive_lock(other):
            pass


def test_a_lock_let_go_twice_is_let_go_once(memory: MemoryDisk) -> None:
    """A second release does nothing, so no descriptor is closed twice."""
    disk = ScriptedDisk(memory)
    root = _root(disk, memory)
    handle = root.create_file(root.handle, STORE_LOCK, 0o600)
    assert handle is not None
    assert root.lock(handle, STORE_LOCK, exclusive=True)
    lock = StoreLock(root, handle, exclusive=True)
    lock.release()
    lock.release()
    assert [call.step for call in disk.calls if call.name == LOCK_NAME][-2:] == [
        Step.UNLOCK,
        Step.CLOSE,
    ]
    closes = [call for call in disk.calls if call.step is Step.CLOSE]
    assert [call.name for call in closes] == [LOCK_NAME]
    root.close()


@pytest.mark.anyio
async def test_a_failure_to_let_go_is_reported_and_the_file_closed(
    memory: MemoryDisk,
) -> None:
    """After a block that succeeded, a failed `unlock` is the store's error."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        before = memory.open_handles
        disk.on(Step.UNLOCK, Fail(errno.EIO), match=LOCK_NAME)
        with raises_exactly(
            IoFailedError, "the store's store.lock cannot be unlocked (EIO)"
        ):
            async with exclusive_lock(root):
                pass
        assert memory.open_handles == before
        async with exclusive_lock(root):
            pass


@pytest.mark.anyio
async def test_a_failure_to_close_the_lock_file_is_reported(memory: MemoryDisk) -> None:
    """After a block that succeeded, a failed `close` is the store's error."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        disk.on(Step.CLOSE, Fail(errno.EIO), match=LOCK_NAME, after=True)
        with raises_exactly(
            IoFailedError, "the store's store.lock cannot be closed (EIO)"
        ):
            async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
                pass


@pytest.mark.anyio
async def test_a_failure_to_let_go_after_a_failed_block_is_passed_over(
    memory: MemoryDisk,
) -> None:
    """The block's own error goes on, and the file is still closed."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        before = memory.open_handles
        disk.on(Step.UNLOCK, Fail(errno.EIO), match=LOCK_NAME)
        with pytest.raises(RuntimeError, match=r"^the block failed$"):
            await _fail_while_holding(root)
        assert memory.open_handles == before


@pytest.mark.anyio
@pytest.mark.parametrize("exclusive", [False, True])
async def test_a_failure_to_take_the_lock_is_reported_and_the_file_closed(
    memory: MemoryDisk, *, exclusive: bool
) -> None:
    """A `flock` that fails for another reason than a holder is the store's error."""
    disk = ScriptedDisk(memory)
    async with _closing(_root(disk, memory)) as root:
        before = memory.open_handles
        disk.on(Step.LOCK, Fail(errno.ENOLCK), match=LOCK_NAME)
        with raises_exactly(
            IoFailedError, "the store's store.lock cannot be locked (ENOLCK)"
        ):
            if exclusive:
                async with exclusive_lock(root):
                    pass
            else:
                async with shared_lock(root, clock=_NoWaitClock(), notice=pytest.fail):
                    pass
        assert memory.open_handles == before


@pytest.mark.anyio
async def test_letting_go_holds_the_exit_no_longer_than_the_grace(
    memory: MemoryDisk,
) -> None:
    """An `unlock` that hangs is passed over after the grace, and finishes later."""
    disk = ScriptedDisk(memory)
    hold = Hold()
    closed = threading.Event()
    async with (
        _closing(_root(disk, memory)) as root,
        _closing(_root(disk, memory)) as other,
    ):
        disk.on(Step.UNLOCK, hold, match=LOCK_NAME)
        async with exclusive_lock(root, close_grace=0.01):
            pass
        # The exit returned while the passed-over call still holds the lock.
        with anyio.fail_after(BROKEN_RULE), raises_exactly(StoreLockedError, HELD):
            async with exclusive_lock(other):
                pass
        disk.on(Step.CLOSE, Run(closed.set), match=LOCK_NAME, after=True)
        hold.release()
        assert await anyio.to_thread.run_sync(lambda: closed.wait(30))
        async with exclusive_lock(other):
            pass


@pytest.mark.anyio
async def test_a_full_thread_limiter_cannot_keep_the_lock(memory: MemoryDisk) -> None:
    """The release needs no token of the default thread limiter, so it still runs."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    borrowers: list[object] = []
    async with _closing(_root(memory, memory)) as root:
        try:
            async with exclusive_lock(root, close_grace=BROKEN_RULE) as lock:
                while limiter.available_tokens:
                    borrower = object()
                    limiter.acquire_on_behalf_of_nowait(borrower)
                    borrowers.append(borrower)
            assert lock.held is False
        finally:
            for borrower in borrowers:
                limiter.release_on_behalf_of(borrower)
        assert borrowers
        async with exclusive_lock(root):
            pass


# Misuse by provsnap's own code.


@pytest.mark.anyio
@pytest.mark.parametrize(
    "seconds", [0, -1.0, math.inf, math.nan, untyped("1"), untyped(value=True)]
)
async def test_the_retry_and_the_grace_must_be_positive_and_finite(
    memory: MemoryDisk, seconds: float
) -> None:
    """A retry or a grace that is not a positive, finite number is a defect."""
    async with _closing(_root(memory, memory)) as root:
        with raises_exactly(
            InternalError,
            "the store lock's retry must be a positive, finite number of seconds",
        ):
            async with shared_lock(
                root, clock=_NoWaitClock(), notice=pytest.fail, retry=seconds
            ):
                pass
        grace = (
            "the store lock's close_grace must be a positive, finite number of seconds"
        )
        with raises_exactly(InternalError, grace):
            async with shared_lock(
                root, clock=_NoWaitClock(), notice=pytest.fail, close_grace=seconds
            ):
                pass
        with raises_exactly(InternalError, grace):
            async with exclusive_lock(root, close_grace=seconds):
                pass

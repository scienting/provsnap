# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for where a run's journal lies and how it starts, `provsnap._store.journal`.

A journal opens in a new run's directory, `runs/<run_id>/`, under a run ID
drawn from a fixed clock and a seeded source, and its first line names the
journal's format, the run, and provsnap's version. Most tests run twice, on
the system's disk in a temporary directory and on the in-memory disk of
`fakes.disk`; a test that scripts a failure of the disk runs on the memory
disk alone.
"""

import errno
import os
import random
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

import provsnap
from fakes.clock import FakeClock
from fakes.disk import Fail, MemoryDisk, Run, ScriptedDisk, Step
from provsnap._core.errors import InternalError
from provsnap._net.events import EVENTS, ClosedEvent
from provsnap._store.disk import (
    PRIVATE_FILE_MODE,
    Access,
    Disk,
    FileStatus,
    StoreRoot,
    SystemDisk,
)
from provsnap._store.errors import IoFailedError, NoSpaceError, StoreUnusableError
from provsnap._store.journal import (
    FORMAT_VERSION,
    QUEUE_EVENTS,
    JournalHeader,
    open_journal,
)
from provsnap._store.layout import (
    JOURNAL_NAME,
    NAME_DRAWS,
    RUNS,
    journal_path,
    make_run_id,
    run_directory,
)

pytestmark = pytest.mark.anyio

WALL = datetime(2026, 12, 3, 10, 15, 0, tzinfo=UTC)
"""The time at which every run of these tests starts."""

SEED = 20261203
"""The seed of every run's source of random bits."""

CLOSED = ClosedEvent(seq=0, monotonic=0.0, wall=WALL)


def _source() -> random.Random:
    return random.Random(SEED)  # noqa: S311 - a seeded source for a test, not a secret


def _run_ids(count: int) -> list[str]:
    # The run IDs that a journal opened with the tests' clock and source
    # draws, in order.
    clock, source = FakeClock(wall=WALL), _source()
    return [make_run_id(clock, source) for _ in range(count)]


@dataclass
class World:
    """A disk, the store's path on it, and what a test plants and reads there.

    Attributes:
        disk: The disk.
        store: The store's root, which the first open creates.
        user: The user who owns what the disk creates.
        memory: The memory disk, or `None` for the system's.
    """

    disk: Disk
    store: Path
    user: int
    memory: MemoryDisk | None

    def make_directory(self, path: PurePosixPath) -> None:
        """Make a directory below the store's root, and those above it, as 0700."""
        self.make_tree(self.store / path)

    def make_tree(self, target: Path) -> None:
        """Make a directory by its absolute path, and those above it, as 0700."""
        if self.memory is not None:
            self.memory.make_tree(target)
        else:
            target.mkdir(mode=0o700, parents=True)

    def plant_link(self, path: PurePosixPath, target: Path) -> None:
        """Put a symbolic link below the store's root."""
        if self.memory is not None:
            self.memory.plant_link(self.store / path, str(target))
        else:
            (self.store / path).symlink_to(target)

    def plant_file(self, path: PurePosixPath, data: bytes) -> None:
        """Put a regular file below the store's root."""
        if self.memory is not None:
            self.memory.plant_file(self.store / path, data)
        else:
            (self.store / path).write_bytes(data)

    def read(self, path: PurePosixPath) -> bytes:
        """Read a file below the store's root."""
        if self.memory is not None:
            return self.memory.read_file(self.store / path)
        return (self.store / path).read_bytes()

    def names(self, path: Path) -> tuple[str, ...]:
        """List a directory, sorted."""
        if self.memory is not None:
            return self.memory.names(path)
        return tuple(sorted(entry.name for entry in path.iterdir()))

    def lstat(self, path: PurePosixPath) -> FileStatus | None:
        """Say what an entry below the store's root is, without following a link."""
        if self.memory is not None:
            return self.memory.lstat(self.store / path)
        try:
            return FileStatus.of((self.store / path).lstat())
        except FileNotFoundError:
            return None

    def set_umask(self, mask: int) -> None:
        """Set the umask that new entries get."""
        if self.memory is not None:
            self.memory.umask = mask
        else:
            os.umask(mask)


@pytest.fixture(params=["system", "memory"])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    """A world on the system's disk or in memory, with the umask 022.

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


@contextmanager
def _root(world: World, *, shared: bool = False) -> Generator[StoreRoot]:
    root = StoreRoot.open(
        world.disk, world.store, Access(user=world.user, shared=shared)
    )
    try:
        yield root
    finally:
        root.close()


@contextmanager
def _scripted(memory: MemoryDisk) -> Generator[tuple[ScriptedDisk, StoreRoot]]:
    disk = ScriptedDisk(memory)
    root = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    try:
        yield disk, root
    finally:
        root.close()


async def _open_and_close(root: StoreRoot) -> str:
    async with open_journal(
        root, clock=FakeClock(wall=WALL), source=_source()
    ) as journal:
        return journal.run_id


def _header(run_id: str) -> bytes:
    return (
        b'{"format_version":1,"run_id":"'
        + run_id.encode()
        + b'","provsnap_version":"'
        + provsnap.__version__.encode()
        + b'"}\n'
    )


# The run's directory and the first line.


async def test_a_journal_starts_with_a_line_that_names_it(world: World) -> None:
    """The format's version, the run's ID, and provsnap's version, and nothing else."""
    with _root(world) as root:
        async with open_journal(
            root, clock=FakeClock(wall=WALL), source=_source()
        ) as journal:
            [run_id] = _run_ids(1)
            assert journal.run_id == run_id
            assert run_id.startswith("20261203T101500Z-")
            assert journal.path == PurePosixPath("runs", run_id, JOURNAL_NAME)
            assert journal.path == journal_path(run_id)
            assert world.read(journal.path) == _header(run_id)
    data = world.read(journal.path)
    assert data == _header(run_id)
    header = JournalHeader.model_validate_json(data)
    assert header == JournalHeader(
        format_version=FORMAT_VERSION,
        run_id=run_id,
        provsnap_version=provsnap.__version__,
    )
    assert FORMAT_VERSION == 1
    assert world.names(world.store / RUNS) == (run_id,)
    assert world.names(world.store / run_directory(run_id)) == (JOURNAL_NAME,)


async def test_the_first_line_is_not_an_event_nor_an_event_the_first_line(
    world: World,
) -> None:
    """A reader tells the first line from the events by the schema alone."""
    with _root(world) as root:
        run_id = await _open_and_close(root)
    line = world.read(journal_path(run_id))
    with pytest.raises(ValidationError):
        EVENTS.validate_json(line)
    with pytest.raises(ValidationError):
        JournalHeader.model_validate_json(EVENTS.dump_json(CLOSED))


@pytest.mark.parametrize(
    "changes",
    [
        {"format_version": 0},
        {"format_version": untyped("1")},
        {"run_id": "20261203T101500Z-1A2B3C4D"},
        {"run_id": "../20261203T101500Z-1a2b3c4d"},
        {"provsnap_version": "1.0 (patched)"},
        {"extra": True},
    ],
)
def test_the_first_line_is_strict(changes: dict[str, object]) -> None:
    """A first line with a member out of its form, or one more member, is refused."""
    good = {
        "format_version": 1,
        "run_id": "20261203T101500Z-1a2b3c4d",
        "provsnap_version": "0.1.0",
    }
    JournalHeader.model_validate(good)
    with pytest.raises(ValidationError):
        JournalHeader.model_validate(good | changes)


@pytest.mark.parametrize(("shared", "mode"), [(False, 0o700), (True, 0o770)])
@pytest.mark.parametrize("umask", [0o022, 0o077, 0])
async def test_the_run_s_directory_and_its_journal_take_their_modes(
    world: World, *, shared: bool, mode: int, umask: int
) -> None:
    """The store's directory mode for `runs/` and the run, and 0600 for the journal."""
    with _root(world, shared=shared) as root:
        world.set_umask(umask)
        run_id = await _open_and_close(root)
    for path, expected in (
        (RUNS, mode),
        (run_directory(run_id), mode),
        (journal_path(run_id), PRIVATE_FILE_MODE),
    ):
        status = world.lstat(path)
        assert status is not None
        assert status.mode == expected, path


# Drawing the run's ID.


async def test_a_run_whose_directory_exists_draws_again(world: World) -> None:
    """The next draw names a free directory, and the taken one is left as it was."""
    first, second = _run_ids(2)
    world.make_directory(run_directory(first))
    with _root(world) as root:
        assert await _open_and_close(root) == second
    assert world.names(world.store / RUNS) == tuple(sorted((first, second)))
    assert world.names(world.store / run_directory(first)) == ()
    assert world.read(journal_path(second)) == _header(second)


async def test_the_last_draw_may_still_find_a_free_directory(world: World) -> None:
    """Every draw but the last names a taken directory, and the last one is free."""
    *taken, last = _run_ids(NAME_DRAWS)
    for run_id in taken:
        world.make_directory(run_directory(run_id))
    with _root(world) as root:
        assert await _open_and_close(root) == last


async def test_past_its_draws_the_store_is_unusable(world: World) -> None:
    """A source whose every draw is taken is broken, and nothing is written."""
    taken = _run_ids(NAME_DRAWS)
    for run_id in taken:
        world.make_directory(run_directory(run_id))
    with (
        _root(world) as root,
        raises_exactly(
            StoreUnusableError,
            f"no run ID can be drawn: each of the {NAME_DRAWS} IDs drawn names a"
            " directory that exists in the store's runs, as only a broken source"
            " of random bits would draw",
        ),
    ):
        await _open_and_close(root)
    assert world.names(world.store / RUNS) == tuple(sorted(taken))
    for run_id in taken:
        assert world.names(world.store / run_directory(run_id)) == ()


# Links and failures.


async def test_a_link_in_place_of_runs_is_refused(world: World) -> None:
    """The walk never follows it, so its target stays empty."""
    elsewhere = world.store.parent / "elsewhere"
    with _root(world) as root:
        world.make_tree(elsewhere)
        world.plant_link(RUNS, elsewhere)
        with raises_exactly(
            StoreUnusableError,
            "the store's runs is a link, which the store never follows",
        ):
            await _open_and_close(root)
    assert world.names(elsewhere) == ()


async def test_a_link_in_place_of_the_run_s_directory_is_refused(world: World) -> None:
    """A link under the drawn name is refused, not drawn again, and not followed."""
    [run_id] = _run_ids(1)
    elsewhere = world.store.parent / "elsewhere"
    with _root(world) as root:
        world.make_tree(elsewhere)
        world.make_directory(RUNS)
        world.plant_link(run_directory(run_id), elsewhere)
        with raises_exactly(
            StoreUnusableError,
            f"the store's runs/{run_id} is a link, which the store never follows",
        ):
            await _open_and_close(root)
    assert world.names(elsewhere) == ()


async def test_a_file_that_takes_the_journal_s_name_first_is_left_alone(
    memory: MemoryDisk,
) -> None:
    """A file planted in the new directory before the journal is made is refused."""
    [run_id] = _run_ids(1)
    planted = Path("/home/ada/store") / journal_path(run_id)
    with _scripted(memory) as (disk, root):
        disk.on(
            Step.CREATE_FILE,
            Run(lambda: memory.plant_file(planted, b"planted")),
            match=JOURNAL_NAME,
        )
        with raises_exactly(
            StoreUnusableError,
            f"the store's runs/{run_id}/run.jsonl cannot be created (EEXIST), though"
            " its run's directory was just made",
        ):
            await _open_and_close(root)
    assert memory.read_file(planted) == b"planted"


async def test_a_journal_that_cannot_be_created_is_refused(memory: MemoryDisk) -> None:
    """The system's refusal is named, and no descriptor stays open."""
    [run_id] = _run_ids(1)
    with _scripted(memory) as (disk, root):
        disk.on(Step.CREATE_FILE, Fail(errno.EACCES), match=JOURNAL_NAME)
        with raises_exactly(
            StoreUnusableError,
            f"the store's runs/{run_id}/run.jsonl cannot be created (EACCES)",
        ):
            await _open_and_close(root)


async def test_a_journal_whose_mode_cannot_be_set_is_removed(
    memory: MemoryDisk,
) -> None:
    """No other process knows a new run's directory, so its journal goes too."""
    [run_id] = _run_ids(1)
    with _scripted(memory) as (disk, root):
        disk.on(Step.SET_MODE, Fail(errno.EIO), match=JOURNAL_NAME)
        with raises_exactly(
            IoFailedError,
            f"the store's runs/{run_id}/run.jsonl cannot be given its mode (EIO)",
        ):
            await _open_and_close(root)
    assert memory.names(Path("/home/ada/store") / run_directory(run_id)) == ()


@pytest.mark.parametrize(
    ("number", "error", "reason"),
    [
        (errno.ENOSPC, NoSpaceError, ": the disk has no room (ENOSPC)"),
        (errno.EDQUOT, NoSpaceError, ": the disk has no room (EDQUOT)"),
        (errno.EIO, IoFailedError, " (EIO)"),
    ],
)
async def test_a_first_line_that_cannot_be_written_fails_the_open(
    memory: MemoryDisk,
    number: int,
    error: type[NoSpaceError | IoFailedError],
    reason: str,
) -> None:
    """The error is raised as it is, before the run starts, and the file is closed."""
    [run_id] = _run_ids(1)
    with _scripted(memory) as (disk, root):
        disk.on(Step.WRITE, Fail(number), match=JOURNAL_NAME)
        with raises_exactly(
            error, f"the store's runs/{run_id}/run.jsonl cannot be written{reason}"
        ):
            await _open_and_close(root)


async def test_a_taken_directory_that_cannot_be_closed_fails_the_open(
    memory: MemoryDisk,
) -> None:
    """No other ID is drawn, and the descriptor of `runs/` is closed too."""
    first, _ = _run_ids(2)
    memory.make_tree(Path("/home/ada/store") / run_directory(first))
    with _scripted(memory) as (disk, root):
        disk.on(Step.CLOSE, Fail(errno.EIO), match=first, after=True)
        with raises_exactly(
            IoFailedError, f"the store's runs/{first} cannot be closed (EIO)"
        ):
            await _open_and_close(root)
    assert memory.names(Path("/home/ada/store") / RUNS) == (first,)


@pytest.mark.parametrize(
    ("number", "error", "message"),
    [
        (
            errno.EACCES,
            StoreUnusableError,
            "the store's runs cannot be created (EACCES)",
        ),
        (
            errno.ENOSPC,
            NoSpaceError,
            "the store's runs cannot be created: the disk has no room (ENOSPC)",
        ),
    ],
)
async def test_a_failure_to_make_the_run_s_directory_fails_the_open(
    memory: MemoryDisk,
    number: int,
    error: type[StoreUnusableError | NoSpaceError],
    message: str,
) -> None:
    """The walk's own error is raised as it is."""
    with _scripted(memory) as (disk, root):
        disk.on(Step.MAKE_DIRECTORY, Fail(number))
        with raises_exactly(error, message):
            await _open_and_close(root)


# What the caller passes.


@pytest.mark.parametrize(
    "bound", [0, -1, untyped(value=True), untyped(1.5), untyped("9")]
)
async def test_the_stream_holds_a_whole_number_of_events(
    world: World, bound: int
) -> None:
    """A bound that is not a whole number of one or more is misuse, found first."""
    with (
        _root(world) as root,
        raises_exactly(InternalError, "a journal's stream holds one event or more"),
    ):
        async with open_journal(
            root, clock=FakeClock(wall=WALL), source=_source(), bound=bound
        ):
            pass
    assert world.lstat(RUNS) is None


@pytest.mark.parametrize("grace", [0, -1.0, float("inf"), float("nan"), untyped("5")])
async def test_the_close_s_time_is_a_positive_number(
    world: World, grace: float
) -> None:
    """A time that is not a positive, finite number is misuse, found first."""
    with (
        _root(world) as root,
        raises_exactly(
            InternalError, "close_grace must be a positive, finite number of seconds"
        ),
    ):
        async with open_journal(
            root, clock=FakeClock(wall=WALL), source=_source(), close_grace=grace
        ):
            pass
    assert world.lstat(RUNS) is None


def test_the_stream_s_bound_is_the_store_s_number() -> None:
    """A run's writer may fall ten thousand events behind, and no more."""
    assert QUEUE_EVENTS == 10_000

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for writing the store's files: temporaries, the four steps, and space.

A file enters the store in four steps: it is written under `tmp/`, made
durable, renamed into place, and made durable in its directory (ADR 0037).
Temporary files are created exclusively, without following a link, under
names drawn from an injected source, with exact modes (ADR 0073); a run
removes its own by name (ADR 0075); and a need above the free space is
refused (ADR 0076). The tests run on the system's disk in a temporary
directory and on the memory disk of `fakes.disk`, and the scripted disk
records the order of the calls and injects the system's failures.
"""

import errno
import hashlib
import os
import random
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import override

import anyio
import pytest
from exact_errors import raises_exactly, untyped

from fakes.disk import (
    Call,
    Fail,
    Hold,
    MemoryDisk,
    Run,
    ScriptedDisk,
    Step,
)
from provsnap._core.errors import InternalError
from provsnap._store.disk import (
    Access,
    Disk,
    FileKind,
    FileStatus,
    OpenedDirectory,
    StoreRoot,
    SystemDisk,
)
from provsnap._store.errors import (
    IoFailedError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.files import (
    CHUNK_SIZE,
    STORE_DIRECTORIES,
    StoreFiles,
    TemporaryFile,
    Unavailable,
)
from provsnap._store.layout import (
    BLOBS,
    CATALOG,
    NAME_DRAWS,
    ROOT,
    RUNS,
    SNAPSHOTS,
    TMP,
    TemporaryKind,
    blob_path,
    snapshot_lock_path,
    temporary_name,
)

SEED = 20261203
CHUNK = 4
DATA = b"0123456789"
WAIT = 60.0
# The bytes of a blob whose two fan-out directories are named apart from
# every other directory of the store, so a script can match each by name.
BLOB = b"fan-out names of their own: 0"


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


DIGEST = _digest(BLOB)
BLOB_PATH = blob_path(DIGEST)
FIRST, SECOND = BLOB_PATH.parent.parent.name, BLOB_PATH.parent.name
assert len({FIRST, SECOND, "blobs", "sha256", "store", "tmp"}) == 6


@dataclass
class World:
    """A disk, a directory of the user's on it, and what a test plants there."""

    disk: Disk
    base: Path
    user: int
    memory: MemoryDisk | None

    @property
    def root(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def make_directories(self, path: PurePosixPath) -> None:
        """Make the root and each directory down to `path`, each with mode 0700."""
        here = self.root
        made = [here]
        for part in path.parts:
            here /= part
            made.append(here)
        if self.memory is not None:
            self.memory.make_tree(here)
            return
        for directory in made:
            directory.mkdir(exist_ok=True)
            directory.chmod(0o700)

    def plant_file(
        self, path: PurePosixPath, data: bytes = b"", mode: int = 0o600
    ) -> None:
        """Put a regular file below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_file(self.root / path, data, mode=mode)
            return
        (self.root / path).write_bytes(data)
        (self.root / path).chmod(mode)

    def plant_link(self, path: PurePosixPath, target: Path) -> None:
        """Put a symbolic link below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_link(self.root / path, str(target))
            return
        (self.root / path).symlink_to(target)

    def plant_fifo(self, path: PurePosixPath) -> None:
        """Put a FIFO below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_fifo(self.root / path)
            return
        os.mkfifo(self.root / path)

    def plant_outside(self, name: str, data: bytes | None = None) -> Path:
        """Put a file or a directory beside the root, for a planted link to point to."""
        path = self.base / name
        if self.memory is not None:
            if data is None:
                self.memory.make_tree(path)
            else:
                self.memory.plant_file(path, data)
        elif data is None:
            path.mkdir()
        else:
            path.write_bytes(data)
        return path

    def read(self, path: Path) -> bytes:
        """Read a file's bytes by its absolute path."""
        if self.memory is not None:
            return self.memory.read_file(path)
        return path.read_bytes()

    def lstat(self, path: Path) -> FileStatus | None:
        """Say what an entry is by its absolute path, without following a link."""
        if self.memory is not None:
            return self.memory.lstat(path)
        try:
            return FileStatus.of(path.lstat())
        except FileNotFoundError:
            return None

    def names(self, path: Path) -> tuple[str, ...]:
        """List a directory by its absolute path, sorted."""
        if self.memory is not None:
            return self.memory.names(path)
        return tuple(sorted(entry.name for entry in path.iterdir()))

    def chmod(self, path: Path, mode: int) -> None:
        """Set an entry's mode exactly, by its absolute path."""
        if self.memory is not None:
            self.memory.chmod(path, mode)
        else:
            path.chmod(mode)

    def set_umask(self, mask: int) -> None:
        """Set the umask that new entries get."""
        if self.memory is not None:
            self.memory.umask = mask
        else:
            os.umask(mask)

    def mode(self, path: PurePosixPath) -> int:
        """The mode of an entry below the root."""
        status = self.lstat(self.root / path)
        assert status is not None
        return status.mode

    def file(self, path: PurePosixPath) -> tuple[int, int]:
        """The device and inode of an entry below the root."""
        status = self.lstat(self.root / path)
        assert status is not None
        return (status.device, status.inode)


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
            yield World(SystemDisk(), tmp_path, os.geteuid(), None)
        finally:
            os.umask(previous)
        return
    memory = MemoryDisk()
    memory.make_tree("/home/ada")
    yield World(memory, Path("/home/ada"), memory.user, memory)
    assert memory.open_handles == 0


@pytest.fixture
def memory() -> Iterator[MemoryDisk]:
    """A memory disk with `/home/ada` made, for faults that only a fake can script.

    Yields:
        The disk; it must have no descriptor left open after the test.
    """
    disk = MemoryDisk()
    disk.make_tree("/home/ada")
    yield disk
    assert disk.open_handles == 0


def _in_memory(memory: MemoryDisk) -> World:
    return World(memory, Path("/home/ada"), memory.user, memory)


@contextmanager
def _opened(
    world: World,
    disk: Disk | None = None,
    *,
    shared: bool = False,
    chunk_size: int = CHUNK,
) -> Generator[StoreFiles]:
    access = Access(user=world.user, shared=shared)
    root = StoreRoot.open(disk or world.disk, world.root, access)
    try:
        yield StoreFiles(root, _seeded(), chunk_size=chunk_size)
    finally:
        root.close()


def _draws(kind: TemporaryKind, count: int) -> list[str]:
    # The names that a source seeded as the tests' is draws, in order.
    source = _seeded()
    return [temporary_name(kind, source) for _ in range(count)]


def _seeded() -> random.Random:
    return random.Random(SEED)  # noqa: S311 - a seeded source for a test, not a secret


async def _in_thread[T](function: Callable[[], T]) -> T:
    return await anyio.to_thread.run_sync(function)


async def _write(file: TemporaryFile, data: bytes) -> None:
    # The first two of the four steps, as a promotion or an API body makes them.
    await _in_thread(lambda: file.append(data))
    file.make_durable()


def _store(path: PurePosixPath) -> str:
    return f"the store's {path.as_posix()}"


def _link_refused(path: PurePosixPath) -> str:
    return f"{_store(path)} is a link, which the store never follows"


# Temporary files.


@pytest.mark.parametrize("kind", list(TemporaryKind))
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_a_temporary_file_has_its_exact_mode_and_a_drawn_name(
    world: World, kind: TemporaryKind, *, shared: bool, umask: int
) -> None:
    """0600 whatever the umask; a rebuild's new catalog takes the catalog's mode."""
    world.set_umask(umask)
    with _opened(world, shared=shared) as files, files.create_temporary(kind) as file:
        (name,) = _draws(kind, 1)
        assert (file.name, file.path, file.kind) == (name, TMP / name, kind)
        assert not file.durable
        assert file.size() == 0
    common = 0o660 if shared else 0o600
    assert world.mode(TMP / name) == (
        common if kind is TemporaryKind.CATALOG else 0o600
    )
    assert world.mode(TMP) == (0o770 if shared else 0o700)


def test_a_link_at_the_drawn_name_is_never_followed(world: World) -> None:
    """The store draws another name, and the link and its target stay as they were."""
    first, second = _draws(TemporaryKind.PUT, 2)
    victim = world.plant_outside("victim", b"kept")
    world.plant_link(TMP / first, victim)
    with _opened(world) as files, files.create_temporary(TemporaryKind.PUT) as file:
        assert file.name == second
    assert world.read(victim) == b"kept"
    status = world.lstat(world.root / TMP / first)
    assert status is not None
    assert status.kind is FileKind.LINK
    assert world.names(world.root / TMP) == tuple(sorted((first, second)))


@pytest.mark.parametrize("taken", [NAME_DRAWS - 1, NAME_DRAWS])
def test_a_name_is_drawn_at_most_eight_times(world: World, taken: int) -> None:
    """Past the store's number of draws, only a broken source remains."""
    names = _draws(TemporaryKind.SNAPSHOT, NAME_DRAWS)
    for name in names[:taken]:
        world.plant_file(TMP / name)
    with _opened(world) as files:
        if taken < NAME_DRAWS:
            with files.create_temporary(TemporaryKind.SNAPSHOT) as file:
                assert file.name == names[-1]
            return
        with raises_exactly(
            StoreUnusableError,
            "no new temporary file can be made in the store's tmp: each of the"
            f" {NAME_DRAWS} names drawn was taken",
        ):
            files.create_temporary(TemporaryKind.SNAPSHOT)


def test_a_link_in_place_of_tmp_is_refused(world: World) -> None:
    """Nothing is created through it, in the directory it points to."""
    elsewhere = world.plant_outside("elsewhere")
    world.plant_link(TMP, elsewhere)
    with _opened(world) as files:
        with raises_exactly(StoreUnusableError, _link_refused(TMP)):
            files.create_temporary(TemporaryKind.PARTIAL)
        with raises_exactly(StoreUnusableError, _link_refused(TMP)):
            files.free_space()
    assert world.names(elsewhere) == ()


def test_a_temporary_kind_is_a_temporary_kind(world: World) -> None:
    """Misuse by provsnap's own code is a defect."""
    with (
        _opened(world) as files,
        raises_exactly(InternalError, "a temporary file's kind is a TemporaryKind"),
    ):
        files.create_temporary(untyped("partial"))


@pytest.mark.parametrize("size", [0, -1, 1.5, True])
def test_a_chunk_is_one_byte_or_more(world: World, size: int) -> None:
    """Misuse by provsnap's own code is a defect."""
    root = StoreRoot.open(world.disk, world.root, Access(user=world.user))
    try:
        with raises_exactly(
            InternalError, "a chunk is a whole number of bytes, one or more"
        ):
            StoreFiles(root, _seeded(), chunk_size=size)
        files = StoreFiles(root, _seeded())
        assert (files.root, files.chunk_size) == (root, CHUNK_SIZE)
    finally:
        root.close()


@pytest.mark.anyio
async def test_a_temporary_file_appends_reads_back_and_empties(world: World) -> None:
    """Bytes go after those held, come back in chunks, and go at once."""
    with (
        _opened(world) as files,
        files.create_temporary(TemporaryKind.PARTIAL) as file,
    ):
        await _in_thread(lambda: file.append(b"0123456"))
        await _in_thread(lambda: file.append(b""))
        await _in_thread(lambda: file.append(b"789"))
        assert file.size() == 10
        assert await _in_thread(lambda: list(file.read_chunks())) == [
            b"0123",
            b"4567",
            b"89",
        ]
        file.empty()
        assert file.size() == 0
        assert await _in_thread(lambda: list(file.read_chunks())) == []
        await _in_thread(lambda: file.append(b"ab"))
        assert world.read(world.root / file.path) == b"ab"


@pytest.mark.anyio
async def test_append_takes_bytes_only(world: World) -> None:
    """Misuse by provsnap's own code is a defect."""
    with (
        _opened(world) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
        raises_exactly(InternalError, "a temporary file is given bytes to append"),
    ):
        await _in_thread(lambda: file.append(untyped(bytearray(b"x"))))


@pytest.mark.anyio
async def test_append_polls_for_cancellation_between_chunks(memory: MemoryDisk) -> None:
    """A canceled append writes no chunk after the one in progress."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        disk.on(Step.WRITE, hold)

        async def append() -> None:
            await _in_thread(lambda: file.append(DATA))

        async with anyio.create_task_group() as group:
            group.start_soon(append)
            assert await _in_thread(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
        assert file.size() == CHUNK
    assert [call.step for call in disk.calls].count(Step.WRITE) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT])
async def test_a_full_disk_at_a_write_is_store_no_space(
    memory: MemoryDisk, number: int
) -> None:
    """A write fails; nothing has the digest's name; the run's close empties `tmp/`."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            disk.on(Step.WRITE, Fail(number), nth=2, match=file.name)
            with raises_exactly(
                NoSpaceError,
                f"{_store(file.path)} cannot be written: the disk has no room"
                f" ({errno.errorcode[number]})",
            ):
                await _in_thread(lambda: file.append(DATA))
            name = file.name
        files.remove_temporaries([name])
        assert files.blob_size(_digest(DATA)) is None
    assert memory.names(world.root / TMP) == ()


@pytest.mark.anyio
async def test_an_append_after_a_failed_write_goes_on_at_the_end(
    memory: MemoryDisk,
) -> None:
    """The next bytes follow those the file holds, whatever a write left."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        disk.on(Step.WRITE, Fail(errno.EIO), nth=2, match=file.name)
        with raises_exactly(
            IoFailedError, f"{_store(file.path)} cannot be written (EIO)"
        ):
            await _in_thread(lambda: file.append(DATA))
        await _in_thread(lambda: file.append(b"89"))
        assert memory.read_file(world.root / file.path) == b"012389"


def test_a_new_partial_holds_its_lock_until_its_close(world: World) -> None:
    """No other run can take a partial while the run that made it holds it."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            assert files.take_partial(file.name) is Unavailable.HELD
            name = file.name
        taken = files.take_partial(name)
        assert isinstance(taken, TemporaryFile)
        taken.close()
        taken.close()


def test_a_partial_locked_as_it_was_made_is_removed_for_another_name(
    memory: MemoryDisk,
) -> None:
    """A new file whose lock another opener holds goes, and another name is drawn."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.LOCK, Fail(errno.EAGAIN))
    _, second = _draws(TemporaryKind.PARTIAL, 2)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PARTIAL) as file,
    ):
        assert file.name == second
    assert memory.names(world.root / TMP) == (second,)


@pytest.mark.parametrize("removal", [None, errno.EIO])
def test_a_partial_whose_lock_fails_as_it_is_made_is_removed(
    memory: MemoryDisk, removal: int | None
) -> None:
    """The lock's failure goes on, whatever removing the new file meets."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.LOCK, Fail(errno.ENOLCK))
    if removal is not None:
        disk.on(Step.REMOVE, Fail(removal))
    (first,) = _draws(TemporaryKind.PARTIAL, 1)
    with (
        _opened(world, disk) as files,
        raises_exactly(
            IoFailedError, f"{_store(TMP / first)} cannot be locked (ENOLCK)"
        ),
    ):
        files.create_temporary(TemporaryKind.PARTIAL)
    assert memory.names(world.root / TMP) == (() if removal is None else (first,))


@pytest.mark.parametrize("kind", list(TemporaryKind))
def test_a_temporary_whose_mode_cannot_be_set_is_removed(
    world: World, kind: TemporaryKind
) -> None:
    """No other process can know a drawn name, so the new file goes with the failure."""
    disk = ScriptedDisk(world.disk)
    (first,) = _draws(kind, 1)
    with _opened(world, disk) as files:
        disk.on(Step.SET_MODE, Fail(errno.EIO), match=first)
        with raises_exactly(
            IoFailedError, f"{_store(TMP / first)} cannot be given its mode (EIO)"
        ):
            files.create_temporary(kind)
    assert world.names(world.root / TMP) == ()


@pytest.mark.parametrize(
    "kind", [TemporaryKind.PUT, TemporaryKind.SNAPSHOT, TemporaryKind.CATALOG]
)
def test_only_a_partial_holds_a_lock(memory: MemoryDisk, kind: TemporaryKind) -> None:
    """No run looks for a temporary of another kind, and SQLite locks a catalog."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files, files.create_temporary(kind):
        pass
    assert Step.LOCK not in [call.step for call in disk.calls]


# Taking over a partial that an earlier run left.


@pytest.mark.anyio
async def test_a_partial_left_by_an_earlier_run_is_taken_over(world: World) -> None:
    """It is taken with its lock and its bytes, and appended to at its end."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            await _in_thread(lambda: file.append(b"01234"))
            name = file.name
        taken = files.take_partial(name)
        assert isinstance(taken, TemporaryFile)
        with taken:
            assert (taken.name, taken.kind, taken.size()) == (
                name,
                TemporaryKind.PARTIAL,
                5,
            )
            assert files.take_partial(name) is Unavailable.HELD
            await _in_thread(lambda: taken.append(b"56789"))
        assert world.read(world.root / TMP / name) == DATA


@pytest.mark.anyio
async def test_a_read_only_partial_gets_its_mode_back(world: World) -> None:
    """A run killed between the mode and the rename leaves 0444, which is undone."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            await _write(file, b"01234")
            name = file.name
        assert world.mode(TMP / name) == 0o444
        taken = files.take_partial(name)
        assert isinstance(taken, TemporaryFile)
        with taken:
            assert world.mode(TMP / name) == 0o600
            assert not taken.durable
            assert files.take_partial(name) is Unavailable.HELD
            await _in_thread(lambda: taken.append(b"56789"))
    assert world.read(world.root / TMP / name) == DATA


@pytest.mark.anyio
async def test_a_read_only_partial_that_a_run_still_holds_keeps_its_mode(
    world: World,
) -> None:
    """A run about to rename its read-only partial keeps it as it made it."""
    with _opened(world) as files, files.create_temporary(TemporaryKind.PARTIAL) as file:
        await _write(file, b"01234")
        assert files.take_partial(file.name) is Unavailable.HELD
        assert world.mode(file.path) == 0o444


class _LockLikeNfs(MemoryDisk):
    # Refuses an exclusive lock on a descriptor open for reading only, as
    # Linux does on NFS, where `flock` is emulated with byte-range locks.

    def __init__(self) -> None:
        super().__init__()
        self._readers: set[int] = set()

    @override
    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        handle = super().open_file(parent, name, write=write)
        if not write:
            self._readers.add(handle)
        return handle

    @override
    def lock(self, handle: int, *, exclusive: bool) -> None:
        if exclusive and handle in self._readers:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        super().lock(handle, exclusive=exclusive)

    @override
    def close(self, handle: int) -> None:
        self._readers.discard(handle)
        super().close(handle)


@pytest.mark.parametrize("mode", [0o600, 0o444])
def test_a_partial_is_locked_through_a_descriptor_open_for_writing(mode: int) -> None:
    """An exclusive lock needs one on NFS, and a shared lock does not."""
    disk = _LockLikeNfs()
    disk.make_tree("/home/ada")
    world = _in_memory(disk)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"01234", mode)
    with _opened(world) as files:
        taken = files.take_partial(name)
        assert isinstance(taken, TemporaryFile)
        taken.close()
    assert disk.open_handles == 0


def test_a_missing_partial_is_reported_missing(world: World) -> None:
    """Without `tmp/`, or without the file, there is nothing to take."""
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.make_directories(ROOT)
    with _opened(world) as files:
        assert files.take_partial(name) is Unavailable.MISSING
    world.make_directories(TMP)
    with _opened(world) as files:
        assert files.take_partial(name) is Unavailable.MISSING


@pytest.mark.parametrize("mode", [0o600, 0o444])
@pytest.mark.parametrize("shared", [False, True])
def test_a_partial_of_another_user_is_held_and_never_opened(
    memory: MemoryDisk, mode: int, *, shared: bool
) -> None:
    """Another member's partial is not this user's to continue, and stays as it is."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.make_directories(TMP)
    path = world.root / TMP / name
    memory.plant_file(path, b"theirs", mode=mode, owner=memory.user + 1)
    disk = ScriptedDisk(memory)
    with _opened(world, disk, shared=shared) as files:
        assert files.take_partial(name) is Unavailable.HELD
        assert files.remove_temporaries([name]) == (name,)
    assert memory.read_file(path) == b"theirs"
    assert world.mode(TMP / name) == mode
    touched = {Step.OPEN_FILE, Step.SET_MODE, Step.LOCK, Step.REMOVE}
    assert [call for call in disk.calls if call.step in touched] == []


@pytest.mark.parametrize("mode", [0o000, 0o200])
def test_a_partial_that_its_owner_cannot_read_is_held(
    memory: MemoryDisk, mode: int
) -> None:
    """The user cannot open it, so it is left before any open."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"mine", mode)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        assert files.take_partial(name) is Unavailable.HELD
    assert world.mode(TMP / name) == mode
    assert Step.OPEN_FILE not in [call.step for call in disk.calls]


@pytest.mark.anyio
async def test_a_partial_that_its_holder_makes_read_only_meanwhile_is_held(
    world: World,
) -> None:
    """A holder that makes its file 0444 after the lookup keeps it, at its mode."""
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PARTIAL) as file,
    ):
        await _in_thread(lambda: file.append(b"01234"))
        disk.on(Step.STATUS_AT, Run(file.make_durable), match=file.name, after=True)
        assert files.take_partial(file.name) is Unavailable.HELD
        assert world.mode(file.path) == 0o444


@pytest.mark.anyio
async def test_a_partial_that_its_holder_promotes_meanwhile_is_missing(
    world: World,
) -> None:
    """A file renamed into place after the lookup is no longer there to take."""
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PARTIAL) as file,
    ):
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            disk.on(
                Step.STATUS_AT,
                Run(lambda: file.place(destination)),
                match=file.name,
                after=True,
            )
            assert files.take_partial(file.name) is Unavailable.MISSING
    assert world.read(world.root / BLOB_PATH) == BLOB


def test_a_partial_that_another_taker_locks_first_is_held(memory: MemoryDisk) -> None:
    """Between the end of the shared lock and the exclusive one, another may win."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"01234")
    rival: list[int] = []

    def take_first() -> None:
        root = memory.open_root(world.root)
        tmp = memory.open_directory(root, TMP.name)
        rival.append(memory.open_file(tmp, name, write=True))
        memory.lock(rival[0], exclusive=True)
        memory.close(tmp)
        memory.close(root)

    disk = ScriptedDisk(memory)
    disk.on(Step.LOCK, Run(take_first), nth=2, match=name)
    with _opened(world, disk) as files:
        assert files.take_partial(name) is Unavailable.HELD
    memory.close(rival[0])


@pytest.mark.anyio
async def test_a_partial_promoted_before_the_shared_lock_is_missing(
    world: World,
) -> None:
    """A holder that promotes its file and lets go after the open keeps its blob."""
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        file = files.create_temporary(TemporaryKind.PARTIAL)
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:

            def promote() -> None:
                file.place(destination)
                file.close()

            disk.on(Step.OPEN_FILE, Run(promote), match=file.name, after=True)
            assert files.take_partial(file.name) is Unavailable.MISSING
        file.close()
    assert world.mode(BLOB_PATH) == 0o444
    assert world.read(world.root / BLOB_PATH) == BLOB


@pytest.mark.anyio
async def test_a_partial_promoted_before_the_exclusive_lock_is_missing(
    world: World,
) -> None:
    """A taker that downloads, promotes, and lets go in that gap keeps its blob."""
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            await _in_thread(lambda: file.append(b"0123"))
            name = file.name
        with files.open_destination(BLOB_PATH) as destination:

            def download_and_promote() -> None:
                rival = files.take_partial(name)
                assert isinstance(rival, TemporaryFile)
                with rival:
                    rival.empty()
                    rival.append(BLOB)
                    rival.make_durable()
                    rival.place(destination)

            disk.on(Step.LOCK, Run(download_and_promote), nth=2, match=name)
            taken = await _in_thread(lambda: files.take_partial(name))
            assert taken is Unavailable.MISSING
    assert world.mode(BLOB_PATH) == 0o444
    assert world.read(world.root / BLOB_PATH) == BLOB
    assert world.names(world.root / TMP) == ()


def test_a_partial_is_opened_for_writing_under_its_shared_lock(world: World) -> None:
    """A rival takeover at that open is held, so none can make the file read-only."""
    rivals: list[TemporaryFile | Unavailable] = []
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            name = file.name
        disk.on(
            Step.OPEN_FILE,
            Run(lambda: rivals.append(files.take_partial(name))),
            nth=2,
            match=name,
        )
        taken = files.take_partial(name)
        for rival in rivals:
            if isinstance(rival, TemporaryFile):
                rival.close()
        if isinstance(taken, TemporaryFile):
            taken.close()
    assert rivals == [Unavailable.HELD]
    assert isinstance(taken, TemporaryFile)


def test_a_link_at_a_partial_s_name_is_refused(world: World) -> None:
    """The link is never followed, and its target stays as it was."""
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    victim = world.plant_outside("victim", b"kept")
    world.plant_link(TMP / name, victim)
    with (
        _opened(world) as files,
        raises_exactly(StoreUnusableError, _link_refused(TMP / name)),
    ):
        files.take_partial(name)
    assert world.read(victim) == b"kept"


@pytest.mark.parametrize("nth", [1, 2])
def test_a_partial_replaced_while_it_is_taken_over_is_refused(
    memory: MemoryDisk, nth: int
) -> None:
    """Each open, for reading and then for writing, must find the file found."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"first")
    disk = ScriptedDisk(memory)
    disk.on(
        Step.OPEN_FILE,
        Run(lambda: memory.plant_file(world.root / TMP / name, b"other")),
        nth=nth,
        match=name,
    )
    with (
        _opened(world, disk) as files,
        raises_exactly(
            StoreUnusableError,
            f"{_store(TMP / name)} was replaced while it was taken over",
        ),
    ):
        files.take_partial(name)


@pytest.mark.parametrize("mode", [0o600, 0o444])
@pytest.mark.parametrize("nth", [1, 2])
def test_a_partial_gone_while_it_is_taken_over_is_missing(
    memory: MemoryDisk, mode: int, nth: int
) -> None:
    """A file that goes before either open is no longer there to take."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"first", mode)
    disk = ScriptedDisk(memory)
    disk.on(
        Step.OPEN_FILE,
        Run(lambda: memory.remove_entry(world.root / TMP / name)),
        nth=nth,
        match=name,
    )
    with _opened(world, disk) as files:
        assert files.take_partial(name) is Unavailable.MISSING


@pytest.mark.parametrize(
    ("name", "message"),
    [
        (
            _draws(TemporaryKind.PUT, 1)[0],
            "only a partial download's file is taken over",
        ),
        (
            "partial-../../catalog.sqlite",
            "a temporary file's name must be a kind and 32 hexadecimal digits",
        ),
        (
            untyped(None),
            "a temporary file's name must be a kind and 32 hexadecimal digits",
        ),
    ],
)
def test_only_a_partial_is_taken_over(world: World, name: str, message: str) -> None:
    """Misuse by provsnap's own code is a defect."""
    with _opened(world) as files, raises_exactly(InternalError, message):
        files.take_partial(name)


# Removing a run's temporaries.


def test_a_run_s_temporaries_are_removed_by_name(world: World) -> None:
    """Only the names given go, a missing one is passed over, and a link goes alone."""
    victim = world.plant_outside("victim", b"kept")
    linked, missing = _draws(TemporaryKind.SNAPSHOT, 2)
    linked_partial, missing_partial = (f"partial-{digit * 32}" for digit in "ab")
    world.plant_link(TMP / linked, victim)
    world.plant_link(TMP / linked_partial, victim)
    with _opened(world) as files:
        with (
            files.create_temporary(TemporaryKind.PARTIAL) as partial,
            files.create_temporary(TemporaryKind.PUT) as put,
            files.create_temporary(TemporaryKind.CATALOG) as other,
        ):
            names = [partial.name, put.name, linked, missing]
            names += [linked_partial, missing_partial]
            kept = other.name
        assert files.remove_temporaries(names) == ()
        assert files.remove_temporaries([]) == ()
    assert world.names(world.root / TMP) == (kept,)
    assert world.read(victim) == b"kept"


def test_a_partial_that_is_held_is_left_and_named(world: World) -> None:
    """A partial goes only under its lock, so one that a run holds open stays."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            name = file.name
            assert files.remove_temporaries([name]) == (name,)
        taken = files.take_partial(name)
        assert isinstance(taken, TemporaryFile)
        with taken:
            assert files.remove_temporaries([name]) == (name,)
            assert world.names(world.root / TMP) == (name,)
        assert files.remove_temporaries([name]) == ()
        with files.create_temporary(TemporaryKind.PARTIAL) as own:
            assert own.remove()
    assert world.names(world.root / TMP) == ()


@pytest.mark.anyio
async def test_a_read_only_partial_left_by_a_kill_is_removed(world: World) -> None:
    """A partial left at 0444 is taken, given its mode back, and removed."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PARTIAL) as file:
            await _write(file, b"01234")
            name = file.name
        assert files.remove_temporaries([name]) == ()
    assert world.names(world.root / TMP) == ()


def test_a_partial_gone_before_its_removal_takes_it_is_removed(
    memory: MemoryDisk,
) -> None:
    """A file that goes between the lookup and the open needs no removal."""
    world = _in_memory(memory)
    (name,) = _draws(TemporaryKind.PARTIAL, 1)
    world.plant_file(TMP / name, b"first")
    disk = ScriptedDisk(memory)
    disk.on(
        Step.OPEN_FILE,
        Run(lambda: memory.remove_entry(world.root / TMP / name)),
        match=name,
    )
    with _opened(world, disk) as files:
        assert files.remove_temporaries([name]) == ()
    assert memory.names(world.root / TMP) == ()


def test_removing_from_a_store_without_tmp_removes_nothing(world: World) -> None:
    """A run that made no temporary has none to remove."""
    world.make_directories(ROOT)
    with _opened(world) as files:
        assert files.remove_temporaries(_draws(TemporaryKind.PUT, 1)) == ()
    assert world.names(world.root) == ()


def test_each_name_is_tried_before_a_removal_fails(memory: MemoryDisk) -> None:
    """The first failure is raised once every other name has been tried."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.REMOVE, Fail(errno.EIO))
    disk.on(Step.REMOVE, Fail(errno.EBUSY), nth=2)
    with _opened(world, disk) as files:
        with (
            files.create_temporary(TemporaryKind.PUT) as first,
            files.create_temporary(TemporaryKind.PUT) as second,
            files.create_temporary(TemporaryKind.PUT) as third,
        ):
            names = [first.name, second.name, third.name]
        with raises_exactly(
            IoFailedError, f"{_store(TMP / names[0])} cannot be removed (EIO)"
        ):
            files.remove_temporaries(names)
    assert memory.names(world.root / TMP) == tuple(sorted(names[:2]))


def test_a_name_that_is_no_temporary_s_is_refused_before_any_removal(
    world: World,
) -> None:
    """Misuse by provsnap's own code is a defect, and removes nothing."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PUT) as file:
            name = file.name
        with raises_exactly(
            InternalError,
            "a temporary file's name must be a kind and 32 hexadecimal digits",
        ):
            files.remove_temporaries([name, "../catalog.sqlite"])
    assert world.names(world.root / TMP) == (name,)


# The four steps.


def _syncs(calls: list[Call]) -> list[tuple[int, int] | None]:
    return [call.file for call in calls if call.step is Step.SYNC]


def _after_rename(calls: list[Call]) -> list[Call]:
    (index,) = [i for i, call in enumerate(calls) if call.step is Step.RENAME]
    return calls[index + 1 :]


def _before_rename(calls: list[Call]) -> list[Call]:
    (index,) = [i for i, call in enumerate(calls) if call.step is Step.RENAME]
    return calls[:index]


@pytest.mark.anyio
async def test_a_file_is_made_read_only_and_synced_before_its_rename(
    world: World,
) -> None:
    """The mode, then the sync, each on the file's own inode, then the rename."""
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            file.place(destination)
    blob = world.file(BLOB_PATH)
    before = _before_rename(disk.calls)
    on_blob = [call.step for call in before if call.file == blob]
    assert [step for step in on_blob if step in {Step.SET_MODE, Step.SYNC}] == [
        Step.SET_MODE,
        Step.SET_MODE,
        Step.SYNC,
    ]
    assert Call(Step.RENAME, file.name, BLOB_PATH.name) in disk.calls
    assert Step.SYNC not in [
        call.step for call in _after_rename(disk.calls) if call.file == blob
    ]
    assert world.mode(BLOB_PATH) == 0o444
    assert world.read(world.root / BLOB_PATH) == BLOB
    assert world.names(world.root / TMP) == ()


@pytest.mark.anyio
async def test_the_new_name_is_synced_in_its_directory_after_the_rename(
    world: World,
) -> None:
    """The directory that took the name is synced, by its inode, once it has it."""
    world.make_directories(BLOB_PATH.parent)
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            assert destination.created == ()
            file.place(destination)
    assert _syncs(_after_rename(disk.calls)) == [world.file(BLOB_PATH.parent)]


@pytest.mark.anyio
@pytest.mark.parametrize("existing", ["root", "blobs/sha256", "first fan-out"])
async def test_each_created_directory_is_synced_in_its_parent(
    world: World, existing: str
) -> None:
    """From the blob's directory up to the first that existed, each parent is synced."""
    chain = [BLOBS.parent, BLOBS, BLOB_PATH.parent.parent, BLOB_PATH.parent]
    kept = {"root": 0, "blobs/sha256": 2, "first fan-out": 3}[existing]
    world.make_directories(chain[kept - 1] if kept else ROOT)
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            assert destination.created == tuple(chain[kept:])
            file.place(destination)
    parents = [ROOT, *chain[:-1]][kept:]
    expected = [world.file(BLOB_PATH.parent)] + [
        world.file(parent) for parent in reversed(parents)
    ]
    assert _syncs(_after_rename(disk.calls)) == expected


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("setgid", [False, True])
def test_new_directories_take_the_store_s_mode(
    world: World, *, shared: bool, setgid: bool
) -> None:
    """0700, or 0770 when shared, with a setgid bit kept that the root inherited."""
    if setgid:
        world.chmod(world.base, 0o2770 if shared else 0o2700)
    with _opened(world, shared=shared) as files:
        files.open_destination(BLOB_PATH).close()
    bit = 0o2000 if setgid else 0
    mode = (0o770 if shared else 0o700) | bit
    for path in (ROOT, BLOBS.parent, BLOBS, BLOB_PATH.parent.parent, BLOB_PATH.parent):
        assert world.mode(path) == mode


@pytest.mark.anyio
async def test_a_file_must_be_made_durable_after_its_last_change(world: World) -> None:
    """The rename never names a file that was not synced since it changed."""
    with _opened(world) as files, files.create_temporary(TemporaryKind.PUT) as file:
        message = f"{_store(file.path)} must be made durable before it is placed"
        with files.open_destination(BLOB_PATH) as destination:
            with raises_exactly(InternalError, message):
                file.place(destination)
            await _write(file, BLOB)
            await _in_thread(lambda: file.append(b"more"))
            assert not file.durable
            with raises_exactly(InternalError, message):
                file.place(destination)
            file.make_durable()
            file.empty()
            with raises_exactly(InternalError, message):
                file.place(destination)
        assert world.names(world.root / BLOB_PATH.parent) == ()


@pytest.mark.anyio
async def test_a_file_once_placed_or_removed_is_out_of_tmp(world: World) -> None:
    """It can be neither placed again nor removed, and a removed one is never placed."""
    with _opened(world) as files:
        with files.create_temporary(TemporaryKind.PUT) as file:
            await _write(file, BLOB)
            with files.open_destination(BLOB_PATH) as destination:
                file.place(destination)
                with raises_exactly(
                    InternalError,
                    f"{_store(file.path)} is no longer in tmp, so it cannot be placed",
                ):
                    file.place(destination)
            with raises_exactly(
                InternalError,
                f"{_store(file.path)} was placed, so it is no longer in tmp",
            ):
                file.remove()
            await _no_longer_written(file)
        with files.create_temporary(TemporaryKind.PUT) as file:
            await _write(file, BLOB)
            assert file.remove()
            assert not file.remove()
            with (
                files.open_destination(BLOB_PATH) as destination,
                raises_exactly(
                    InternalError,
                    f"{_store(file.path)} is no longer in tmp, so it cannot be placed",
                ),
            ):
                file.place(destination)
            await _no_longer_written(file)
    assert world.names(world.root / TMP) == ()
    assert world.read(world.root / BLOB_PATH) == BLOB


async def _no_longer_written(file: TemporaryFile) -> None:
    # A file out of `tmp/` takes no more bytes and loses none.
    gone = f"{_store(file.path)} is no longer in tmp, so it cannot be"
    with raises_exactly(InternalError, f"{gone} written"):
        await _in_thread(lambda: file.append(b"more"))
    with raises_exactly(InternalError, f"{gone} emptied"):
        file.empty()


@pytest.mark.parametrize("kind", list(TemporaryKind))
@pytest.mark.parametrize("shared", [False, True])
def test_a_file_s_kind_sets_the_mode_it_is_made_durable_with(
    world: World, kind: TemporaryKind, *, shared: bool
) -> None:
    """Each kind becomes read-only but a rebuild's catalog, which keeps its mode."""
    with _opened(world, shared=shared) as files, files.create_temporary(kind) as file:
        file.make_durable()
        assert file.durable
    common = 0o660 if shared else 0o600
    expected = common if kind is TemporaryKind.CATALOG else 0o444
    assert world.mode(TMP / file.name) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("plant", ["link", "directory", "fifo"])
async def test_what_is_no_regular_file_under_the_name_is_never_replaced(
    world: World, plant: str
) -> None:
    """A link, a directory, or a FIFO is refused, left, and the file stays in `tmp/`."""
    victim = world.plant_outside("victim", BLOB)
    if plant == "link":
        world.plant_link(BLOB_PATH, victim)
        message = _link_refused(BLOB_PATH)
    elif plant == "directory":
        world.make_directories(BLOB_PATH)
        message = f"{_store(BLOB_PATH)} is not a regular file"
    else:
        world.plant_fifo(BLOB_PATH)
        message = f"{_store(BLOB_PATH)} is not a regular file"
    with _opened(world) as files, files.create_temporary(TemporaryKind.PUT) as file:
        await _write(file, b"other bytes")
        with files.open_destination(BLOB_PATH) as destination:
            with raises_exactly(StoreUnusableError, message):
                destination.existing()
            with raises_exactly(StoreUnusableError, message):
                file.place(destination)
        assert world.names(world.root / TMP) == (file.name,)
    assert world.read(victim) == BLOB
    status = world.lstat(world.root / BLOB_PATH)
    assert status is not None
    assert status.kind is not FileKind.REGULAR


@pytest.mark.anyio
async def test_a_regular_file_under_the_name_is_replaced(world: World) -> None:
    """A read-only file that failed its check gives way to the verified one."""
    world.plant_file(BLOB_PATH, b"damaged bytes", 0o444)
    with _opened(world) as files, files.create_temporary(TemporaryKind.PARTIAL) as file:
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            existing = destination.existing()
            assert existing is not None
            assert (existing.kind, existing.size) == (FileKind.REGULAR, 13)
            file.place(destination)
            replaced = destination.existing()
            assert replaced is not None
            assert replaced.size == len(BLOB)
    assert world.read(world.root / BLOB_PATH) == BLOB
    assert world.mode(BLOB_PATH) == 0o444


def test_nothing_under_the_name_is_no_existing_file(world: World) -> None:
    """A destination whose name is free says so."""
    with _opened(world) as files, files.open_destination(BLOB_PATH) as destination:
        assert destination.target == BLOB_PATH
        assert destination.existing() is None


@pytest.mark.parametrize("level", ["blobs", "blobs/sha256", "fan-out"])
def test_a_link_in_place_of_a_directory_on_the_way_is_refused(
    world: World, level: str
) -> None:
    """Nothing is created through a link at `blobs/` or below it."""
    path = BLOB_PATH.parent.parent if level == "fan-out" else PurePosixPath(level)
    elsewhere = world.plant_outside("elsewhere")
    world.plant_link(path, elsewhere)
    with (
        _opened(world) as files,
        raises_exactly(StoreUnusableError, _link_refused(path)),
    ):
        files.open_destination(BLOB_PATH)
    assert world.names(elsewhere) == ()


@pytest.mark.parametrize(
    "target",
    [
        ROOT,
        PurePosixPath("/etc/passwd"),
        PurePosixPath("blobs/../../x"),
        untyped("blobs/x"),
        untyped(Path("blobs/x")),
    ],
)
def test_a_destination_lies_below_the_root(world: World, target: PurePosixPath) -> None:
    """Misuse by provsnap's own code is a defect."""
    with (
        _opened(world) as files,
        raises_exactly(
            InternalError, "a path below the store's root is relative, with no '..'"
        ),
    ):
        files.open_destination(target)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("number", "error", "reason"),
    [
        (errno.EXDEV, IoFailedError, " (EXDEV)"),
        (errno.ENOSPC, NoSpaceError, ": the disk has no room (ENOSPC)"),
        (errno.EDQUOT, NoSpaceError, ": the disk has no room (EDQUOT)"),
    ],
)
async def test_a_rename_that_fails_leaves_the_file_in_tmp(
    memory: MemoryDisk,
    number: int,
    error: type[IoFailedError | NoSpaceError],
    reason: str,
) -> None:
    """Before the rename, nothing new has the digest's name."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.RENAME, Fail(number))
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with files.open_destination(BLOB_PATH) as destination:
            with raises_exactly(
                error,
                f"{_store(file.path)} cannot be renamed to"
                f" {BLOB_PATH.as_posix()}{reason}",
            ):
                file.place(destination)
            assert destination.existing() is None
        assert memory.names(world.root / TMP) == (file.name,)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "path"),
    [(SECOND, BLOB_PATH.parent), (FIRST, BLOB_PATH.parent.parent)],
)
async def test_a_sync_that_fails_after_the_rename_leaves_the_whole_file(
    memory: MemoryDisk, name: str, path: PurePosixPath
) -> None:
    """After the rename, the name holds the complete file, synced."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.SYNC, Fail(errno.EIO), match=name)
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with (
            files.open_destination(BLOB_PATH) as destination,
            raises_exactly(IoFailedError, f"{_store(path)} cannot be synced (EIO)"),
        ):
            file.place(destination)
    assert memory.read_file(world.root / BLOB_PATH) == BLOB


@pytest.mark.anyio
async def test_a_parent_removed_before_its_sync_is_refused(memory: MemoryDisk) -> None:
    """The chain of syncs needs every directory it created to be there still."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(
        Step.RENAME,
        Run(lambda: memory.remove_entry(world.root / BLOB_PATH.parent.parent)),
        after=True,
    )
    with (
        _opened(world, disk) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
    ):
        await _write(file, BLOB)
        with (
            files.open_destination(BLOB_PATH) as destination,
            raises_exactly(
                StoreUnusableError,
                f"{_store(BLOB_PATH.parent.parent)} was removed before it was synced",
            ),
        ):
            file.place(destination)


@pytest.mark.anyio
@pytest.mark.parametrize("shared", [False, True])
async def test_a_rebuilt_catalog_takes_the_catalog_s_name_at_the_root(
    world: World, *, shared: bool
) -> None:
    """It keeps the catalog's mode, replaces the old file, and the root is synced."""
    world.plant_file(CATALOG, b"old", 0o660 if shared else 0o600)
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk, shared=shared) as files,
        files.create_temporary(TemporaryKind.CATALOG) as file,
    ):
        await _write(file, b"new")
        with files.open_destination(CATALOG) as destination:
            assert destination.created == ()
            file.place(destination)
        destination.close()
    assert world.read(world.root / CATALOG) == b"new"
    assert world.mode(CATALOG) == (0o660 if shared else 0o600)
    assert _syncs(_after_rename(disk.calls)) == [world.file(ROOT)]


@pytest.mark.anyio
async def test_a_snapshot_s_lock_lands_in_its_own_directory(world: World) -> None:
    """Its directories are made with the store's mode, and the lock is read-only."""
    snapshot = _digest(b"a snapshot")
    target = snapshot_lock_path(snapshot)
    with (
        _opened(world) as files,
        files.create_temporary(TemporaryKind.SNAPSHOT) as file,
    ):
        await _write(file, b"lock")
        with files.open_destination(target) as destination:
            assert destination.created == (SNAPSHOTS, target.parent)
            file.place(destination)
    assert world.mode(target) == 0o444
    assert world.mode(target.parent) == 0o700
    assert world.read(world.root / target) == b"lock"


def test_a_close_that_fails_after_an_error_is_passed_over(memory: MemoryDisk) -> None:
    """A block's own error goes on, whatever closing its file or directory meets."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        file = files.create_temporary(TemporaryKind.PUT)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=file.name, after=True)
        with pytest.raises(LookupError), file:
            raise LookupError
        destination = files.open_destination(BLOB_PATH)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=SECOND, after=True)
        with pytest.raises(LookupError), destination:
            raise LookupError


def test_a_close_that_fails_is_reported(memory: MemoryDisk) -> None:
    """Every descriptor is closed, and the first failure is raised."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        file = files.create_temporary(TemporaryKind.PUT)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=file.name, after=True)
        disk.on(Step.CLOSE, Fail(errno.EBADF), match="tmp", after=True)
        with raises_exactly(
            IoFailedError, f"{_store(file.path)} cannot be closed (EIO)"
        ):
            file.close()
        file.close()
        destination = files.open_destination(BLOB_PATH)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=SECOND, after=True)
        with raises_exactly(
            IoFailedError, f"{_store(BLOB_PATH.parent)} cannot be closed (EIO)"
        ):
            destination.close()
        destination.close()


def test_a_close_that_fails_as_a_walk_ends_is_reported(memory: MemoryDisk) -> None:
    """A method that ends well reports a failure to close a directory it opened."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    disk.on(Step.CLOSE, Fail(errno.EIO), match="tmp", after=True)
    with (
        _opened(world, disk) as files,
        raises_exactly(IoFailedError, f"{_store(TMP)} cannot be closed (EIO)"),
    ):
        files.free_space()
    world.plant_file(BLOB_PATH, BLOB, 0o444)
    disk.on(Step.CLOSE, Fail(errno.EIO), match=SECOND, after=True)
    with (
        _opened(world, disk) as files,
        raises_exactly(
            IoFailedError, f"{_store(BLOB_PATH.parent)} cannot be closed (EIO)"
        ),
    ):
        files.blob_size(DIGEST)


def test_a_file_handed_on_is_closed_when_its_directory_fails_to_close(
    memory: MemoryDisk,
) -> None:
    """The blob that a read opened is closed too, and the failure reported."""
    world = _in_memory(memory)
    world.plant_file(BLOB_PATH, BLOB, 0o444)
    disk = ScriptedDisk(memory)
    disk.on(Step.CLOSE, Fail(errno.EIO), match=SECOND, after=True)
    with (
        _opened(world, disk) as files,
        raises_exactly(
            IoFailedError, f"{_store(BLOB_PATH.parent)} cannot be closed (EIO)"
        ),
    ):
        files.check_blob(DIGEST)
    assert memory.open_handles == 0


# The directories of every store.


def test_every_store_directory_is_made_and_synced_in_its_parent(
    memory: MemoryDisk,
) -> None:
    """A new store gets each directory with its mode, each durable in its parent."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        files.check_directories(create=True)
    for path in STORE_DIRECTORIES:
        assert world.mode(path) == 0o700
    root, blobs = world.file(ROOT), world.file(BLOBS.parent)
    assert _syncs(disk.calls) == [root, blobs, root, root, root]
    again = ScriptedDisk(memory)
    with _opened(world, again) as files:
        files.check_directories(create=True)
    assert _syncs(again.calls) == []


def test_a_check_without_creation_passes_over_what_is_missing(world: World) -> None:
    """It makes nothing, and still refuses a link in place of a directory."""
    world.make_directories(ROOT)
    with _opened(world) as files:
        files.check_directories(create=False)
    assert world.names(world.root) == ()
    world.plant_link(RUNS, world.plant_outside("elsewhere"))
    with (
        _opened(world) as files,
        raises_exactly(StoreUnusableError, _link_refused(RUNS)),
    ):
        files.check_directories(create=False)


def test_a_directory_that_others_can_write_is_refused_in_a_private_store(
    world: World,
) -> None:
    """A private store's directories are the user's alone."""
    world.make_directories(SNAPSHOTS)
    world.chmod(world.root / SNAPSHOTS, 0o777)
    with (
        _opened(world) as files,
        raises_exactly(
            StoreUnusableError,
            "the store's snapshots can be written by users other than its owner, and"
            " the store is not declared shared: its mode is 0777",
        ),
    ):
        files.check_directories(create=True)
    with _opened(world, shared=True) as files:
        files.check_directories(create=True)


# Free space.


def test_free_space_is_measured_in_tmp(memory: MemoryDisk) -> None:
    """The measure is taken on the descriptor of `tmp/` itself."""
    world = _in_memory(memory)
    memory.free = 12_345
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        assert files.free_space() == 12_345
    (measure,) = [call for call in disk.calls if call.step is Step.FREE_SPACE]
    assert measure == Call(Step.FREE_SPACE, "tmp", None, world.file(TMP))


def test_free_space_is_read_from_the_system(world: World) -> None:
    """The system's measure of a real directory is a whole number of bytes."""
    with _opened(world) as files:
        assert files.free_space() >= 0


def test_a_need_above_the_free_space_is_store_no_space(memory: MemoryDisk) -> None:
    """No margin: a need equal to the free space passes, one byte more fails."""
    world = _in_memory(memory)
    with _opened(world, ScriptedDisk(memory, free_space=100)) as files:
        files.require_room(0)
        files.require_room(100)
        with raises_exactly(
            NoSpaceError,
            "the store's tmp has 100 bytes free, fewer than the 101 bytes needed",
        ):
            files.require_room(101)


@pytest.mark.parametrize("need", [-1, 1.0, True, "1"])
def test_a_need_is_a_whole_number_of_bytes(world: World, need: int) -> None:
    """Misuse by provsnap's own code is a defect."""
    with (
        _opened(world) as files,
        raises_exactly(
            InternalError, "a need for space is a whole number of bytes, zero or more"
        ),
    ):
        files.require_room(need)


class _LostRoot(StoreRoot):
    # A root whose walk finds nothing even where it creates, as no real walk does.

    @override
    def directory(self, path: PurePosixPath, *, create: bool) -> OpenedDirectory | None:
        return None


def test_a_walk_that_creates_must_find_its_directory(memory: MemoryDisk) -> None:
    """A walk that creates what is missing and finds nothing is a defect."""
    root = _LostRoot.open(memory, Path("/home/ada/store"), Access(user=memory.user))
    try:
        files = StoreFiles(root, _seeded())
        with raises_exactly(
            InternalError, "the store's tmp was not found by a walk that creates it"
        ):
            files.free_space()
    finally:
        root.close()

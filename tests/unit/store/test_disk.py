# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the store's disk seam, `provsnap._store.disk`, and for its fakes.

Most tests run twice, against the system's own calls on a temporary
directory and against the in-memory disk of `fakes.disk`, so that the fake
answers as the system does and the rules hold on both. A test of what only
another user could plant, such as a foreign owner, runs on the memory disk
alone.
"""

import errno
import fcntl
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol, override

import pytest
from exact_errors import raises_exactly, untyped

from fakes.disk import (
    DEVICE,
    FREE_SPACE,
    Call,
    Fail,
    Hold,
    HoldExpiredError,
    MemoryDisk,
    Run,
    ScriptedDisk,
    Step,
    Stop,
    Stopped,
)
from fault.server import environment_with_paths, installs_the_guard
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._store.disk import (
    NO_ROOM,
    PARENT_MODE,
    PRIVATE_FILE_MODE,
    READ_ONLY_MODE,
    Access,
    Disk,
    FileKind,
    FileStatus,
    OpenedDirectory,
    StoreRoot,
    SystemDisk,
    describe,
    error_name,
)
from provsnap._store.errors import (
    IoFailedError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.layout import BLOBS, CATALOG, ROOT, STORE_LOCK, TMP, blob_path

REPOSITORY = Path(__file__).resolve().parents[3]
DIGEST = "sha256:" + "ab" * 2 + "cd" * 30
X = TMP / "x"
Y = TMP / "y"


class World(Protocol):
    """A disk, a directory on it to hold stores, and what a test plants there."""

    @property
    def disk(self) -> Disk:
        """The disk."""
        ...

    @property
    def base(self) -> Path:
        """An existing directory of the user's, to hold stores."""
        ...

    @property
    def user(self) -> int:
        """The user who owns `base`."""
        ...

    def plant_file(self, path: Path, data: bytes = b"", mode: int = 0o600) -> None:
        """Put a regular file with an exact mode at a path."""
        ...

    def plant_link(self, path: Path, target: str) -> None:
        """Put a symbolic link at a path."""
        ...

    def plant_fifo(self, path: Path) -> None:
        """Put a FIFO at a path."""
        ...

    def make_directory(self, path: Path, mode: int = 0o700) -> None:
        """Make a directory with an exact mode."""
        ...

    def chmod(self, path: Path, mode: int) -> None:
        """Set an entry's mode exactly."""
        ...

    def lstat(self, path: Path) -> FileStatus | None:
        """Say what an entry is, without following a link."""
        ...

    def read(self, path: Path) -> bytes:
        """Read a file's bytes."""
        ...

    def names(self, path: Path) -> tuple[str, ...]:
        """List a directory, sorted."""
        ...

    def set_umask(self, mask: int) -> None:
        """Set the umask that new entries get."""
        ...


@dataclass
class _SystemWorld:
    disk: Disk
    base: Path
    user: int

    def plant_file(self, path: Path, data: bytes = b"", mode: int = 0o600) -> None:
        path.write_bytes(data)
        path.chmod(mode)

    def plant_link(self, path: Path, target: str) -> None:
        path.symlink_to(target)

    def plant_fifo(self, path: Path) -> None:
        os.mkfifo(path)

    def make_directory(self, path: Path, mode: int = 0o700) -> None:
        path.mkdir()
        path.chmod(mode)

    def chmod(self, path: Path, mode: int) -> None:
        path.chmod(mode)

    def lstat(self, path: Path) -> FileStatus | None:
        try:
            return FileStatus.of(path.lstat())
        except FileNotFoundError:
            return None

    def read(self, path: Path) -> bytes:
        return path.read_bytes()

    def names(self, path: Path) -> tuple[str, ...]:
        return tuple(sorted(entry.name for entry in path.iterdir()))

    def set_umask(self, mask: int) -> None:
        os.umask(mask)


@dataclass
class _MemoryWorld:
    disk: MemoryDisk
    base: Path
    user: int

    def plant_file(self, path: Path, data: bytes = b"", mode: int = 0o600) -> None:
        self.disk.plant_file(path, data, mode=mode)

    def plant_link(self, path: Path, target: str) -> None:
        self.disk.plant_link(path, target)

    def plant_fifo(self, path: Path) -> None:
        self.disk.plant_fifo(path)

    def make_directory(self, path: Path, mode: int = 0o700) -> None:
        self.disk.make_tree(path, mode=mode)

    def chmod(self, path: Path, mode: int) -> None:
        self.disk.chmod(path, mode)

    def lstat(self, path: Path) -> FileStatus | None:
        return self.disk.lstat(path)

    def read(self, path: Path) -> bytes:
        return self.disk.read_file(path)

    def names(self, path: Path) -> tuple[str, ...]:
        return self.disk.names(path)

    def set_umask(self, mask: int) -> None:
        self.disk.umask = mask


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
            yield _SystemWorld(SystemDisk(), tmp_path, os.geteuid())
        finally:
            os.umask(previous)
        return
    disk = MemoryDisk()
    base = Path("/home/ada")
    disk.make_tree(base)
    yield _MemoryWorld(disk, base, disk.user)
    assert disk.open_handles == 0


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
def _opened(
    world: World,
    *,
    shared: bool = False,
    disk: Disk | None = None,
    user: int | None = None,
) -> Generator[StoreRoot]:
    access = Access(user=world.user if user is None else user, shared=shared)
    store = StoreRoot.open(disk or world.disk, world.base / "store", access)
    try:
        yield store
    finally:
        store.close()


@contextmanager
def _directory(store: StoreRoot, path: PurePosixPath) -> Generator[int]:
    opened = store.directory(path, create=True)
    assert opened is not None
    try:
        yield opened.handle
    finally:
        store.close_handle(opened.handle, path)


@contextmanager
def _file(store: StoreRoot, parent: int, path: PurePosixPath) -> Generator[int]:
    handle = store.create_file(parent, path, PRIVATE_FILE_MODE)
    assert handle is not None
    try:
        yield handle
    finally:
        store.close_handle(handle, path)


def _mode(world: World, path: Path) -> int:
    status = world.lstat(path)
    assert status is not None
    return status.mode


# The root.


def test_a_missing_root_is_created_with_its_parents(world: World) -> None:
    """Each missing directory above the root gets 0700, and the root its exact mode."""
    world.set_umask(0o077)
    root = world.base / "a" / "b" / "store"
    StoreRoot.open(world.disk, root, Access(user=world.user, shared=True)).close()
    assert _mode(world, world.base / "a") == PARENT_MODE
    assert _mode(world, world.base / "a" / "b") == PARENT_MODE
    assert _mode(world, root) == 0o770


def test_the_root_is_created_with_the_private_mode(world: World) -> None:
    """A private store's new root is 0700 whatever the umask."""
    world.set_umask(0)
    with _opened(world) as store:
        assert store.access == Access(user=world.user)
        assert store.disk is world.disk
        status = store.status(store.handle, ROOT)
        assert status == world.lstat(world.base / "store")
    assert _mode(world, world.base / "store") == 0o700


def test_an_existing_root_keeps_its_mode(world: World) -> None:
    """The store never changes a root that it did not create."""
    world.make_directory(world.base / "store", 0o750)
    with _opened(world):
        pass
    assert _mode(world, world.base / "store") == 0o750


@pytest.mark.parametrize("mode", [0o777, 0o770, 0o702])
def test_a_root_that_others_can_write_is_refused_unless_shared(
    world: World, mode: int
) -> None:
    """A private store refuses a root with a group or other write bit."""
    world.make_directory(world.base / "store", mode)
    with raises_exactly(
        StoreUnusableError,
        "the store's root can be written by users other than its owner, and the"
        f" store is not declared shared: its mode is {mode:04o}",
    ):
        StoreRoot.open(world.disk, world.base / "store", Access(user=world.user))
    with _opened(world, shared=True):
        pass


def test_a_root_of_another_user_is_refused_unless_shared(world: World) -> None:
    """The store is given its user, so a test fakes a foreign owner through it."""
    other = world.user + 1
    with raises_exactly(
        StoreUnusableError,
        f"the store's root is not the user's own: it belongs to user {world.user},"
        f" and provsnap runs as user {other}",
    ):
        StoreRoot.open(world.disk, world.base / "store", Access(user=other))
    with _opened(world, shared=True, user=other):
        pass


def test_a_root_that_is_a_file_is_refused(world: World) -> None:
    """A root path that names a file cannot be opened as a directory."""
    world.plant_file(world.base / "store")
    with raises_exactly(
        StoreUnusableError, "the store's root cannot be opened (ENOTDIR)"
    ):
        StoreRoot.open(world.disk, world.base / "store", Access(user=world.user))


def test_a_root_below_a_file_cannot_be_created(world: World) -> None:
    """A missing root whose parent is a file cannot be made."""
    world.plant_file(world.base / "file")
    with raises_exactly(
        StoreUnusableError, "the store's root cannot be opened (ENOTDIR)"
    ):
        StoreRoot.open(world.disk, world.base / "file" / "store", Access(user=1))


def test_a_root_that_is_a_dangling_link_is_refused(world: World) -> None:
    """A root that links to a missing directory is named so, and nothing is made."""
    world.plant_link(world.base / "store", str(world.base / "unmounted" / "scratch"))
    with raises_exactly(
        StoreUnusableError,
        "the store's root cannot be opened (ENOENT): its path exists and leads to"
        " nothing, as a link to a missing directory does",
    ):
        StoreRoot.open(world.disk, world.base / "store", Access(user=world.user))
    assert world.lstat(world.base / "unmounted") is None


def test_a_root_reached_through_a_link_is_followed(world: World) -> None:
    """The user's own path may hold links, which are the user's setting."""
    world.make_directory(world.base / "real")
    world.plant_link(world.base / "store", "real")
    with _opened(world) as store, _directory(store, TMP):
        pass
    assert world.names(world.base / "real") == ("tmp",)


@pytest.mark.parametrize(
    "root", [Path("relative"), untyped("/home/ada/store"), untyped(None)]
)
def test_the_root_must_be_an_absolute_path(world: World, root: Path) -> None:
    """Misuse of the seam is a defect, whatever the disk."""
    with raises_exactly(InternalError, "the store's root must be an absolute path"):
        StoreRoot.open(world.disk, root, Access(user=world.user))


def test_a_shared_store_keeps_an_inherited_setgid_bit(world: World) -> None:
    """A new directory keeps the bit it inherited and passes it on."""
    world.chmod(world.base, 0o2770)
    with _opened(world, shared=True) as store, _directory(store, TMP):
        pass
    assert _mode(world, world.base / "store") == 0o2770
    assert _mode(world, world.base / "store" / "tmp") == 0o2770


def test_a_private_store_keeps_an_inherited_setgid_bit(world: World) -> None:
    """The bit is kept in a private store too, with the private mode."""
    world.chmod(world.base, 0o2700)
    with _opened(world) as store, _directory(store, TMP):
        pass
    assert _mode(world, world.base / "store") == 0o2700
    assert _mode(world, world.base / "store" / "tmp") == 0o2700


def test_no_setgid_bit_is_added(world: World) -> None:
    """Without a setgid parent, no new directory gets the bit."""
    with _opened(world, shared=True) as store, _directory(store, TMP):
        pass
    assert _mode(world, world.base / "store" / "tmp") == 0o770


# The walk.


def test_the_walk_creates_each_missing_directory(world: World) -> None:
    """It reports the directories it made, from the one nearest the root."""
    world.set_umask(0o077)
    parent = blob_path(DIGEST).parent
    with _opened(world, shared=True) as store:
        opened = store.directory(parent, create=True)
        assert opened is not None
        assert opened.created == (
            PurePosixPath("blobs"),
            BLOBS,
            BLOBS / "ab",
            BLOBS / "ab" / "ab",
        )
        store.close_handle(opened.handle, parent)
        again = store.directory(parent, create=True)
        assert again is not None
        assert again == OpenedDirectory(again.handle, ())
        store.close_handle(again.handle, parent)
    for depth in range(1, 5):
        directory = world.base / "store" / PurePosixPath(*parent.parts[:depth])
        assert _mode(world, directory) == 0o770


def test_the_walk_without_creation_finds_nothing_missing(world: World) -> None:
    """A missing component ends the walk with `None`, and nothing is made."""
    with _opened(world) as store:
        assert store.directory(BLOBS, create=False) is None
        with _directory(store, PurePosixPath("blobs")):
            pass
        assert store.directory(BLOBS, create=False) is None
    assert world.names(world.base / "store") == ("blobs",)


def test_the_walk_opens_what_exists(world: World) -> None:
    """An existing directory is opened, checked, and not reported as made."""
    with _opened(world) as store:
        with _directory(store, TMP):
            pass
        opened = store.directory(TMP, create=False)
        assert opened is not None
        assert opened.created == ()
        store.close_handle(opened.handle, TMP)


def test_a_link_in_place_of_a_directory_is_refused(world: World) -> None:
    """The walk never follows a link below the root, and leaves its target alone."""
    world.make_directory(world.base / "store")
    world.make_directory(world.base / "elsewhere")
    world.plant_link(world.base / "store" / "blobs", str(world.base / "elsewhere"))
    with _opened(world) as store:
        for create in (True, False):
            with raises_exactly(
                StoreUnusableError,
                "the store's blobs is a link, which the store never follows",
            ):
                store.directory(BLOBS, create=create)
    assert world.names(world.base / "elsewhere") == ()


def test_a_dangling_link_in_place_of_a_directory_is_refused(world: World) -> None:
    """A link whose target is missing is refused, and its target never made."""
    world.make_directory(world.base / "store")
    world.plant_link(world.base / "store" / "tmp", str(world.base / "made"))
    with (
        _opened(world) as store,
        raises_exactly(
            StoreUnusableError,
            "the store's tmp is a link, which the store never follows",
        ),
    ):
        store.directory(TMP, create=True)
    assert world.lstat(world.base / "made") is None


@pytest.mark.parametrize("plant", ["file", "fifo"])
def test_a_directory_that_is_no_directory_is_refused(world: World, plant: str) -> None:
    """A file or a FIFO in a directory's place is refused at once."""
    world.make_directory(world.base / "store")
    path = world.base / "store" / "tmp"
    if plant == "file":
        world.plant_file(path)
    else:
        world.plant_fifo(path)
    with (
        _opened(world) as store,
        raises_exactly(StoreUnusableError, "the store's tmp is not a directory"),
    ):
        store.directory(TMP, create=True)


def test_a_directory_that_others_can_write_is_refused_unless_shared(
    world: World,
) -> None:
    """Every directory that a private store opens is checked like the root."""
    world.make_directory(world.base / "store")
    world.make_directory(world.base / "store" / "blobs", 0o777)
    with (
        _opened(world) as store,
        raises_exactly(
            StoreUnusableError,
            "the store's blobs can be written by users other than its owner, and the"
            " store is not declared shared: its mode is 0777",
        ),
    ):
        store.directory(BLOBS, create=True)
    with _opened(world, shared=True) as store, _directory(store, BLOBS):
        pass


def test_a_directory_of_another_user_is_refused_unless_shared(
    memory: MemoryDisk,
) -> None:
    """A private store refuses a directory below the root that it does not own."""
    memory.make_tree("/home/ada/store/blobs")
    memory.chown("/home/ada/store/blobs", 4242)
    access = Access(user=memory.user)
    store = StoreRoot.open(memory, Path("/home/ada/store"), access)
    with raises_exactly(
        StoreUnusableError,
        "the store's blobs is not the user's own: it belongs to user 4242, and"
        f" provsnap runs as user {memory.user}",
    ):
        store.directory(BLOBS, create=True)
    store.close()
    shared = StoreRoot.open(
        memory, Path("/home/ada/store"), Access(user=1, shared=True)
    )
    opened = shared.directory(BLOBS, create=True)
    assert opened is not None
    shared.close_handle(opened.handle, BLOBS)
    shared.close()


@pytest.mark.parametrize(
    "path",
    [
        ROOT,
        PurePosixPath("/store"),
        PurePosixPath("tmp/../tmp"),
        PurePosixPath(".."),
        untyped("tmp"),
        untyped(Path("tmp")),
    ],
)
def test_a_path_below_the_root_is_relative(world: World, path: PurePosixPath) -> None:
    """The seam takes only the layout's paths, and refuses misuse as a defect."""
    message = "a path below the store's root is relative, with no '..'"
    with _opened(world) as store:
        with raises_exactly(InternalError, message):
            store.directory(path, create=True)
        with raises_exactly(InternalError, message):
            store.open_file(store.handle, path)
        with raises_exactly(InternalError, message):
            store.create_file(store.handle, path, PRIVATE_FILE_MODE)
        with raises_exactly(InternalError, message):
            store.status_at(store.handle, path)
        with raises_exactly(InternalError, message):
            store.remove(store.handle, path)
        with raises_exactly(InternalError, message):
            store.remove_directory(store.handle, path)
        with raises_exactly(InternalError, message):
            store.rename(store.handle, CATALOG, store.handle, path)
        with raises_exactly(InternalError, message):
            store.link(store.handle, path, store.handle, CATALOG)


# Files.


def test_a_missing_file_is_no_file(world: World) -> None:
    """Opening a missing file answers `None`."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        assert store.open_file(tmp, X) is None
        assert store.open_file(tmp, X, write=True) is None
        assert store.status_at(tmp, X) is None


def test_a_file_is_opened_and_read(world: World) -> None:
    """A regular file opens for reading, or for writing too."""
    with _opened(world) as store, _directory(store, TMP):
        world.plant_file(world.base / "store" / "tmp" / "x", b"bytes")
        with _directory(store, TMP) as tmp:
            for write in (False, True):
                handle = store.open_file(tmp, X, write=write)
                assert handle is not None
                assert store.read(handle, X, 3, 1) == b"yte"
                assert store.read(handle, X, 10, 3) == b"es"
                assert store.status(handle, X).size == 5
                store.close_handle(handle, X)


def test_a_link_in_place_of_a_file_is_refused(world: World) -> None:
    """A link is never opened, whether its target exists or not."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        world.plant_file(world.base / "target", b"keep")
        world.plant_link(world.base / "store" / "tmp" / "x", str(world.base / "target"))
        world.plant_link(world.base / "store" / "tmp" / "y", str(world.base / "none"))
        for path in (X, Y):
            for write in (False, True):
                with raises_exactly(
                    StoreUnusableError,
                    f"the store's {path} is a link, which the store never follows",
                ):
                    store.open_file(tmp, path, write=write)
        status = store.status_at(tmp, X)
        assert status is not None
        assert status.kind is FileKind.LINK
        with raises_exactly(
            StoreUnusableError,
            "the store's tmp/x is a link, which the store never follows",
        ):
            store.check_file(status, X)
        with raises_exactly(
            StoreUnusableError,
            "the store's tmp/x is a link, which the store never follows",
        ):
            store.check_directory(status, X)
    assert world.read(world.base / "target") == b"keep"
    assert world.lstat(world.base / "none") is None


@pytest.mark.parametrize("plant", ["directory", "fifo"])
def test_a_file_that_is_no_regular_file_is_refused(world: World, plant: str) -> None:
    """A directory or a FIFO under a file's name is refused, and opening never hangs."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        path = world.base / "store" / "tmp" / "x"
        if plant == "directory":
            world.make_directory(path)
        else:
            world.plant_fifo(path)
        for write in (False, True):
            with raises_exactly(
                StoreUnusableError, "the store's tmp/x is not a regular file"
            ):
                store.open_file(tmp, X, write=write)


def test_an_owned_file_is_checked_in_a_private_store(world: World) -> None:
    """The catalog's file must be the user's own and written by no one else."""
    world.make_directory(world.base / "store")
    world.plant_file(world.base / "store" / "catalog.sqlite", mode=0o666)
    with _opened(world) as store:
        handle = store.open_file(store.handle, CATALOG, write=True)
        assert handle is not None
        store.close_handle(handle, CATALOG)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite can be written by users other than its"
            " owner, and the store is not declared shared: its mode is 0666",
        ):
            store.open_file(store.handle, CATALOG, write=True, owned=True)
    with _opened(world, shared=True) as store:
        handle = store.open_file(store.handle, CATALOG, write=True, owned=True)
        assert handle is not None
        store.close_handle(handle, CATALOG)


def test_an_owned_file_of_another_user_is_refused(memory: MemoryDisk) -> None:
    """A private store refuses a catalog that another user owns."""
    memory.make_tree("/home/ada/store")
    memory.plant_file("/home/ada/store/catalog.sqlite", owner=4242)
    store = StoreRoot.open(memory, Path("/home/ada/store"), Access(user=memory.user))
    with raises_exactly(
        StoreUnusableError,
        "the store's catalog.sqlite is not the user's own: it belongs to user"
        f" 4242, and provsnap runs as user {memory.user}",
    ):
        store.open_file(store.handle, CATALOG, owned=True)
    store.close()


def test_a_new_file_has_its_exact_mode(world: World) -> None:
    """The mode is set with `fchmod`, so the umask narrows nothing."""
    world.set_umask(0o077)
    with _opened(world) as store, _directory(store, TMP) as tmp:
        handle = store.create_file(tmp, X, 0o660)
        assert handle is not None
        store.write(handle, X, b"data", 0)
        store.close_handle(handle, X)
    assert _mode(world, world.base / "store" / "tmp" / "x") == 0o660
    assert world.read(world.base / "store" / "tmp" / "x") == b"data"


def test_a_name_that_exists_is_not_created(world: World) -> None:
    """Exclusive creation answers `None` for a file, a link, or a directory."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        world.plant_file(world.base / "target", b"keep")
        directory = world.base / "store" / "tmp"
        world.plant_file(directory / "file", b"old")
        world.plant_link(directory / "link", str(world.base / "target"))
        world.plant_link(directory / "dangling", str(world.base / "made"))
        world.make_directory(directory / "directory")
        for name in ("file", "link", "dangling", "directory"):
            assert store.create_file(tmp, TMP / name, PRIVATE_FILE_MODE) is None
    assert world.read(world.base / "target") == b"keep"
    assert world.read(world.base / "store" / "tmp" / "file") == b"old"
    assert world.lstat(world.base / "made") is None


# The other calls.


def test_writes_truncates_and_syncs(world: World) -> None:
    """A file is written at offsets, cut, and made durable, as is its directory."""
    with (
        _opened(world) as store,
        _directory(store, TMP) as tmp,
        _file(store, tmp, X) as handle,
    ):
        store.write(handle, X, b"hello", 0)
        store.write(handle, X, b"!", 7)
        assert store.read(handle, X, 10, 0) == b"hello\0\0!"
        store.truncate(handle, X, 4)
        store.sync(handle, X)
        store.sync(tmp, TMP)
        store.sync(store.handle, ROOT)
        store.set_mode(handle, X, READ_ONLY_MODE)
        assert store.status(handle, X).size == 4
        assert store.status(handle, X).mode == READ_ONLY_MODE
    assert world.read(world.base / "store" / "tmp" / "x") == b"hell"


def test_a_rename_replaces_a_read_only_file(world: World) -> None:
    """A rename over a file of mode 0444 in a writable directory replaces it."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        with _file(store, tmp, X) as handle:
            store.write(handle, X, b"new", 0)
        with _file(store, tmp, Y) as handle:
            store.write(handle, Y, b"old", 0)
            store.set_mode(handle, Y, READ_ONLY_MODE)
        store.rename(tmp, X, tmp, Y)
        assert store.status_at(tmp, X) is None
    assert world.names(world.base / "store" / "tmp") == ("y",)
    assert world.read(world.base / "store" / "tmp" / "y") == b"new"


def test_a_hard_link_names_the_same_file(world: World) -> None:
    """A link adds a name, and refuses a name that exists."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        with _file(store, tmp, X) as handle:
            store.write(handle, X, b"journal", 0)
        assert store.link(tmp, X, tmp, Y) is True
        assert store.link(tmp, X, tmp, Y) is False
        first, second = store.status_at(tmp, X), store.status_at(tmp, Y)
        assert first is not None
        assert first == second
        assert first.links == 2
        assert store.remove(tmp, X) is True
        assert store.remove(tmp, X) is False
    assert world.read(world.base / "store" / "tmp" / "y") == b"journal"


def test_directories_are_listed_and_removed(world: World) -> None:
    """Names come sorted; only an empty directory is removed."""
    with _opened(world) as store:
        with _directory(store, TMP) as tmp:
            for name in ("b", "a", "c"):
                with _file(store, tmp, TMP / name):
                    pass
            assert store.entries(tmp, TMP) == ("a", "b", "c")
            assert store.entries(tmp, TMP) == ("a", "b", "c")
        with raises_exactly(
            IoFailedError, "the store's tmp cannot be removed (ENOTEMPTY)"
        ):
            store.remove_directory(store.handle, TMP)
        with _directory(store, PurePosixPath("runs")):
            pass
        assert store.remove_directory(store.handle, PurePosixPath("runs")) is True
        assert store.remove_directory(store.handle, PurePosixPath("runs")) is False
        assert store.entries(store.handle, ROOT) == ("tmp",)


def test_locks_are_shared_or_exclusive(world: World) -> None:
    """Shared holders coexist, exclusive excludes, and a close lets a lock go."""
    with _opened(world) as store:
        handles = []
        for _ in range(3):
            handle = store.open_file(store.handle, CATALOG, write=True)
            if handle is None:
                handle = store.create_file(store.handle, CATALOG, 0o600)
            assert handle is not None
            handles.append(handle)
        first, second, third = handles
        assert store.lock(first, CATALOG, exclusive=False) is True
        assert store.lock(second, CATALOG, exclusive=False) is True
        assert store.lock(third, CATALOG, exclusive=True) is False
        store.unlock(first, CATALOG)
        assert store.lock(third, CATALOG, exclusive=True) is False
        store.close_handle(second, CATALOG)
        assert store.lock(third, CATALOG, exclusive=True) is True
        assert store.lock(first, CATALOG, exclusive=False) is False
        assert store.lock(third, CATALOG, exclusive=False) is True
        assert store.lock(first, CATALOG, exclusive=False) is True
        store.close_handle(first, CATALOG)
        store.close_handle(third, CATALOG)


def test_free_space_is_measured(world: World) -> None:
    """The free space is what the user may still write."""
    with _opened(world) as store:
        assert store.free_space(store.handle, ROOT) > 0
    memory = MemoryDisk(free_space=12)
    memory.make_tree("/s")
    store = StoreRoot.open(memory, Path("/s"), Access(user=memory.user))
    assert store.free_space(store.handle, ROOT) == 12
    store.close()


def test_a_closed_handle_cannot_be_closed_again(world: World) -> None:
    """Closing a descriptor twice is the system's `EBADF`."""
    with _opened(world) as store:
        opened = store.directory(TMP, create=True)
        assert opened is not None
        store.close_handle(opened.handle, TMP)
        with raises_exactly(IoFailedError, "the store's tmp cannot be closed (EBADF)"):
            store.close_handle(opened.handle, TMP)


def test_the_root_has_a_name_for_messages() -> None:
    """The root is never named by its location, which is the user's own."""
    assert describe(ROOT) == "the store's root"
    assert describe(blob_path(DIGEST).parent) == "the store's blobs/sha256/ab/ab"
    assert error_name(OSError(errno.ENOSPC, "x")) == "ENOSPC"
    assert error_name(OSError(0, "x")) == "an unknown error"
    assert error_name(OSError("no number")) == "an unknown error"
    assert {errno.ENOSPC, errno.EDQUOT} == NO_ROOM


def test_the_modes_of_a_private_and_a_shared_store() -> None:
    """The directories, the catalog, and the store lock take the store's modes."""
    assert (Access(user=1).directory_mode, Access(user=1).common_mode) == (
        0o700,
        0o600,
    )
    shared = Access(user=1, shared=True)
    assert (shared.directory_mode, shared.common_mode) == (0o770, 0o660)
    assert (PARENT_MODE, READ_ONLY_MODE, PRIVATE_FILE_MODE) == (0o700, 0o444, 0o600)


def test_a_status_reads_the_system_s_result(tmp_path: Path) -> None:
    """Each kind of entry maps to its kind, with the fields the store reads."""
    (tmp_path / "file").write_bytes(b"abc")
    (tmp_path / "link").symlink_to("file")
    os.mkfifo(tmp_path / "fifo")
    result = (tmp_path / "file").stat()
    status = FileStatus.of(result)
    assert status == FileStatus(
        kind=FileKind.REGULAR,
        mode=stat.S_IMODE(result.st_mode),
        owner=result.st_uid,
        size=3,
        device=result.st_dev,
        inode=result.st_ino,
        modified_ns=result.st_mtime_ns,
        links=1,
    )
    assert FileStatus.of(tmp_path.stat()).kind is FileKind.DIRECTORY
    assert FileStatus.of((tmp_path / "link").lstat()).kind is FileKind.LINK
    assert FileStatus.of((tmp_path / "fifo").stat()).kind is FileKind.OTHER


@pytest.mark.parametrize("command", [None, fcntl.F_GETFD])
def test_a_sync_uses_the_full_sync_where_there_is_one(
    tmp_path: Path, command: int | None
) -> None:
    """With a full-sync command the sync is that `fcntl`; without one, `fsync`.

    No Linux has `F_FULLFSYNC`, so a harmless command stands for it.
    """
    disk = SystemDisk(full_sync=command)
    handle = os.open(tmp_path, os.O_RDONLY)
    try:
        disk.sync(handle)
    finally:
        os.close(handle)
    with pytest.raises(OSError, match=_errno(errno.EBADF)):
        disk.sync(handle)


# Each failure of the system, as the store reports it.


def _errno(number: int) -> str:
    # How `str` writes an `OSError` with that number, whatever the system's
    # language.
    return rf"^\[Errno {number}\] "


type _Operation = Callable[[StoreRoot, int, int], object]


def _operation_cases() -> list[tuple[Step, int, _Operation, type[ProvsnapError], str]]:
    root, tmp_dir, x = "the store's root", "the store's tmp", "the store's tmp/x"
    return [
        (
            Step.OPEN_DIRECTORY,
            errno.EACCES,
            lambda store, _tmp, _x: store.directory(TMP, create=False),
            StoreUnusableError,
            f"{tmp_dir} cannot be opened (EACCES)",
        ),
        (
            Step.MAKE_DIRECTORY,
            errno.EDQUOT,
            lambda store, _tmp, _x: store.directory(BLOBS, create=True),
            NoSpaceError,
            "the store's blobs cannot be created: the disk has no room (EDQUOT)",
        ),
        (
            Step.MAKE_DIRECTORY,
            errno.EACCES,
            lambda store, _tmp, _x: store.directory(BLOBS, create=True),
            StoreUnusableError,
            "the store's blobs cannot be created (EACCES)",
        ),
        (
            Step.OPEN_FILE,
            errno.EACCES,
            lambda store, tmp, _x: store.open_file(tmp, X),
            StoreUnusableError,
            f"{x} cannot be opened (EACCES)",
        ),
        (
            Step.CREATE_FILE,
            errno.ENOSPC,
            lambda store, tmp, _x: store.create_file(tmp, Y, 0o600),
            NoSpaceError,
            "the store's tmp/y cannot be created: the disk has no room (ENOSPC)",
        ),
        (
            Step.CREATE_FILE,
            errno.EROFS,
            lambda store, tmp, _x: store.create_file(tmp, Y, 0o600),
            StoreUnusableError,
            "the store's tmp/y cannot be created (EROFS)",
        ),
        (
            Step.STATUS,
            errno.EIO,
            lambda store, _tmp, handle: store.status(handle, X),
            IoFailedError,
            f"{x} cannot be examined (EIO)",
        ),
        (
            Step.STATUS_AT,
            errno.EACCES,
            lambda store, tmp, _x: store.status_at(tmp, X),
            IoFailedError,
            f"{x} cannot be examined (EACCES)",
        ),
        (
            Step.ENTRIES,
            errno.EIO,
            lambda store, tmp, _x: store.entries(tmp, TMP),
            IoFailedError,
            f"{tmp_dir} cannot be listed (EIO)",
        ),
        (
            Step.READ,
            errno.EIO,
            lambda store, _tmp, handle: store.read(handle, X, 1, 0),
            IoFailedError,
            f"{x} cannot be read (EIO)",
        ),
        (
            Step.WRITE,
            errno.ENOSPC,
            lambda store, _tmp, handle: store.write(handle, X, b"a", 0),
            NoSpaceError,
            f"{x} cannot be written: the disk has no room (ENOSPC)",
        ),
        (
            Step.WRITE,
            errno.EDQUOT,
            lambda store, _tmp, handle: store.write(handle, X, b"a", 0),
            NoSpaceError,
            f"{x} cannot be written: the disk has no room (EDQUOT)",
        ),
        (
            Step.WRITE,
            errno.EIO,
            lambda store, _tmp, handle: store.write(handle, X, b"a", 0),
            IoFailedError,
            f"{x} cannot be written (EIO)",
        ),
        (
            Step.WRITE,
            0,
            lambda store, _tmp, handle: store.write(handle, X, b"a", 0),
            IoFailedError,
            f"{x} cannot be written (an unknown error)",
        ),
        (
            Step.TRUNCATE,
            errno.EFBIG,
            lambda store, _tmp, handle: store.truncate(handle, X, 0),
            IoFailedError,
            f"{x} cannot be truncated (EFBIG)",
        ),
        (
            Step.SET_MODE,
            errno.EPERM,
            lambda store, _tmp, handle: store.set_mode(handle, X, 0o444),
            IoFailedError,
            f"{x} cannot be given its mode (EPERM)",
        ),
        (
            Step.SYNC,
            errno.EIO,
            lambda store, _tmp, handle: store.sync(handle, X),
            IoFailedError,
            f"{x} cannot be synced (EIO)",
        ),
        (
            Step.SYNC,
            errno.ENOSPC,
            lambda store, tmp, _x: store.sync(tmp, TMP),
            NoSpaceError,
            f"{tmp_dir} cannot be synced: the disk has no room (ENOSPC)",
        ),
        (
            Step.RENAME,
            errno.EXDEV,
            lambda store, tmp, _x: store.rename(tmp, X, tmp, Y),
            IoFailedError,
            f"{x} cannot be renamed to tmp/y (EXDEV)",
        ),
        (
            Step.RENAME,
            errno.ENOSPC,
            lambda store, tmp, _x: store.rename(tmp, X, tmp, Y),
            NoSpaceError,
            f"{x} cannot be renamed to tmp/y: the disk has no room (ENOSPC)",
        ),
        (
            Step.LINK,
            errno.EMLINK,
            lambda store, tmp, _x: store.link(tmp, X, tmp, Y),
            IoFailedError,
            f"{x} cannot be linked to tmp/y (EMLINK)",
        ),
        (
            Step.REMOVE,
            errno.EACCES,
            lambda store, tmp, _x: store.remove(tmp, X),
            IoFailedError,
            f"{x} cannot be removed (EACCES)",
        ),
        (
            Step.REMOVE_DIRECTORY,
            errno.EBUSY,
            lambda store, _tmp, _x: store.remove_directory(store.handle, TMP),
            IoFailedError,
            f"{tmp_dir} cannot be removed (EBUSY)",
        ),
        (
            Step.LOCK,
            errno.ENOLCK,
            lambda store, _tmp, handle: store.lock(handle, X, exclusive=True),
            IoFailedError,
            f"{x} cannot be locked (ENOLCK)",
        ),
        (
            Step.UNLOCK,
            errno.EIO,
            lambda store, _tmp, handle: store.unlock(handle, X),
            IoFailedError,
            f"{x} cannot be unlocked (EIO)",
        ),
        (
            Step.FREE_SPACE,
            errno.EIO,
            lambda store, _tmp, _x: store.free_space(store.handle, ROOT),
            IoFailedError,
            f"{root} cannot be measured for free space (EIO)",
        ),
    ]


@pytest.mark.parametrize(
    ("step", "number", "operation", "error", "message"),
    _operation_cases(),
)
def test_each_failure_of_the_system_is_a_store_error(  # noqa: PLR0913 - one case of the table
    world: World,
    *,
    step: Step,
    number: int,
    operation: _Operation,
    error: type[ProvsnapError],
    message: str,
) -> None:
    """The error number decides the store error, and the message names it."""
    disk = ScriptedDisk(world.disk)
    with (
        _opened(world, disk=disk) as store,
        _directory(store, TMP) as tmp,
        _file(store, tmp, X) as handle,
    ):
        disk.on(step, Fail(number), nth=1)
        with raises_exactly(error, message):
            operation(store, tmp, handle)


@pytest.mark.parametrize(
    ("step", "number", "error", "message"),
    [
        (
            Step.OPEN_ROOT,
            errno.EACCES,
            StoreUnusableError,
            "the store's root cannot be opened (EACCES)",
        ),
        (
            Step.MAKE_ROOT_DIRECTORY,
            errno.EACCES,
            StoreUnusableError,
            "the store's root cannot be created (EACCES)",
        ),
        (
            Step.MAKE_ROOT_DIRECTORY,
            errno.ENOSPC,
            NoSpaceError,
            "the store's root cannot be created: the disk has no room (ENOSPC)",
        ),
        (
            Step.STATUS,
            errno.EIO,
            IoFailedError,
            "the store's root cannot be examined (EIO)",
        ),
        (
            Step.SET_MODE,
            errno.EPERM,
            IoFailedError,
            "the store's root cannot be given its mode (EPERM)",
        ),
    ],
)
def test_a_failure_while_the_root_is_opened(
    world: World,
    *,
    step: Step,
    number: int,
    error: type[ProvsnapError],
    message: str,
) -> None:
    """Opening or creating the root fails as the store's error, and leaks nothing."""
    disk = ScriptedDisk(world.disk)
    disk.on(step, Fail(number))
    with raises_exactly(error, message):
        StoreRoot.open(disk, world.base / "a" / "store", Access(user=world.user))


def test_a_root_that_vanishes_as_it_is_made_is_refused(memory: MemoryDisk) -> None:
    """A root removed between its creation and its opening is refused."""
    disk = ScriptedDisk(memory)
    disk.on(
        Step.MAKE_ROOT_DIRECTORY,
        Run(lambda: memory.remove_entry("/home/ada/store")),
        after=True,
    )
    with raises_exactly(
        StoreUnusableError, "the store's root was removed as it was created"
    ):
        StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))


def test_a_root_that_another_process_makes_first_is_taken(memory: MemoryDisk) -> None:
    """A root made by someone else meanwhile is taken as it is, and checked."""
    disk = ScriptedDisk(memory)
    disk.on(
        Step.MAKE_ROOT_DIRECTORY,
        Run(lambda: memory.make_tree("/home/ada/a/store", mode=0o750)),
        match="a",
        after=True,
    )
    store = StoreRoot.open(disk, Path("/home/ada/a/store"), Access(user=memory.user))
    store.close()
    status = memory.lstat("/home/ada/a/store")
    assert status is not None
    assert status.mode == 0o750


def test_a_directory_that_vanishes_as_it_is_made_is_refused(memory: MemoryDisk) -> None:
    """A directory removed between its creation and its opening is refused."""
    disk = ScriptedDisk(memory)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    disk.on(
        Step.MAKE_DIRECTORY,
        Run(lambda: memory.remove_entry("/home/ada/store/tmp")),
        after=True,
    )
    with raises_exactly(
        StoreUnusableError, "the store's tmp was removed as it was created"
    ):
        store.directory(TMP, create=True)
    store.close()


def test_a_directory_that_another_process_makes_first_is_taken(
    memory: MemoryDisk,
) -> None:
    """A directory made meanwhile is opened, checked, and not reported as made."""
    disk = ScriptedDisk(memory)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    disk.on(
        Step.MAKE_DIRECTORY,
        Run(lambda: memory.make_tree("/home/ada/store/tmp", mode=0o750)),
    )
    opened = store.directory(TMP, create=True)
    assert opened is not None
    assert opened.created == ()
    store.close_handle(opened.handle, TMP)
    store.close()
    status = memory.lstat("/home/ada/store/tmp")
    assert status is not None
    assert status.mode == 0o750


@pytest.mark.parametrize(
    ("step", "nth", "after", "message"),
    [
        (Step.STATUS, 3, False, "the store's blobs/sha256 cannot be examined (EIO)"),
        (
            Step.SET_MODE,
            2,
            False,
            "the store's blobs/sha256 cannot be given its mode (EIO)",
        ),
        (Step.CLOSE, 1, True, "the store's blobs cannot be closed (EIO)"),
    ],
)
def test_a_walk_that_fails_midway_closes_what_it_opened(
    memory: MemoryDisk, step: Step, nth: int, *, after: bool, message: str
) -> None:
    """Each descriptor of the walk is closed once, whichever call fails."""
    disk = ScriptedDisk(memory)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    disk.on(step, Fail(errno.EIO), nth=nth, after=after)
    with raises_exactly(IoFailedError, message):
        store.directory(BLOBS, create=True)
    store.close()


def test_a_file_that_fails_its_check_is_closed(memory: MemoryDisk) -> None:
    """A file opened and then refused leaves no descriptor open."""
    disk = ScriptedDisk(memory)
    memory.make_tree("/home/ada/store")
    memory.plant_file("/home/ada/store/catalog.sqlite")
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    disk.on(Step.STATUS, Fail(errno.EIO), nth=1)
    with raises_exactly(
        IoFailedError, "the store's catalog.sqlite cannot be examined (EIO)"
    ):
        store.open_file(store.handle, CATALOG)
    disk.on(Step.SET_MODE, Fail(errno.EIO), nth=1)
    with raises_exactly(
        IoFailedError, "the store's store.lock cannot be given its mode (EIO)"
    ):
        store.create_file(store.handle, STORE_LOCK, 0o600)
    store.close()


def test_a_new_file_whose_mode_cannot_be_set_is_removed(world: World) -> None:
    """The file goes before the failure is raised, so no unknown file stays behind."""
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk=disk) as store, _directory(store, TMP) as tmp:
        disk.on(Step.SET_MODE, Fail(errno.EIO))
        with raises_exactly(
            IoFailedError, "the store's tmp/x cannot be given its mode (EIO)"
        ):
            store.create_file(tmp, X, PRIVATE_FILE_MODE, remove_on_failure=True)
    assert world.names(world.base / "store" / "tmp") == ()
    assert [call.step for call in disk.calls if call.name == X.name] == [
        Step.CREATE_FILE,
        Step.SET_MODE,
        Step.REMOVE,
        Step.CLOSE,
    ]


def test_a_new_file_that_cannot_be_removed_leaves_the_mode_s_failure(
    world: World,
) -> None:
    """A removal that fails too is passed over, and the mode's failure goes on."""
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk=disk) as store, _directory(store, TMP) as tmp:
        disk.on(Step.SET_MODE, Fail(errno.EIO))
        disk.on(Step.REMOVE, Fail(errno.EACCES))
        with raises_exactly(
            IoFailedError, "the store's tmp/x cannot be given its mode (EIO)"
        ):
            store.create_file(tmp, X, PRIVATE_FILE_MODE, remove_on_failure=True)
    assert world.names(world.base / "store" / "tmp") == ("x",)
    assert [call.step for call in disk.calls if call.name == X.name] == [
        Step.CREATE_FILE,
        Step.SET_MODE,
        Step.REMOVE,
        Step.CLOSE,
    ]


def test_a_fixed_name_whose_mode_cannot_be_set_is_left_in_place(world: World) -> None:
    """A file that another process may have opened keeps its name after the failure."""
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk=disk) as store:
        disk.on(Step.SET_MODE, Fail(errno.EIO))
        with raises_exactly(
            IoFailedError, "the store's store.lock cannot be given its mode (EIO)"
        ):
            store.create_file(store.handle, STORE_LOCK, PRIVATE_FILE_MODE)
    assert world.names(world.base / "store") == (STORE_LOCK.name,)
    assert [call.step for call in disk.calls if call.name == STORE_LOCK.name] == [
        Step.CREATE_FILE,
        Step.SET_MODE,
        Step.CLOSE,
    ]


def test_a_write_cut_short_goes_on_until_every_byte_is_written() -> None:
    """A write that takes fewer bytes than given is repeated from where it stopped."""

    class Trickle(MemoryDisk):
        @override
        def write(self, handle: int, data: bytes, offset: int) -> int:
            return super().write(handle, data[:2], offset)

    disk = Trickle()
    disk.make_tree("/s")
    store = StoreRoot.open(disk, Path("/s"), Access(user=disk.user))
    handle = store.create_file(store.handle, CATALOG, 0o600)
    assert handle is not None
    store.write(handle, CATALOG, b"abcdefg", 3)
    assert store.read(handle, CATALOG, 20, 0) == b"\0\0\0abcdefg"
    store.close_handle(handle, CATALOG)
    store.close()
    assert disk.open_handles == 0


def test_a_write_that_makes_no_progress_fails() -> None:
    """A disk that takes no byte of a write fails it, rather than looping forever."""

    class Stuck(MemoryDisk):
        # It writes nothing once, and fails the test if asked again, so that
        # a store that repeats the write fails here rather than hanging.
        def __init__(self) -> None:
            super().__init__()
            self.writes = 0

        @override
        def write(self, handle: int, data: bytes, offset: int) -> int:
            self.writes += 1
            if self.writes > 1:
                msg = "the write was repeated"
                raise AssertionError(msg)
            return 0

    disk = Stuck()
    disk.make_tree("/s")
    store = StoreRoot.open(disk, Path("/s"), Access(user=disk.user))
    handle = store.create_file(store.handle, CATALOG, 0o600)
    assert handle is not None
    with raises_exactly(
        IoFailedError,
        "the store's catalog.sqlite cannot be written (no byte was written)",
    ):
        store.write(handle, CATALOG, b"abc", 0)
    store.write(handle, CATALOG, b"", 0)
    store.close_handle(handle, CATALOG)
    store.close()
    assert disk.open_handles == 0


# The scripted disk.


def test_each_call_is_recorded_with_the_file_it_reaches(memory: MemoryDisk) -> None:
    """A sync names the device and inode of what it made durable."""
    disk = ScriptedDisk(memory)
    with _opened(
        _MemoryWorld(memory, Path("/home/ada"), memory.user), disk=disk
    ) as store:
        with _directory(store, TMP) as tmp, _file(store, tmp, X) as handle:
            store.write(handle, X, b"a", 0)
            store.sync(handle, X)
            store.sync(tmp, TMP)
            store.rename(tmp, X, tmp, Y)
            file, directory = store.status(handle, X), store.status(tmp, TMP)
        root = store.status(store.handle, ROOT)
    calls = disk.calls
    assert calls[0] == Call(Step.OPEN_ROOT, "store")
    syncs = [call for call in calls if call.step is Step.SYNC]
    assert syncs == [
        Call(Step.SYNC, "x", None, (DEVICE, file.inode)),
        Call(Step.SYNC, "tmp", None, (DEVICE, directory.inode)),
    ]
    assert Call(Step.RENAME, "x", "y") in calls
    assert calls[-1] == Call(Step.CLOSE, "store", None, (DEVICE, root.inode))


def test_a_script_acts_at_its_nth_matching_call(memory: MemoryDisk) -> None:
    """The count runs over the calls that reach a matching name, before or after."""
    disk = ScriptedDisk(memory)
    seen: list[str] = []
    disk.on(Step.CREATE_FILE, Run(lambda: seen.append("second y")), nth=2, match="y")
    disk.on(
        Step.CREATE_FILE,
        Run(lambda: seen.append("after a p-name")),
        match=lambda name: name.startswith("p"),
        after=True,
    )
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    with _directory(store, TMP) as tmp:
        for name in ("y", "x", "p1", "y2", "y"):
            handle = store.create_file(tmp, TMP / name, 0o600)
            if handle is not None:
                store.close_handle(handle, TMP / name)
    store.close()
    assert seen == ["after a p-name", "second y"]
    with pytest.raises(ValueError, match="first matching call or a later one"):
        disk.on(Step.SYNC, Stop(), nth=0)


def test_a_failure_after_a_call_leaves_its_effect(memory: MemoryDisk) -> None:
    """A failure scripted after a call reports it although the call took effect."""
    disk = ScriptedDisk(memory)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    disk.on(Step.MAKE_DIRECTORY, Fail(errno.EIO), after=True)
    with raises_exactly(StoreUnusableError, "the store's tmp cannot be created (EIO)"):
        store.directory(TMP, create=True)
    store.close()
    assert memory.names("/home/ada/store") == ("tmp",)


def test_a_held_call_waits_until_it_is_released(memory: MemoryDisk) -> None:
    """A write held in its thread writes nothing until the test lets it go."""
    disk = ScriptedDisk(memory)
    hold = Hold()
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    handle = store.create_file(store.handle, CATALOG, 0o600)
    assert handle is not None
    disk.on(Step.WRITE, hold)
    writer = threading.Thread(target=lambda: store.write(handle, CATALOG, b"late", 0))
    writer.start()
    assert hold.reached.wait(60)
    assert memory.read_file("/home/ada/store/catalog.sqlite") == b""
    hold.release()
    writer.join(60)
    assert not writer.is_alive()
    assert memory.read_file("/home/ada/store/catalog.sqlite") == b"late"
    store.close_handle(handle, CATALOG)
    store.close()


def test_a_hold_never_released_fails_the_call(memory: MemoryDisk) -> None:
    """No test can hang on a hold: an expired one fails the call it held."""
    disk = ScriptedDisk(memory)
    handle = disk.open_root(Path("/home/ada"))
    disk.on(Step.SYNC, Hold(timeout=0))
    with pytest.raises(HoldExpiredError, match="was never released"):
        disk.sync(handle)
    disk.close(handle)


def test_a_function_runs_between_two_calls(memory: MemoryDisk) -> None:
    """A test replaces a file between its check and a later look at its name."""
    memory.make_tree("/home/ada/store")
    memory.plant_file("/home/ada/store/catalog.sqlite", b"first")
    disk = ScriptedDisk(memory)
    disk.on(
        Step.STATUS_AT,
        Run(lambda: memory.plant_file("/home/ada/store/catalog.sqlite", b"other")),
    )
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    handle = store.open_file(store.handle, CATALOG, owned=True)
    assert handle is not None
    kept = store.status(handle, CATALOG)
    fresh = store.status_at(store.handle, CATALOG)
    assert fresh is not None
    assert (fresh.device, fresh.inode) != (kept.device, kept.inode)
    store.close_handle(handle, CATALOG)
    store.close()


def test_a_stop_ends_the_run_as_a_kill_would(memory: MemoryDisk) -> None:
    """No later call reaches the disk, and the run's descriptors and locks go."""
    disk = ScriptedDisk(memory)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    handle = store.create_file(store.handle, CATALOG, 0o600)
    assert handle is not None
    assert store.lock(handle, CATALOG, exclusive=True)
    disk.on(Step.WRITE, Stop(), nth=2)
    store.write(handle, CATALOG, b"kept", 0)
    with pytest.raises(Stopped):
        store.write(handle, CATALOG, b"lost", 4)
    assert disk.stopped
    with pytest.raises(Stopped):
        store.close_handle(handle, CATALOG)
    with pytest.raises(Stopped):
        store.directory(TMP, create=True)
    assert memory.open_handles == 0
    assert memory.read_file("/home/ada/store/catalog.sqlite") == b"kept"
    after = StoreRoot.open(memory, Path("/home/ada/store"), Access(user=memory.user))
    again = after.open_file(after.handle, CATALOG, write=True)
    assert again is not None
    assert after.lock(again, CATALOG, exclusive=True)
    after.close_handle(again, CATALOG)
    after.close()


def test_a_fixed_free_space_stands_for_the_disk_s(memory: MemoryDisk) -> None:
    """A scripted disk reports the free space it was given."""
    disk = ScriptedDisk(memory, free_space=7)
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    assert store.free_space(store.handle, ROOT) == 7
    store.close()
    plain = ScriptedDisk(memory)
    store = StoreRoot.open(plain, Path("/home/ada/store"), Access(user=memory.user))
    assert store.free_space(store.handle, ROOT) == FREE_SPACE
    store.close()


def _environment() -> dict[str, str]:
    # This process's environment, with the tests and the package first on
    # the path.
    return environment_with_paths(REPOSITORY / "tests", REPOSITORY / "src")


def test_a_kill_ends_a_child_process_at_its_call(tmp_path: Path) -> None:
    """`SIGKILL` at the second write keeps the first one, and runs no cleanup."""
    code = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path, PurePosixPath

        from fakes.disk import Kill, ScriptedDisk, Step
        from provsnap._store.disk import Access, StoreRoot, SystemDisk

        disk = ScriptedDisk(SystemDisk())
        disk.on(Step.WRITE, Kill(), nth=2)
        store = StoreRoot.open(disk, Path(sys.argv[1]), Access(user=os.geteuid()))
        path = PurePosixPath("x")
        handle = store.create_file(store.handle, path, 0o600)
        try:
            store.write(handle, path, b"first", 0)
            store.write(handle, path, b"second", 5)
        finally:
            store.write(handle, path, b"cleanup", 0)
        """
    )
    child = subprocess.run(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-c", code, str(tmp_path / "store")],
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    assert (tmp_path / "store" / "x").read_bytes() == b"first"


def test_a_child_that_a_kill_ends_keeps_the_network_guard() -> None:
    """A child that the killing disk ends keeps the session's path, with the guard."""
    assert installs_the_guard(_environment())


# The memory disk answers as the system does.


def _build(world: World) -> Path:
    base = world.base / "probe"
    world.make_directory(base)
    world.make_directory(base / "d")
    world.make_directory(base / "e")
    world.plant_file(base / "e" / "x")
    world.plant_link(base / "ldir", "d")
    world.plant_file(base / "f")
    world.plant_link(base / "lfile", "f")
    world.plant_link(base / "dangling", "nowhere")
    world.plant_fifo(base / "fifo")
    return base


_RAW = [
    ("open a link to a directory as one", lambda d, h, _r: d.open_directory(h, "ldir")),
    (
        "open a link to a file as a directory",
        lambda d, h, _r: d.open_directory(h, "lfile"),
    ),
    ("open a file as a directory", lambda d, h, _r: d.open_directory(h, "f")),
    ("open a FIFO as a directory", lambda d, h, _r: d.open_directory(h, "fifo")),
    (
        "open a dangling link as a directory",
        lambda d, h, _r: d.open_directory(h, "dangling"),
    ),
    ("open a missing directory", lambda d, h, _r: d.open_directory(h, "z")),
    ("open a link", lambda d, h, _r: d.open_file(h, "lfile", write=False)),
    ("open a dangling link", lambda d, h, _r: d.open_file(h, "dangling", write=True)),
    ("open a directory to write", lambda d, h, _r: d.open_file(h, "d", write=True)),
    ("open a missing file", lambda d, h, _r: d.open_file(h, "z", write=False)),
    (
        "create over a dangling link",
        lambda d, h, _r: d.create_file(h, "dangling", 0o600),
    ),
    ("create over a file", lambda d, h, _r: d.create_file(h, "f", 0o600)),
    ("make a directory that exists", lambda d, h, _r: d.make_directory(h, "f", 0o700)),
    ("link a directory", lambda d, h, _r: d.link(h, "d", h, "d2")),
    ("link a missing entry", lambda d, h, _r: d.link(h, "z", h, "z2")),
    ("link over a name", lambda d, h, _r: d.link(h, "f", h, "fifo")),
    ("remove a directory as a file", lambda d, h, _r: d.remove(h, "d")),
    ("remove a missing entry", lambda d, h, _r: d.remove(h, "z")),
    ("remove a file as a directory", lambda d, h, _r: d.remove_directory(h, "f")),
    ("remove a full directory", lambda d, h, _r: d.remove_directory(h, "e")),
    ("rename a file over a directory", lambda d, h, _r: d.rename(h, "f", h, "d")),
    ("rename a directory over a full one", lambda d, h, _r: d.rename(h, "d", h, "e")),
    ("rename a directory over a file", lambda d, h, _r: d.rename(h, "d", h, "f")),
    ("rename a missing entry", lambda d, h, _r: d.rename(h, "z", h, "q")),
    ("examine a missing entry", lambda d, h, _r: d.status_at(h, "z")),
    ("list a file", lambda d, _h, r: d.entries(r)),
    ("truncate a file open to read", lambda d, _h, r: d.truncate(r, 0)),
    ("write a file open to read", lambda d, _h, r: d.write(r, b"x", 0)),
    ("read a directory", lambda d, h, _r: d.read(h, 1, 0)),
    ("open the root at a file", lambda d, _h, _r: d.open_root(Path("/dev/null/x"))),
]


@pytest.mark.parametrize(("label", "call"), _RAW, ids=[label for label, _ in _RAW])
def test_the_memory_disk_answers_as_the_system_does(
    tmp_path: Path,
    label: str,
    call: Callable[[Disk, int, int], object],
) -> None:
    """The same call on the same tree gives the same error number on both disks."""
    answers: list[str] = []
    memory = MemoryDisk()
    memory.make_tree("/home/ada")
    memory.make_tree("/dev", mode=0o755)
    memory.plant_file("/dev/null")
    worlds: list[World] = [
        _SystemWorld(SystemDisk(), tmp_path, os.geteuid()),
        _MemoryWorld(memory, Path("/home/ada"), memory.user),
    ]
    for world in worlds:
        base = _build(world)
        handle = world.disk.open_root(base)
        reader = world.disk.open_file(handle, "f", write=False)
        try:
            call(world.disk, handle, reader)
        except OSError as error:
            answers.append(errno.errorcode[error.errno or 0])
        else:
            answers.append("no error")
        finally:
            world.disk.close(reader)
            world.disk.close(handle)
    assert answers[0] == answers[1], label
    assert answers[0] != "no error", label


def test_the_memory_disk_follows_links_in_the_root_s_path(memory: MemoryDisk) -> None:
    """Links on the way to the root are followed, relative or absolute, and `..` too."""
    memory.make_tree("/srv/real/store")
    memory.plant_link("/home/ada/relative", "../../srv/real")
    memory.plant_link("/home/ada/absolute", "/srv/real")
    memory.plant_link("/home/ada/loop", "loop")
    real = memory.lstat("/srv/real/store")
    assert real is not None
    for path in ("/home/ada/relative/store", "/home/ada/absolute/store"):
        handle = memory.open_root(Path(path))
        assert memory.status(handle).inode == real.inode
        memory.close(handle)
    with pytest.raises(OSError, match=_errno(errno.ELOOP)):
        memory.open_root(Path("/home/ada/loop"))
    with pytest.raises(ValueError, match="takes absolute paths"):
        memory.open_root(Path("relative"))


def test_the_memory_disk_inherits_setgid_and_applies_the_umask() -> None:
    """A new directory gets its parent's setgid bit; the umask narrows every mode."""
    memory = MemoryDisk(umask=0o027)
    memory.make_tree("/g", mode=0o2770)
    handle = memory.open_root(Path("/g"))
    memory.make_directory(handle, "d", 0o777)
    created = memory.create_file(handle, "f", 0o666)
    directory, file = memory.lstat("/g/d"), memory.lstat("/g/f")
    assert directory is not None
    assert file is not None
    assert (directory.mode, file.mode) == (0o2750, 0o640)
    memory.close(created)
    memory.close(handle)


def test_the_memory_disk_lets_a_test_plant_and_read(memory: MemoryDisk) -> None:
    """Each helper acts on the entry itself, never on a link's target."""
    memory.plant_file("/home/ada/f", b"one", mode=0o640, owner=7)
    memory.plant_link("/home/ada/l", "f")
    status = memory.lstat("/home/ada/f")
    assert status is not None
    assert (status.kind, status.mode, status.owner, status.size) == (
        FileKind.REGULAR,
        0o640,
        7,
        3,
    )
    assert memory.link_target("/home/ada/l") == "f"
    memory.set_modified("/home/ada/f", 5)
    memory.chmod("/home/ada/f", 0o400)
    memory.chown("/home/ada/f", 8)
    status = memory.lstat("/home/ada/f")
    assert status is not None
    assert (status.modified_ns, status.mode, status.owner) == (5, 0o400, 8)
    assert memory.names("/home/ada") == ("f", "l")
    memory.plant_file("/home/ada/l", b"two")
    assert memory.read_file("/home/ada/l") == b"two"
    assert memory.lstat("/home/ada/nothing") is None
    with pytest.raises(ValueError, match="is not a regular file"):
        memory.read_file("/home/ada")
    with pytest.raises(ValueError, match="is not a link"):
        memory.link_target("/home/ada/f")
    memory.remove_entry("/home/ada/l")
    assert memory.names("/home/ada") == ("f",)


def test_the_memory_disk_refuses_an_unknown_descriptor(memory: MemoryDisk) -> None:
    """A call on a descriptor that is not open is the system's `EBADF`."""
    for call in (
        lambda: memory.status(99),
        lambda: memory.close(99),
        lambda: memory.sync(99),
        lambda: memory.free_space(99),
        lambda: memory.lock(99, exclusive=True),
        lambda: memory.unlock(99),
    ):
        with pytest.raises(OSError, match=_errno(errno.EBADF)):
            call()


def test_the_memory_disk_keeps_its_bytes_and_times(memory: MemoryDisk) -> None:
    """Writes extend and truncates cut or extend, at the disk's time."""
    handle = memory.open_root(Path("/home/ada"))
    memory.now_ns = 99
    file = memory.create_file(handle, "f", 0o600)
    assert memory.write(file, b"ab", 3) == 2
    assert memory.read(file, 10, 0) == b"\0\0\0ab"
    memory.truncate(file, 7)
    assert memory.status(file).size == 7
    assert memory.status(file).modified_ns == 99
    memory.set_mode(file, 0o444)
    assert memory.status(file).mode == 0o444
    for call in (
        lambda: memory.read(file, -1, 0),
        lambda: memory.write(file, b"x", -1),
        lambda: memory.truncate(file, -1),
    ):
        with pytest.raises(OSError, match=_errno(errno.EINVAL)):
            call()
    memory.rename(handle, "f", handle, "f")
    memory.make_directory(handle, "d", 0o700)
    memory.make_directory(handle, "e", 0o700)
    memory.rename(handle, "d", handle, "e")
    assert memory.names("/home/ada") == ("e", "f")
    memory.plant_file("/home/ada/g")
    memory.rename(handle, "f", handle, "g")
    assert memory.status(file).links == 1
    memory.remove(handle, "g")
    assert memory.status(file).links == 0
    assert memory.status(handle).links == 3
    memory.close(file)
    memory.close(handle)


def test_a_listed_file_is_no_directory(world: World) -> None:
    """A status that `lstat` gives of a file fails the check of a directory."""
    with _opened(world) as store, _directory(store, TMP) as tmp:
        with _file(store, tmp, X):
            pass
        status = store.status_at(tmp, X)
        assert status is not None
        with raises_exactly(StoreUnusableError, "the store's tmp/x is not a directory"):
            store.check_directory(status, X)
        store.check_file(status, X, owned=True)


def test_a_name_that_cannot_be_examined_is_no_directory(memory: MemoryDisk) -> None:
    """When `lstat` fails as well, the refused name is reported as no directory."""
    memory.make_tree("/home/ada/store")
    memory.plant_file("/home/ada/store/tmp")
    disk = ScriptedDisk(memory)
    disk.on(Step.STATUS_AT, Fail(errno.EIO))
    store = StoreRoot.open(disk, Path("/home/ada/store"), Access(user=memory.user))
    with raises_exactly(StoreUnusableError, "the store's tmp is not a directory"):
        store.directory(TMP, create=True)
    store.close()

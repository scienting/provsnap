# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Fakes of the store's disk seam, `provsnap._store.disk.Disk`.

The seam is provsnap's own protocol of the system calls that the store
makes, each of which raises `OSError` as the system does, and
`provsnap._store.disk.StoreRoot` maps each error to a store error. These
fakes stand for the system below the protocol, so the mapping and every
rule above it run unchanged in a test (ADR 0008).

- `MemoryDisk` holds a tree of entries in memory, with the advisory locks
  of open files. An entry is a directory, a regular file, a symbolic link,
  or a FIFO, with its mode, owner, size, inode, and time of change. It
  answers as Linux does for the calls of the protocol, with the error
  numbers that Linux gives, and applies its umask and a directory's
  inherited setgid bit. A test
  plants what another user could, a link, a FIFO, a file of a foreign owner,
  or a mode, through its methods that take an absolute path, and reads back
  what the store wrote. It enforces no permission: the user is taken to own
  what it needs, and a refusal by the system is scripted instead.
- `ScriptedDisk` wraps any `Disk`, the memory one or `SystemDisk`. It
  records each call, with the device and inode of the file that a call on a
  descriptor reaches, so that a test can check which file each sync made
  durable and in what order. At a chosen call it can raise an `OSError`
  such as `ENOSPC`, hold the call until the test releases it, or run a
  function, as one that replaces a file between two calls. It can also
  report a fixed free space, stop the run as a kill would, or end the
  process with `SIGKILL`, which only a child process may ask for.

A stop raises `Stopped`, which no `except Exception` catches, closes every
descriptor that the wrapper opened, as the end of a process does, and makes
every later call raise `Stopped` too, so that no cleanup of the run reaches
the disk. A test then opens the store again over the same inner disk, as
the next run would.
"""

import errno
import itertools
import os
import signal
import stat
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath

from provsnap._store.disk import Disk, FileKind, FileStatus

DEVICE = 64769
"""The device number of every entry of a `MemoryDisk`."""

START_NS = 1_767_225_600_000_000_000
"""The time, in nanoseconds since the epoch, at which a `MemoryDisk` starts:
2026-01-01 at midnight, UTC."""

FREE_SPACE = 1 << 40
"""The free space that a `MemoryDisk` reports unless it is given another."""

USER = 1000
"""The user that a `MemoryDisk` creates entries for unless it is given another."""

_MAX_LINKS = 40
_DIRECTORY_SIZE = 4096
_FIRST_HANDLE = 1000


def _fail(number: int) -> OSError:
    # `OSError` builds the subclass that the number names, as the system's
    # calls raise it: `FileNotFoundError` for `ENOENT`, and so on.
    return OSError(number, os.strerror(number))


@dataclass(eq=False)
class _Node:
    kind: FileKind
    mode: int
    owner: int
    inode: int
    modified_ns: int
    data: bytearray = field(default_factory=bytearray)
    children: dict[str, "_Node"] = field(default_factory=dict)
    target: str = ""
    links: int = 1
    # The advisory lock of each open file that holds one: `True` when it is
    # exclusive.
    locks: dict[int, bool] = field(default_factory=dict)

    def status(self) -> FileStatus:
        if self.kind is FileKind.REGULAR:
            size = len(self.data)
        elif self.kind is FileKind.DIRECTORY:
            size = _DIRECTORY_SIZE
        else:
            size = len(os.fsencode(self.target))
        links = self.links
        if self.kind is FileKind.DIRECTORY:
            links = 2 + sum(
                child.kind is FileKind.DIRECTORY for child in self.children.values()
            )
        return FileStatus(
            kind=self.kind,
            mode=self.mode,
            owner=self.owner,
            size=size,
            device=DEVICE,
            inode=self.inode,
            modified_ns=self.modified_ns,
            links=links,
        )


@dataclass(eq=False)
class _Open:
    node: _Node
    writable: bool


class MemoryDisk:
    """A tree of entries in memory, behind the store's disk seam.

    Safe to use from several threads, as from the worker threads that the
    store makes its calls in.
    """

    def __init__(
        self,
        *,
        user: int = USER,
        umask: int = 0o022,
        free_space: int = FREE_SPACE,
    ) -> None:
        """Start with an empty root directory, owned by the superuser.

        Args:
            user: The user who owns what the calls create.
            umask: The mask that narrows the mode of what the calls create.
            free_space: The free space that `free_space` reports.
        """
        self._guard = threading.RLock()
        self.user = user
        self.umask = umask
        self.free = free_space
        self.now_ns = START_NS
        """The time of change that the calls give what they create or change."""
        self._inodes = itertools.count(3)
        self._handles = itertools.count(_FIRST_HANDLE)
        self._open: dict[int, _Open] = {}
        self._root = _Node(FileKind.DIRECTORY, 0o755, 0, 2, START_NS)

    # The calls of the seam.

    def open_root(self, root: Path) -> int:
        """Open a directory by its absolute path, following links.

        Args:
            root: The path.

        Returns:
            The directory's descriptor.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._resolve(root, follow=True)
            if node.kind is not FileKind.DIRECTORY:
                raise _fail(errno.ENOTDIR)
            return self._hand_out(node, writable=False)

    def make_root_directory(self, path: Path, mode: int) -> None:
        """Create a directory by its absolute path.

        Args:
            path: The path, whose parent must exist.
            mode: The mode to create it with, which the umask narrows.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            parent = self._resolve(path.parent, follow=True)
            if parent.kind is not FileKind.DIRECTORY:
                raise _fail(errno.ENOTDIR)
            self._add_directory(parent, path.name, mode)

    def open_directory(self, parent: int, name: str) -> int:
        """Open a directory in a directory, without following a link.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its descriptor.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._child(parent, name)
            # Linux answers `ENOTDIR` for a link, as for a file, when
            # `O_DIRECTORY` and `O_NOFOLLOW` meet it.
            if node.kind is not FileKind.DIRECTORY:
                raise _fail(errno.ENOTDIR)
            return self._hand_out(node, writable=False)

    def make_directory(self, parent: int, name: str, mode: int) -> None:
        """Create a directory in a directory.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name.
            mode: The mode to create it with, which the umask narrows.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            self._add_directory(self._directory(parent), name, mode)

    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        """Open an entry of a directory, without following a link.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
            write: Whether to open it for reading and writing.

        Returns:
            Its descriptor.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._child(parent, name)
            if node.kind is FileKind.LINK:
                raise _fail(errno.ELOOP)
            if node.kind is FileKind.DIRECTORY and write:
                raise _fail(errno.EISDIR)
            return self._hand_out(node, writable=write)

    def create_file(self, parent: int, name: str, mode: int) -> int:
        """Create a file exclusively, without following a link.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name.
            mode: The mode to create it with, which the umask narrows.

        Returns:
            Its descriptor, open for reading and writing.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            directory = self._directory(parent)
            if name in directory.children:
                raise _fail(errno.EEXIST)
            node = self._new(FileKind.REGULAR, mode & ~self.umask & 0o777)
            directory.children[name] = node
            directory.modified_ns = self.now_ns
            return self._hand_out(node, writable=True)

    def status(self, handle: int) -> FileStatus:
        """Say what an open descriptor's entry is.

        Args:
            handle: The descriptor.

        Returns:
            Its status.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            return self._opened(handle).node.status()

    def status_at(self, parent: int, name: str) -> FileStatus:
        """Say what an entry of a directory is, without following a link.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its status.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            return self._child(parent, name).status()

    def entries(self, handle: int) -> list[str]:
        """List the names in a directory.

        Args:
            handle: The directory's descriptor.

        Returns:
            Each name.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            return list(self._directory(handle).children)

    def read(self, handle: int, size: int, offset: int) -> bytes:
        """Read bytes at an offset.

        Args:
            handle: The file's descriptor.
            size: The most bytes to read.
            offset: Where to start.

        Returns:
            The bytes, fewer than `size` at the end of the file.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._opened(handle).node
            if node.kind is FileKind.DIRECTORY:
                raise _fail(errno.EISDIR)
            if size < 0 or offset < 0:
                raise _fail(errno.EINVAL)
            return bytes(node.data[offset : offset + size])

    def write(self, handle: int, data: bytes, offset: int) -> int:
        """Write bytes at an offset.

        Args:
            handle: The file's descriptor.
            data: The bytes.
            offset: Where to start.

        Returns:
            How many bytes were written: all of them.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            opened = self._opened(handle)
            if not opened.writable:
                raise _fail(errno.EBADF)
            node = opened.node
            if offset < 0:
                raise _fail(errno.EINVAL)
            end = offset + len(data)
            if end > len(node.data):
                node.data.extend(bytes(end - len(node.data)))
            node.data[offset:end] = data
            node.modified_ns = self.now_ns
            return len(data)

    def truncate(self, handle: int, length: int) -> None:
        """Make a file a given length.

        Args:
            handle: The file's descriptor.
            length: The length in bytes.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            opened = self._opened(handle)
            if not opened.writable or length < 0:
                raise _fail(errno.EINVAL)
            node = opened.node
            if length < len(node.data):
                del node.data[length:]
            else:
                node.data.extend(bytes(length - len(node.data)))
            node.modified_ns = self.now_ns

    def set_mode(self, handle: int, mode: int) -> None:
        """Set an entry's mode exactly.

        Args:
            handle: The entry's descriptor.
            mode: The mode.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            self._opened(handle).node.mode = mode & 0o7777

    def sync(self, handle: int) -> None:
        """Make an entry durable, which memory always is.

        Args:
            handle: The entry's descriptor.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            self._opened(handle)

    def rename(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Rename an entry, replacing what the new name holds as the system does.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory to move it to.
            target: Its new name.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            source = self._directory(parent)
            destination = self._directory(target_parent)
            node = self._child(parent, name)
            replaced = destination.children.get(target)
            if replaced is node:
                return
            if replaced is not None:
                _check_replace(node, replaced)
                if replaced.kind is not FileKind.DIRECTORY:
                    replaced.links -= 1
            del source.children[name]
            destination.children[target] = node
            source.modified_ns = destination.modified_ns = self.now_ns

    def link(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Make a hard link to an entry, without following a link.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory of the new link.
            target: The new link's name.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._child(parent, name)
            destination = self._directory(target_parent)
            if node.kind is FileKind.DIRECTORY:
                raise _fail(errno.EPERM)
            if target in destination.children:
                raise _fail(errno.EEXIST)
            destination.children[target] = node
            node.links += 1
            destination.modified_ns = self.now_ns

    def remove(self, parent: int, name: str) -> None:
        """Remove an entry that is not a directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._child(parent, name)
            if node.kind is FileKind.DIRECTORY:
                raise _fail(errno.EISDIR)
            directory = self._directory(parent)
            del directory.children[name]
            node.links -= 1
            directory.modified_ns = self.now_ns

    def remove_directory(self, parent: int, name: str) -> None:
        """Remove an empty directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            node = self._child(parent, name)
            if node.kind is not FileKind.DIRECTORY:
                raise _fail(errno.ENOTDIR)
            if node.children:
                raise _fail(errno.ENOTEMPTY)
            directory = self._directory(parent)
            del directory.children[name]
            directory.modified_ns = self.now_ns

    def lock(self, handle: int, *, exclusive: bool) -> None:
        """Take an advisory lock without waiting, or change the one held.

        Args:
            handle: The descriptor, whose open file holds the lock.
            exclusive: Whether to take it exclusively.

        Raises:
            BlockingIOError: If another open file holds a lock that excludes
                this one.
            OSError: As the system would otherwise.
        """
        with self._guard:
            node = self._opened(handle).node
            others = [held for owner, held in node.locks.items() if owner != handle]
            if others and (exclusive or any(others)):
                raise _fail(errno.EAGAIN)
            node.locks[handle] = exclusive

    def unlock(self, handle: int) -> None:
        """Let an advisory lock go.

        Args:
            handle: The descriptor whose open file holds it.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            self._opened(handle).node.locks.pop(handle, None)

    def free_space(self, handle: int) -> int:
        """Report the free space that the disk was given.

        Args:
            handle: An entry's descriptor.

        Returns:
            `free`.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            self._opened(handle)
            return self.free

    def close(self, handle: int) -> None:
        """Close a descriptor, which lets its open file's lock go.

        Args:
            handle: The descriptor.

        Raises:
            OSError: As the system would.
        """
        with self._guard:
            opened = self._open.pop(handle, None)
            if opened is None:
                raise _fail(errno.EBADF)
            opened.node.locks.pop(handle, None)

    # What a test plants and reads back, by absolute path.

    @property
    def open_handles(self) -> int:
        """How many descriptors are open."""
        with self._guard:
            return len(self._open)

    def make_tree(self, path: Path | str, *, mode: int = 0o700) -> None:
        """Create a directory and each missing one above it, with an exact mode.

        Args:
            path: The directory's absolute path.
            mode: The mode of each directory that is created.
        """
        with self._guard:
            node = self._root
            for part in Path(path).parts[1:]:
                child = node.children.get(part)
                if child is None:
                    child = self._new(FileKind.DIRECTORY, mode)
                    node.children[part] = child
                node = child

    def plant_file(
        self,
        path: Path | str,
        data: bytes = b"",
        *,
        mode: int = 0o600,
        owner: int | None = None,
    ) -> None:
        """Put a regular file in place of whatever has its name.

        Args:
            path: The file's absolute path, whose parent exists.
            data: Its bytes.
            mode: Its exact mode.
            owner: Its owner, the disk's user when `None`.
        """
        node = self._new(FileKind.REGULAR, mode, owner=owner)
        node.data = bytearray(data)
        self._plant(path, node)

    def plant_link(self, path: Path | str, target: str) -> None:
        """Put a symbolic link in place of whatever has its name.

        Args:
            path: The link's absolute path, whose parent exists.
            target: What it points to, which need not exist.
        """
        node = self._new(FileKind.LINK, 0o777)
        node.target = target
        self._plant(path, node)

    def plant_fifo(self, path: Path | str) -> None:
        """Put a FIFO in place of whatever has its name.

        Args:
            path: The absolute path of the FIFO, whose parent exists.
        """
        self._plant(path, self._new(FileKind.OTHER, 0o600))

    def chmod(self, path: Path | str, mode: int) -> None:
        """Set an entry's mode exactly, without following a link.

        Args:
            path: The entry's absolute path.
            mode: The mode.
        """
        with self._guard:
            self._entry(path).mode = mode

    def chown(self, path: Path | str, owner: int) -> None:
        """Give an entry another owner, without following a link.

        Args:
            path: The entry's absolute path.
            owner: The owner's user ID.
        """
        with self._guard:
            self._entry(path).owner = owner

    def set_modified(self, path: Path | str, modified_ns: int) -> None:
        """Set an entry's time of change, without following a link.

        Args:
            path: The entry's absolute path.
            modified_ns: The time, in nanoseconds since the epoch.
        """
        with self._guard:
            self._entry(path).modified_ns = modified_ns

    def remove_entry(self, path: Path | str) -> None:
        """Take an entry out of its directory, whatever it is.

        Args:
            path: The entry's absolute path.
        """
        with self._guard:
            parent = self._resolve(Path(path).parent, follow=True)
            del parent.children[Path(path).name]

    def lstat(self, path: Path | str) -> FileStatus | None:
        """Say what an entry is, without following a link.

        Args:
            path: The entry's absolute path.

        Returns:
            Its status, or `None` when it is missing.
        """
        with self._guard:
            try:
                return self._entry(path).status()
            except FileNotFoundError:
                return None

    def read_file(self, path: Path | str) -> bytes:
        """Read a regular file's bytes, without following a link.

        Args:
            path: The file's absolute path.

        Returns:
            Its bytes.

        Raises:
            ValueError: If it is not a regular file.
        """
        with self._guard:
            node = self._entry(path)
            if node.kind is not FileKind.REGULAR:
                msg = f"{path} is not a regular file"
                raise ValueError(msg)
            return bytes(node.data)

    def link_target(self, path: Path | str) -> str:
        """Read where a symbolic link points.

        Args:
            path: The link's absolute path.

        Returns:
            Its target.

        Raises:
            ValueError: If it is not a link.
        """
        with self._guard:
            node = self._entry(path)
            if node.kind is not FileKind.LINK:
                msg = f"{path} is not a link"
                raise ValueError(msg)
            return node.target

    def names(self, path: Path | str) -> tuple[str, ...]:
        """List a directory's names, sorted, following links to it.

        Args:
            path: The directory's absolute path.

        Returns:
            Its names.
        """
        with self._guard:
            node = self._resolve(Path(path), follow=True)
            return tuple(sorted(node.children))

    # The disk's own bookkeeping.

    def _new(self, kind: FileKind, mode: int, *, owner: int | None = None) -> _Node:
        return _Node(
            kind,
            mode,
            self.user if owner is None else owner,
            next(self._inodes),
            self.now_ns,
        )

    def _plant(self, path: Path | str, node: _Node) -> None:
        with self._guard:
            parent = self._resolve(Path(path).parent, follow=True)
            replaced = parent.children.get(Path(path).name)
            if replaced is not None and replaced.kind is not FileKind.DIRECTORY:
                replaced.links -= 1
            parent.children[Path(path).name] = node

    def _entry(self, path: Path | str) -> _Node:
        parent = self._resolve(Path(path).parent, follow=True)
        node = parent.children.get(Path(path).name)
        if node is None:
            raise _fail(errno.ENOENT)
        return node

    def _add_directory(self, parent: _Node, name: str, mode: int) -> None:
        if not name or name in parent.children:
            raise _fail(errno.EEXIST)
        # Linux gives a new directory the setgid bit of its parent.
        inherited = parent.mode & stat.S_ISGID
        node = self._new(FileKind.DIRECTORY, (mode & ~self.umask & 0o1777) | inherited)
        parent.children[name] = node
        parent.modified_ns = self.now_ns

    def _hand_out(self, node: _Node, *, writable: bool) -> int:
        handle = next(self._handles)
        self._open[handle] = _Open(node, writable)
        return handle

    def _opened(self, handle: int) -> _Open:
        opened = self._open.get(handle)
        if opened is None:
            raise _fail(errno.EBADF)
        return opened

    def _directory(self, handle: int) -> _Node:
        node = self._opened(handle).node
        if node.kind is not FileKind.DIRECTORY:
            raise _fail(errno.ENOTDIR)
        return node

    def _child(self, parent: int, name: str) -> _Node:
        node = self._directory(parent).children.get(name)
        if node is None:
            raise _fail(errno.ENOENT)
        return node

    def _resolve(self, path: Path, *, follow: bool) -> _Node:
        # The path's entry, as the system finds it: each link on the way is
        # followed, and the last one only when `follow` is true.
        if not path.is_absolute():
            msg = f"a memory disk takes absolute paths, not {path}"
            raise ValueError(msg)
        trail = [self._root]
        pending = list(path.parts[1:])
        hops = 0
        while pending:
            part = pending.pop(0)
            directory = trail[-1]
            if directory.kind is not FileKind.DIRECTORY:
                raise _fail(errno.ENOTDIR)
            if part == "..":
                if len(trail) > 1:
                    trail.pop()
                continue
            node = directory.children.get(part)
            if node is None:
                raise _fail(errno.ENOENT)
            if node.kind is FileKind.LINK and (pending or follow):
                hops += 1
                if hops > _MAX_LINKS:
                    raise _fail(errno.ELOOP)
                target = PurePosixPath(node.target)
                if target.is_absolute():
                    trail = [self._root]
                    pending = list(target.parts[1:]) + pending
                else:
                    pending = list(target.parts) + pending
                continue
            trail.append(node)
        return trail[-1]


def _check_replace(node: _Node, replaced: _Node) -> None:
    # What `rename(2)` refuses when the new name holds an entry.
    if node.kind is FileKind.DIRECTORY:
        if replaced.kind is not FileKind.DIRECTORY:
            raise _fail(errno.ENOTDIR)
        if replaced.children:
            raise _fail(errno.ENOTEMPTY)
    elif replaced.kind is FileKind.DIRECTORY:
        raise _fail(errno.EISDIR)


class Step(StrEnum):
    """Each call of the seam, by the name of its method."""

    OPEN_ROOT = "open_root"
    MAKE_ROOT_DIRECTORY = "make_root_directory"
    OPEN_DIRECTORY = "open_directory"
    MAKE_DIRECTORY = "make_directory"
    OPEN_FILE = "open_file"
    CREATE_FILE = "create_file"
    STATUS = "status"
    STATUS_AT = "status_at"
    ENTRIES = "entries"
    READ = "read"
    WRITE = "write"
    TRUNCATE = "truncate"
    SET_MODE = "set_mode"
    SYNC = "sync"
    RENAME = "rename"
    LINK = "link"
    REMOVE = "remove"
    REMOVE_DIRECTORY = "remove_directory"
    LOCK = "lock"
    UNLOCK = "unlock"
    FREE_SPACE = "free_space"
    CLOSE = "close"


@dataclass(frozen=True, slots=True)
class Call:
    """One call of the seam, as `ScriptedDisk` saw it.

    Attributes:
        step: The call.
        name: The entry's name: the name that the call was given, or, for a
            call on a descriptor, the name that the descriptor was opened
            under through the same wrapper, or `None`.
        target: The new name of a rename or a link, or `None`.
        file: The device and inode of the entry that a call on a descriptor
            reached, or `None` for any other call.
    """

    step: Step
    name: str | None
    target: str | None = None
    file: tuple[int, int] | None = None


class Stopped(BaseException):
    """The end of a run that a script stopped, standing for a kill at that call."""


class HoldExpiredError(AssertionError):
    """A held call was not released in time, so the test that held it failed."""


@dataclass(frozen=True, slots=True)
class Fail:
    """An action that raises `OSError` with an error number, as the system would.

    Attributes:
        number: The error number, such as `errno.ENOSPC`.
    """

    number: int


class Hold:
    """An action that holds the call until the test releases it.

    The call waits in its worker thread, so the store's task waits for it.
    A hold that is never released fails the held call after its timeout,
    so that no test can hang.
    """

    def __init__(self, *, timeout: float = 60.0) -> None:
        """Make the hold, not yet reached.

        Args:
            timeout: The longest the call waits, in seconds.
        """
        self.reached = threading.Event()
        """Set once the call is held."""
        self._released = threading.Event()
        self._timeout = timeout

    def release(self) -> None:
        """Let the held call go on, or let the call go on at once if not yet held."""
        self._released.set()

    def wait(self) -> None:
        """Hold the calling thread until the test releases it.

        Raises:
            HoldExpiredError: If the timeout passed first.
        """
        self.reached.set()
        if not self._released.wait(self._timeout):
            msg = "a held call of the disk was never released"
            raise HoldExpiredError(msg)


@dataclass(frozen=True, slots=True)
class Run:
    """An action that runs a function, as one that replaces a file.

    Attributes:
        function: What to run, with no argument; it may raise.
    """

    function: Callable[[], object]


@dataclass(frozen=True, slots=True)
class Stop:
    """An action that stops the run, as a kill at that call would."""


@dataclass(frozen=True, slots=True)
class Kill:
    """An action that ends the process with `SIGKILL`; only for a child process."""


type Action = Fail | Hold | Run | Stop | Kill
"""What a script does at its call."""


type Match = str | Callable[[str], bool] | None
"""Which entry a script's call must reach: a name, a test of the name, or any."""


@dataclass(eq=False)
class _Rule:
    step: Step
    action: Action
    nth: int
    match: Match
    after: bool
    seen: int = 0

    def matches(self, step: Step, name: str | None) -> bool:
        if step is not self.step:
            return False
        if self.match is None:
            return True
        if name is None:
            return False
        if isinstance(self.match, str):
            return name == self.match
        return self.match(name)


class ScriptedDisk:
    """A disk that records each call and acts at the calls a script names.

    Safe to use from several threads.
    """

    def __init__(self, inner: Disk, *, free_space: int | None = None) -> None:
        """Wrap a disk.

        Args:
            inner: The disk that makes the calls.
            free_space: The free space to report in place of the inner
                disk's, or `None` to report the inner disk's.
        """
        self._inner = inner
        self._free = free_space
        self._guard = threading.Lock()
        self._calls: list[Call] = []
        self._rules: list[_Rule] = []
        self._names: dict[int, str] = {}
        self._stopped = False

    @property
    def calls(self) -> list[Call]:
        """Each call so far, in order."""
        with self._guard:
            return list(self._calls)

    @property
    def stopped(self) -> bool:
        """Whether a script stopped the run."""
        with self._guard:
            return self._stopped

    def on(
        self,
        step: Step,
        action: Action,
        *,
        nth: int = 1,
        match: Match = None,
        after: bool = False,
    ) -> None:
        """Act at one call: the `nth` call of `step` from now that reaches a match.

        Args:
            step: The call.
            action: What to do there.
            nth: Which of the matching calls made from now on, from 1.
            match: Which entry the call must reach, or `None` for any.
            after: Whether to act once the call has returned, rather than
                before it is made.

        Raises:
            ValueError: If `nth` is less than 1.
        """
        if nth < 1:
            msg = "a script acts at its first matching call or a later one"
            raise ValueError(msg)
        with self._guard:
            self._rules.append(_Rule(step, action, nth, match, after))

    def open_root(self, root: Path) -> int:
        """Open the root, as the inner disk does.

        Args:
            root: The path.

        Returns:
            The descriptor.
        """
        handle = self._call(
            Step.OPEN_ROOT, root.name, None, lambda: self._inner.open_root(root)
        )
        self._remember(handle, root.name)
        return handle

    def make_root_directory(self, path: Path, mode: int) -> None:
        """Create a directory by its absolute path, as the inner disk does.

        Args:
            path: The path.
            mode: The mode.
        """
        self._call(
            Step.MAKE_ROOT_DIRECTORY,
            path.name,
            None,
            lambda: self._inner.make_root_directory(path, mode),
        )

    def open_directory(self, parent: int, name: str) -> int:
        """Open a directory, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.

        Returns:
            The descriptor.
        """
        handle = self._call(
            Step.OPEN_DIRECTORY,
            name,
            None,
            lambda: self._inner.open_directory(parent, name),
        )
        self._remember(handle, name)
        return handle

    def make_directory(self, parent: int, name: str, mode: int) -> None:
        """Create a directory, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
            mode: The mode.
        """
        self._call(
            Step.MAKE_DIRECTORY,
            name,
            None,
            lambda: self._inner.make_directory(parent, name, mode),
        )

    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        """Open an entry, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
            write: Whether to open it for writing too.

        Returns:
            The descriptor.
        """
        handle = self._call(
            Step.OPEN_FILE,
            name,
            None,
            lambda: self._inner.open_file(parent, name, write=write),
        )
        self._remember(handle, name)
        return handle

    def create_file(self, parent: int, name: str, mode: int) -> int:
        """Create a file exclusively, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
            mode: The mode.

        Returns:
            The descriptor.
        """
        handle = self._call(
            Step.CREATE_FILE,
            name,
            None,
            lambda: self._inner.create_file(parent, name, mode),
        )
        self._remember(handle, name)
        return handle

    def status(self, handle: int) -> FileStatus:
        """Say what an entry is, as the inner disk does.

        Args:
            handle: The descriptor.

        Returns:
            The status.
        """
        return self._on_handle(Step.STATUS, handle, lambda: self._inner.status(handle))

    def status_at(self, parent: int, name: str) -> FileStatus:
        """Say what an entry is without following a link, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.

        Returns:
            The status.
        """
        return self._call(
            Step.STATUS_AT, name, None, lambda: self._inner.status_at(parent, name)
        )

    def entries(self, handle: int) -> list[str]:
        """List a directory, as the inner disk does.

        Args:
            handle: The descriptor.

        Returns:
            The names.
        """
        return self._on_handle(
            Step.ENTRIES, handle, lambda: self._inner.entries(handle)
        )

    def read(self, handle: int, size: int, offset: int) -> bytes:
        """Read bytes, as the inner disk does.

        Args:
            handle: The descriptor.
            size: The most bytes.
            offset: Where to start.

        Returns:
            The bytes.
        """
        return self._on_handle(
            Step.READ, handle, lambda: self._inner.read(handle, size, offset)
        )

    def write(self, handle: int, data: bytes, offset: int) -> int:
        """Write bytes, as the inner disk does.

        Args:
            handle: The descriptor.
            data: The bytes.
            offset: Where to start.

        Returns:
            How many were written.
        """
        return self._on_handle(
            Step.WRITE, handle, lambda: self._inner.write(handle, data, offset)
        )

    def truncate(self, handle: int, length: int) -> None:
        """Set a file's length, as the inner disk does.

        Args:
            handle: The descriptor.
            length: The length.
        """
        self._on_handle(
            Step.TRUNCATE, handle, lambda: self._inner.truncate(handle, length)
        )

    def set_mode(self, handle: int, mode: int) -> None:
        """Set a mode, as the inner disk does.

        Args:
            handle: The descriptor.
            mode: The mode.
        """
        self._on_handle(
            Step.SET_MODE, handle, lambda: self._inner.set_mode(handle, mode)
        )

    def sync(self, handle: int) -> None:
        """Sync an entry, as the inner disk does.

        Args:
            handle: The descriptor.
        """
        self._on_handle(Step.SYNC, handle, lambda: self._inner.sync(handle))

    def rename(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Rename an entry, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
            target_parent: The new parent's descriptor.
            target: The new name.
        """
        self._call(
            Step.RENAME,
            name,
            target,
            lambda: self._inner.rename(parent, name, target_parent, target),
        )

    def link(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Link an entry, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
            target_parent: The new link's parent's descriptor.
            target: The new link's name.
        """
        self._call(
            Step.LINK,
            name,
            target,
            lambda: self._inner.link(parent, name, target_parent, target),
        )

    def remove(self, parent: int, name: str) -> None:
        """Remove an entry, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
        """
        self._call(Step.REMOVE, name, None, lambda: self._inner.remove(parent, name))

    def remove_directory(self, parent: int, name: str) -> None:
        """Remove a directory, as the inner disk does.

        Args:
            parent: The parent's descriptor.
            name: The name.
        """
        self._call(
            Step.REMOVE_DIRECTORY,
            name,
            None,
            lambda: self._inner.remove_directory(parent, name),
        )

    def lock(self, handle: int, *, exclusive: bool) -> None:
        """Take a lock, as the inner disk does.

        Args:
            handle: The descriptor.
            exclusive: Whether exclusively.
        """
        self._on_handle(
            Step.LOCK, handle, lambda: self._inner.lock(handle, exclusive=exclusive)
        )

    def unlock(self, handle: int) -> None:
        """Let a lock go, as the inner disk does.

        Args:
            handle: The descriptor.
        """
        self._on_handle(Step.UNLOCK, handle, lambda: self._inner.unlock(handle))

    def free_space(self, handle: int) -> int:
        """Report the free space: the fixed one, or the inner disk's.

        Args:
            handle: The descriptor.

        Returns:
            The free space.
        """
        measured = self._on_handle(
            Step.FREE_SPACE, handle, lambda: self._inner.free_space(handle)
        )
        return measured if self._free is None else self._free

    def close(self, handle: int) -> None:
        """Close a descriptor, as the inner disk does.

        Args:
            handle: The descriptor.
        """
        self._on_handle(Step.CLOSE, handle, lambda: self._inner.close(handle))
        with self._guard:
            self._names.pop(handle, None)

    def _remember(self, handle: int, name: str) -> None:
        with self._guard:
            self._names[handle] = name

    def _on_handle[T](self, step: Step, handle: int, call: Callable[[], T]) -> T:
        with self._guard:
            name = self._names.get(handle)
        if self.stopped:
            raise Stopped
        try:
            status = self._inner.status(handle)
        except OSError:
            file = None
        else:
            file = (status.device, status.inode)
        return self._call(step, name, None, call, file)

    def _call[T](
        self,
        step: Step,
        name: str | None,
        target: str | None,
        call: Callable[[], T],
        file: tuple[int, int] | None = None,
    ) -> T:
        with self._guard:
            if self._stopped:
                raise Stopped
            self._calls.append(Call(step, name, target, file))
            before: list[Action] = []
            after: list[Action] = []
            for rule in self._rules:
                if rule.matches(step, name):
                    rule.seen += 1
                    if rule.seen == rule.nth:
                        (after if rule.after else before).append(rule.action)
        for action in before:
            self._act(action)
        result = call()
        for action in after:
            self._act(action)
        return result

    def _act(self, action: Action) -> None:
        match action:
            case Fail(number):
                raise OSError(number, os.strerror(number))
            case Hold():
                action.wait()
            case Run(function):
                function()
            case Stop():
                self._stop()
            case Kill():
                os.kill(os.getpid(), signal.SIGKILL)

    def _stop(self) -> None:
        # A killed process holds no descriptor, and so no lock.
        with self._guard:
            self._stopped = True
            handles = list(self._names)
            self._names.clear()
        for handle in handles:
            with suppress(OSError):
                self._inner.close(handle)
        raise Stopped

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The one seam through which the store makes its system calls.

ADR 0037 keeps the store in one directory, and every system call that the
store makes on it passes through this module, in two layers.

**The primitives.**
`Disk` is a protocol of the system calls that the store needs, each of
them one call that raises `OSError` as the system does. They open a
directory or a file in a directory without following a link, and create
one exclusively. They read, write, truncate, and change a mode through a
descriptor; they sync, rename, link, and remove; and they take an advisory
`flock` and measure free space. `SystemDisk` makes them with `os` and
`fcntl`. The
tests pass fakes of the protocol, in memory or around `SystemDisk`, that
record each call, raise an `OSError` at a chosen call, or end the process
there (ADR 0008). A fake of the protocol is a fake of provsnap's own seam,
not a mock of a library.

**The rules.**
`StoreRoot` holds the store's open root and puts the rules of the store's
directories, files, and modes on the primitives. Every directory and file
below the root is opened one component at a time from the root's
descriptor, with `O_NOFOLLOW` and `O_CLOEXEC`, and checked with `fstat` on
its descriptor: a directory must be a directory, and a file a regular file.
A link below the root is refused, and never followed. In a private store,
the root and each directory that the store opens must be the user's own and
writable by neither group nor others; a store declared shared accepts both
write bits and any owner. The root may be reached through links in the
user's own path, which is the user's setting, and the directories above it
are not checked.

Every mode is set exactly, with `fchmod` on the new descriptor, because the
process's umask would narrow it. A new directory keeps the setgid bit that
it inherited from its parent, as `fstat` reports it after the `mkdir`, and
the store never sets one that the directory did not inherit, so that an
administrator's setgid directory passes its group on. A missing root is
created with the store's directory mode, and each missing directory above
it with mode 0700.

`StoreRoot` maps every `OSError` to a store error by its number, and names
the number by its symbolic name, such as `EIO`. `ENOSPC` and `EDQUOT`, at
any call, mean that the disk has no room for the user (`NoSpaceError`). Any
other failure to open or create is `StoreUnusableError`, and any other
failure of a call is `IoFailedError`. An entry that is missing where it may
be, a name that exists where a file is created, and a lock held elsewhere
are answers, not errors. A message names an entry by its path below the
root, which the store built from validated names, and never the root's own
location.

The primitives are synchronous, and the store calls them in worker threads,
one short call at a time (ADR 0009). A sync is the `F_FULLFSYNC` command
of `fcntl` where the platform has it, as on macOS, whose `fsync` may leave
data in the drive's cache, and `os.fsync` elsewhere; macOS stays built and
untested.
"""

import errno
import fcntl
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Protocol, Self

from provsnap._core.errors import InternalError, StoreError
from provsnap._store.errors import IoFailedError, NoSpaceError, StoreUnusableError
from provsnap._store.layout import ROOT

PARENT_MODE = 0o700
"""The mode of each missing directory above the root that the store creates."""

READ_ONLY_MODE = 0o444
"""The mode of a blob and of a snapshot's lock, in any store."""

PRIVATE_FILE_MODE = 0o600
"""The mode of a partial, an API body or a snapshot's lock being written, and
a journal, in any store."""

NO_ROOM = frozenset({errno.ENOSPC, errno.EDQUOT})
"""The error numbers that mean that the disk has no room for the user."""

_WRITTEN_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH
_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# POSIX leaves opening a FIFO undefined for some modes, and opening one for
# reading blocks until a writer comes; with `O_NONBLOCK` the open returns at
# once and the check that follows refuses it. On a regular file the flag
# changes nothing.
_FILE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CREATE_FLAGS = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _full_sync_command() -> int | None:
    # CPython defines `fcntl.F_FULLFSYNC` only where the system's headers do,
    # as on macOS.
    command = getattr(fcntl, "F_FULLFSYNC", None)
    return command if isinstance(command, int) else None


_FULL_SYNC = _full_sync_command()


class FileKind(StrEnum):
    """What an entry of a directory is."""

    DIRECTORY = "directory"
    REGULAR = "regular"
    LINK = "link"
    """A symbolic link, which the store never follows below its root."""
    OTHER = "other"
    """Anything else: a FIFO, a socket, or a device."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FileStatus:
    """What `fstat` or `lstat` says of an entry, as far as the store needs it.

    Attributes:
        kind: What the entry is.
        mode: Its permission bits, with the setuid, setgid, and sticky bits.
        owner: The user ID of its owner.
        size: Its size in bytes.
        device: The device that holds it.
        inode: Its inode on that device.
        modified_ns: The time of its last change, in nanoseconds since the
            epoch.
        links: How many hard links name it.
    """

    kind: FileKind
    mode: int
    owner: int
    size: int
    device: int
    inode: int
    modified_ns: int
    links: int

    @classmethod
    def of(cls, result: os.stat_result) -> Self:
        """Read what the store needs from the result of `os.stat`.

        Args:
            result: The result.

        Returns:
            The status.
        """
        return cls(
            kind=_kind(result.st_mode),
            mode=stat.S_IMODE(result.st_mode),
            owner=result.st_uid,
            size=result.st_size,
            device=result.st_dev,
            inode=result.st_ino,
            modified_ns=result.st_mtime_ns,
            links=result.st_nlink,
        )


def _kind(mode: int) -> FileKind:
    if stat.S_ISDIR(mode):
        return FileKind.DIRECTORY
    if stat.S_ISREG(mode):
        return FileKind.REGULAR
    if stat.S_ISLNK(mode):
        return FileKind.LINK
    return FileKind.OTHER


class Disk(Protocol):
    """The store's system calls, each one call that raises `OSError` as the system does.

    A name is one entry of the directory that a descriptor holds open, never
    a path with a slash. No call follows a link at its last component, except
    `open_root`, whose path is the user's setting.
    """

    def open_root(self, root: Path) -> int:
        """Open a directory by its absolute path, following links.

        Args:
            root: The path.

        Returns:
            The directory's descriptor.
        """
        ...

    def make_root_directory(self, path: Path, mode: int) -> None:
        """Create a directory by its absolute path, with a mode the umask narrows.

        Args:
            path: The path, whose parent must exist.
            mode: The mode to create it with.
        """
        ...

    def open_directory(self, parent: int, name: str) -> int:
        """Open a directory in a directory, with `O_NOFOLLOW` and `O_DIRECTORY`.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its descriptor.
        """
        ...

    def make_directory(self, parent: int, name: str, mode: int) -> None:
        """Create a directory in a directory, with a mode the umask narrows.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name.
            mode: The mode to create it with.
        """
        ...

    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        """Open an entry of a directory, with `O_NOFOLLOW` and `O_NONBLOCK`.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
            write: Whether to open it for reading and writing, rather than for
                reading only.

        Returns:
            Its descriptor.
        """
        ...

    def create_file(self, parent: int, name: str, mode: int) -> int:
        """Create a file exclusively, with `O_CREAT`, `O_EXCL`, and `O_NOFOLLOW`.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name, which must not exist, as a link or anything else.
            mode: The mode to create it with, which the umask narrows.

        Returns:
            Its descriptor, open for reading and writing.
        """
        ...

    def status(self, handle: int) -> FileStatus:
        """Say what an open descriptor's entry is, with `fstat`.

        Args:
            handle: The descriptor.

        Returns:
            Its status.
        """
        ...

    def status_at(self, parent: int, name: str) -> FileStatus:
        """Say what an entry of a directory is, without following a link.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its status.
        """
        ...

    def entries(self, handle: int) -> list[str]:
        """List the names in a directory, in any order.

        Args:
            handle: The directory's descriptor.

        Returns:
            Each name, without `.` and `..`.
        """
        ...

    def read(self, handle: int, size: int, offset: int) -> bytes:
        """Read bytes at an offset, with `pread`.

        Args:
            handle: The file's descriptor.
            size: The most bytes to read.
            offset: Where to start.

        Returns:
            The bytes, fewer than `size` at the end of the file.
        """
        ...

    def write(self, handle: int, data: bytes, offset: int) -> int:
        """Write bytes at an offset, with `pwrite`.

        Args:
            handle: The file's descriptor.
            data: The bytes.
            offset: Where to start.

        Returns:
            How many bytes were written, which may be fewer than given, but
            at least one when `data` is not empty.
        """
        ...

    def truncate(self, handle: int, length: int) -> None:
        """Make a file a given length, with `ftruncate`.

        Args:
            handle: The file's descriptor.
            length: The length in bytes.
        """
        ...

    def set_mode(self, handle: int, mode: int) -> None:
        """Set an entry's mode exactly, with `fchmod`.

        Args:
            handle: The entry's descriptor.
            mode: The mode.
        """
        ...

    def sync(self, handle: int) -> None:
        """Make a file or a directory durable.

        Args:
            handle: The entry's descriptor.
        """
        ...

    def rename(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Rename an entry, replacing a file under the new name.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory to move it to.
            target: Its new name.
        """
        ...

    def link(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Make a hard link to an entry, without following a link.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory of the new link.
            target: The new link's name, which must not exist.
        """
        ...

    def remove(self, parent: int, name: str) -> None:
        """Remove an entry that is not a directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
        """
        ...

    def remove_directory(self, parent: int, name: str) -> None:
        """Remove an empty directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
        """
        ...

    def lock(self, handle: int, *, exclusive: bool) -> None:
        """Take an advisory `flock` without waiting, or change the one held.

        Args:
            handle: The descriptor, whose open file holds the lock.
            exclusive: Whether to take it exclusively, rather than shared.

        Raises:
            BlockingIOError: If another open file holds a lock that excludes
                this one.
        """
        ...

    def unlock(self, handle: int) -> None:
        """Let an advisory `flock` go.

        Args:
            handle: The descriptor whose open file holds it.
        """
        ...

    def free_space(self, handle: int) -> int:
        """Measure the free space where an entry lies.

        Args:
            handle: The entry's descriptor.

        Returns:
            The bytes that the user may still write, `f_bavail` times
            `f_frsize`.
        """
        ...

    def close(self, handle: int) -> None:
        """Close a descriptor.

        Args:
            handle: The descriptor.
        """
        ...


class SystemDisk:
    """The store's system calls, made with `os` and `fcntl`.

    It keeps no state, so one object may serve every thread of a process.
    """

    def __init__(self, *, full_sync: int | None = _FULL_SYNC) -> None:
        """Make the system calls of this platform.

        Args:
            full_sync: The `fcntl` command that makes a sync durable on the
                drive, `F_FULLFSYNC` where the platform has it, or `None` to
                sync with `os.fsync`.
        """
        self._full_sync = full_sync

    def open_root(self, root: Path) -> int:
        """Open a directory by its absolute path, following links.

        Args:
            root: The path.

        Returns:
            The directory's descriptor.
        """
        return os.open(root, _ROOT_FLAGS)

    def make_root_directory(self, path: Path, mode: int) -> None:
        """Create a directory by its absolute path, with a mode the umask narrows.

        Args:
            path: The path, whose parent must exist.
            mode: The mode to create it with.
        """
        path.mkdir(mode)

    def open_directory(self, parent: int, name: str) -> int:
        """Open a directory in a directory, with `O_NOFOLLOW` and `O_DIRECTORY`.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its descriptor.
        """
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)

    def make_directory(self, parent: int, name: str, mode: int) -> None:
        """Create a directory in a directory, with a mode the umask narrows.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name.
            mode: The mode to create it with.
        """
        os.mkdir(name, mode, dir_fd=parent)

    def open_file(self, parent: int, name: str, *, write: bool) -> int:
        """Open an entry of a directory, with `O_NOFOLLOW` and `O_NONBLOCK`.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
            write: Whether to open it for reading and writing.

        Returns:
            Its descriptor.
        """
        access = os.O_RDWR if write else os.O_RDONLY
        return os.open(name, access | _FILE_FLAGS, dir_fd=parent)

    def create_file(self, parent: int, name: str, mode: int) -> int:
        """Create a file exclusively, with `O_CREAT`, `O_EXCL`, and `O_NOFOLLOW`.

        Args:
            parent: The descriptor of the directory that will hold it.
            name: Its name.
            mode: The mode to create it with, which the umask narrows.

        Returns:
            Its descriptor, open for reading and writing.
        """
        return os.open(name, _CREATE_FLAGS, mode, dir_fd=parent)

    def status(self, handle: int) -> FileStatus:
        """Say what an open descriptor's entry is, with `fstat`.

        Args:
            handle: The descriptor.

        Returns:
            Its status.
        """
        return FileStatus.of(os.fstat(handle))

    def status_at(self, parent: int, name: str) -> FileStatus:
        """Say what an entry of a directory is, without following a link.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.

        Returns:
            Its status.
        """
        return FileStatus.of(os.stat(name, dir_fd=parent, follow_symlinks=False))

    def entries(self, handle: int) -> list[str]:
        """List the names in a directory, in any order.

        Args:
            handle: The directory's descriptor.

        Returns:
            Each name, without `.` and `..`.
        """
        return os.listdir(handle)

    def read(self, handle: int, size: int, offset: int) -> bytes:
        """Read bytes at an offset, with `pread`.

        Args:
            handle: The file's descriptor.
            size: The most bytes to read.
            offset: Where to start.

        Returns:
            The bytes, fewer than `size` at the end of the file.
        """
        return os.pread(handle, size, offset)

    def write(self, handle: int, data: bytes, offset: int) -> int:
        """Write bytes at an offset, with `pwrite`.

        Args:
            handle: The file's descriptor.
            data: The bytes.
            offset: Where to start.

        Returns:
            How many bytes were written.
        """
        return os.pwrite(handle, data, offset)

    def truncate(self, handle: int, length: int) -> None:
        """Make a file a given length, with `ftruncate`.

        Args:
            handle: The file's descriptor.
            length: The length in bytes.
        """
        os.ftruncate(handle, length)

    def set_mode(self, handle: int, mode: int) -> None:
        """Set an entry's mode exactly, with `fchmod`.

        Args:
            handle: The entry's descriptor.
            mode: The mode.
        """
        os.fchmod(handle, mode)

    def sync(self, handle: int) -> None:
        """Make an entry durable, with `F_FULLFSYNC` where there is one.

        Args:
            handle: The entry's descriptor, a file's or a directory's.
        """
        if self._full_sync is None:
            os.fsync(handle)
        else:
            fcntl.fcntl(handle, self._full_sync)

    def rename(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Rename an entry, replacing a file under the new name.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory to move it to.
            target: Its new name.
        """
        os.rename(name, target, src_dir_fd=parent, dst_dir_fd=target_parent)

    def link(self, parent: int, name: str, target_parent: int, target: str) -> None:
        """Make a hard link to an entry, without following a link.

        Args:
            parent: The descriptor of the directory that holds the entry.
            name: Its name.
            target_parent: The descriptor of the directory of the new link.
            target: The new link's name.
        """
        os.link(
            name,
            target,
            src_dir_fd=parent,
            dst_dir_fd=target_parent,
            follow_symlinks=False,
        )

    def remove(self, parent: int, name: str) -> None:
        """Remove an entry that is not a directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
        """
        os.unlink(name, dir_fd=parent)

    def remove_directory(self, parent: int, name: str) -> None:
        """Remove an empty directory.

        Args:
            parent: The descriptor of the directory that holds it.
            name: Its name.
        """
        os.rmdir(name, dir_fd=parent)

    def lock(self, handle: int, *, exclusive: bool) -> None:
        """Take an advisory `flock` without waiting, or change the one held.

        Args:
            handle: The descriptor, whose open file holds the lock.
            exclusive: Whether to take it exclusively, rather than shared.
        """
        kind = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(handle, kind | fcntl.LOCK_NB)

    def unlock(self, handle: int) -> None:
        """Let an advisory `flock` go.

        Args:
            handle: The descriptor whose open file holds it.
        """
        fcntl.flock(handle, fcntl.LOCK_UN)

    def free_space(self, handle: int) -> int:
        """Measure the free space where an entry lies.

        Args:
            handle: The entry's descriptor.

        Returns:
            The bytes that the user may still write.
        """
        measure = os.fstatvfs(handle)
        return measure.f_bavail * measure.f_frsize

    def close(self, handle: int) -> None:
        """Close a descriptor.

        Args:
            handle: The descriptor.
        """
        os.close(handle)


class _Verb(StrEnum):
    # What a call does to an entry, as a message words it.
    OPEN = "opened"
    CREATE = "created"
    EXAMINE = "examined"
    LIST = "listed"
    READ = "read"
    WRITE = "written"
    TRUNCATE = "truncated"
    SET_MODE = "given its mode"
    SYNC = "synced"
    RENAME = "renamed"
    LINK = "linked"
    REMOVE = "removed"
    LOCK = "locked"
    UNLOCK = "unlocked"
    MEASURE = "measured for free space"
    CLOSE = "closed"


def describe(path: PurePosixPath) -> str:
    """Name an entry of the store for a message.

    Args:
        path: The entry's path below the root, as `provsnap._store.layout`
            builds it, or `ROOT` for the root.

    Returns:
        `the store's root`, or `the store's` and the path.
    """
    if path == ROOT:
        return "the store's root"
    return f"the store's {path.as_posix()}"


def error_name(error: OSError) -> str:
    """Name a system error by its symbolic name, such as `ENOSPC`.

    The name is a token from a closed list, unlike the system's own message,
    which changes with its language.

    Args:
        error: The error.

    Returns:
        The symbolic name of its number.
    """
    return errno.errorcode.get(error.errno or -1, "an unknown error")


def _failure(
    verb: _Verb,
    path: PurePosixPath,
    error: OSError,
    target: PurePosixPath | None = None,
) -> StoreError:
    name = error_name(error)
    subject = describe(path)
    if target is not None:
        subject = f"{subject} cannot be {verb} to {target.as_posix()}"
    else:
        subject = f"{subject} cannot be {verb}"
    if error.errno in NO_ROOM:
        return NoSpaceError(f"{subject}: the disk has no room ({name})")
    if verb in {_Verb.OPEN, _Verb.CREATE}:
        return StoreUnusableError(f"{subject} ({name})")
    return IoFailedError(f"{subject} ({name})")


def _link_refused(path: PurePosixPath) -> StoreUnusableError:
    return StoreUnusableError(
        f"{describe(path)} is a link, which the store never follows"
    )


def _not_directory(path: PurePosixPath) -> StoreUnusableError:
    return StoreUnusableError(f"{describe(path)} is not a directory")


def _not_regular(path: PurePosixPath) -> StoreUnusableError:
    return StoreUnusableError(f"{describe(path)} is not a regular file")


@dataclass(frozen=True, slots=True, kw_only=True)
class Access:
    """Who uses the store, and whether it is declared shared.

    The two decide what the store accepts and the modes it gives what it
    creates.

    Attributes:
        user: The user who runs provsnap, by user ID, as `os.geteuid` gives
            it, or another in a test.
        shared: Whether a setting declares the store shared, so that it
            accepts directories that its group or others can write, whoever
            owns them.
    """

    user: int
    shared: bool = False

    @property
    def directory_mode(self) -> int:
        """The mode of a root that the store creates, and of each directory below."""
        return 0o770 if self.shared else 0o700

    @property
    def common_mode(self) -> int:
        """The mode of `catalog.sqlite`, its side files, and `store.lock`.

        A rebuild's new catalog takes it too, since it becomes the catalog.
        """
        return 0o660 if self.shared else 0o600


@dataclass(frozen=True, slots=True)
class OpenedDirectory:
    """A directory below the root that a walk opened.

    Attributes:
        handle: Its descriptor, which the caller closes.
        created: The path of each directory that the walk created on the way,
            the directory itself included, from the one nearest the root.
    """

    handle: int
    created: tuple[PurePosixPath, ...]


class StoreRoot:
    """The store's root, open, and the rules of what the store opens below it.

    Each method maps an `OSError` to a store error as the module says. A
    method that opens a descriptor hands it to its caller, who closes it
    with `close_handle`; on a failure, the method closes what it opened.
    """

    def __init__(self, disk: Disk, handle: int, access: Access) -> None:
        """Use a root that is already open and checked.

        Args:
            disk: The system calls.
            handle: The root's descriptor, which the object now owns.
            access: Who uses the store, and whether it is declared shared.
        """
        self._disk = disk
        self._handle = handle
        self._access = access

    @classmethod
    def open(cls, disk: Disk, root: Path, access: Access) -> Self:
        """Open the store's root, creating it when it is missing, and check it.

        Args:
            disk: The system calls.
            root: The root's absolute path, as
                `provsnap._store.layout.store_location` gives it.
            access: Who uses the store, and whether it is declared shared.

        Returns:
            The open root.

        Raises:
            InternalError: If `root` is not an absolute path.
            StoreUnusableError: If the root cannot be created or opened, or
                is not a directory, or, in a private store, is not the user's
                own or can be written by group or others.
            NoSpaceError: If the disk has no room for the root.
            IoFailedError: If any other call fails.
        """
        if not isinstance(root, Path) or not root.is_absolute():
            msg = "the store's root must be an absolute path"
            raise InternalError(msg)
        handle = _open_root(disk, root)
        if handle is None:
            created = _make_root(disk, root)
            handle = _open_root(disk, root)
            if handle is None and created:
                msg = f"{describe(ROOT)} was removed as it was created"
                raise StoreUnusableError(msg)
            if handle is None:
                # Its name exists, since it could not be made, and yet it
                # leads nowhere: a link whose target is missing does that.
                msg = (
                    f"{describe(ROOT)} cannot be opened (ENOENT): its path exists"
                    " and leads to nothing, as a link to a missing directory does"
                )
                raise StoreUnusableError(msg)
        else:
            created = False
        store = cls(disk, handle, access)
        with _ClosedOnFailure(store.close):
            if created:
                store._set_directory_mode(handle, ROOT)
            store.check_directory(store.status(handle, ROOT), ROOT)
        return store

    @property
    def disk(self) -> Disk:
        """The system calls."""
        return self._disk

    @property
    def handle(self) -> int:
        """The root's descriptor, which the object owns."""
        return self._handle

    @property
    def access(self) -> Access:
        """Who uses the store, and whether it is declared shared."""
        return self._access

    def close(self) -> None:
        """Close the root's descriptor.

        Raises:
            IoFailedError: If the system fails to close it.
        """
        self.close_handle(self._handle, ROOT)

    def directory(self, path: PurePosixPath, *, create: bool) -> OpenedDirectory | None:
        """Open a directory below the root, one component at a time, and check each.

        Args:
            path: The directory's path below the root, as
                `provsnap._store.layout` builds it.
            create: Whether to create each missing directory on the way, with
                the store's directory mode.

        Returns:
            The open directory, with the directories that the walk created,
            or `None` when one is missing and `create` is false.

        Raises:
            InternalError: If `path` is not a path below the root.
            StoreUnusableError: If a component is a link, is not a directory,
                cannot be opened or created, or fails the checks of a private
                store.
            NoSpaceError: If the disk has no room for a new directory.
            IoFailedError: If any other call fails.
        """
        parts = _parts(path)
        created: list[PurePosixPath] = []
        # The descriptor of the directory reached so far, which the walk
        # closes on every path but the one that hands it to the caller. A
        # descriptor is closed once, even when its close fails, since another
        # thread may already have its number again.
        parent = self._handle
        current = ROOT
        try:
            for part in parts:
                child = current / part
                opened = self._open_directory(parent, child)
                if opened is None and not create:
                    return None
                if opened is None:
                    opened, made = self._make_directory(parent, child)
                    if made:
                        created.append(child)
                handle = opened
                with _ClosedOnFailure(partial(self._disk.close, handle)):
                    self.check_directory(self.status(handle, child), child)
                previous, previous_path = parent, current
                parent, current = handle, child
                if previous != self._handle:
                    self.close_handle(previous, previous_path)
            result = OpenedDirectory(parent, tuple(created))
            parent = self._handle
            return result
        finally:
            if parent != self._handle:
                with suppress(OSError):
                    self._disk.close(parent)

    def open_file(
        self,
        parent: int,
        path: PurePosixPath,
        *,
        write: bool = False,
        owned: bool = False,
    ) -> int | None:
        """Open a file below the root, without following a link, and check it.

        Args:
            parent: The descriptor of the file's directory, `handle` for the
                root.
            path: The file's path below the root.
            write: Whether to open it for reading and writing.
            owned: Whether a private store also requires it to be the user's
                own and writable by neither group nor others, as the catalog
                must be.

        Returns:
            The file's descriptor, or `None` when it is missing.

        Raises:
            InternalError: If `path` is not a path below the root.
            StoreUnusableError: If it is a link or not a regular file, cannot
                be opened, or fails the check that `owned` asks for.
            IoFailedError: If any other call fails.
        """
        name = _parts(path)[-1]
        try:
            handle = self._disk.open_file(parent, name, write=write)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _link_refused(path) from error
            if error.errno == errno.EISDIR:
                raise _not_regular(path) from error
            raise _failure(_Verb.OPEN, path, error) from error
        with _ClosedOnFailure(lambda: self._disk.close(handle)):
            self.check_file(self.status(handle, path), path, owned=owned)
        return handle

    def create_file(
        self,
        parent: int,
        path: PurePosixPath,
        mode: int,
        *,
        remove_on_failure: bool = False,
    ) -> int | None:
        """Create a file below the root exclusively, with an exact mode.

        Exclusive creation fails on any entry under the name, a link
        included, whose target it leaves untouched. A file whose mode cannot
        be set is left in place unless `remove_on_failure` asks for it to be
        removed before the failure is raised.

        Args:
            parent: The descriptor of the file's directory, `handle` for the
                root.
            path: The file's path below the root.
            mode: Its mode, which is set exactly whatever the umask.
            remove_on_failure: Whether to remove the file when its mode
                cannot be set, which a caller asks only for a name that no
                other process can know, such as a drawn temporary name or a
                journal in a run's new directory. A fixed name, such as
                `store.lock` or the catalog, is never removed so, because
                another process may have opened the file since its creation,
                and would go on with a file that no longer has the name.

        Returns:
            The file's descriptor, open for reading and writing, or `None`
            when the name exists.

        Raises:
            InternalError: If `path` is not a path below the root.
            StoreUnusableError: If it cannot be created.
            NoSpaceError: If the disk has no room for it.
            IoFailedError: If its mode cannot be set.
        """
        name = _parts(path)[-1]
        try:
            handle = self._disk.create_file(parent, name, mode)
        except FileExistsError:
            return None
        except OSError as error:
            raise _failure(_Verb.CREATE, path, error) from error
        with _ClosedOnFailure(lambda: self._disk.close(handle)):
            try:
                self.set_mode(handle, path, mode)
            except StoreError:
                # A failure to remove it is passed over, so that the mode's
                # own failure goes on.
                if remove_on_failure:
                    with suppress(OSError):
                        self._disk.remove(parent, name)
                raise
        return handle

    def check_directory(self, status: FileStatus, path: PurePosixPath) -> None:
        """Refuse an entry that is not a directory the store may use.

        Args:
            status: What `fstat` or `lstat` says of it.
            path: Its path below the root, or `ROOT`.

        Raises:
            StoreUnusableError: If it is a link or not a directory, or, in a
                private store, is not the user's own or can be written by
                group or others.
        """
        if status.kind is FileKind.LINK:
            raise _link_refused(path)
        if status.kind is not FileKind.DIRECTORY:
            raise _not_directory(path)
        self._check_owner(status, path)

    def check_file(
        self, status: FileStatus, path: PurePosixPath, *, owned: bool = False
    ) -> None:
        """Refuse an entry that is not a file the store may use.

        Args:
            status: What `fstat` or `lstat` says of it.
            path: Its path below the root.
            owned: Whether a private store also requires it to be the user's
                own and writable by neither group nor others.

        Raises:
            StoreUnusableError: If it is a link or not a regular file, or fails
                the check that `owned` asks for.
        """
        if status.kind is FileKind.LINK:
            raise _link_refused(path)
        if status.kind is not FileKind.REGULAR:
            raise _not_regular(path)
        if owned:
            self._check_owner(status, path)

    def status(self, handle: int, path: PurePosixPath) -> FileStatus:
        """Say what an open entry is, with `fstat`.

        Args:
            handle: Its descriptor.
            path: Its path below the root, or `ROOT`.

        Returns:
            Its status.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            return self._disk.status(handle)
        except OSError as error:
            raise _failure(_Verb.EXAMINE, path, error) from error

    def status_at(self, parent: int, path: PurePosixPath) -> FileStatus | None:
        """Say what an entry is, without following a link, with `lstat`.

        Args:
            parent: The descriptor of the entry's directory.
            path: Its path below the root.

        Returns:
            Its status, or `None` when it is missing.

        Raises:
            IoFailedError: If the call fails otherwise.
        """
        name = _parts(path)[-1]
        try:
            return self._disk.status_at(parent, name)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise _failure(_Verb.EXAMINE, path, error) from error

    def entries(self, handle: int, path: PurePosixPath) -> tuple[str, ...]:
        """List the names in a directory, sorted, as the system gives them.

        A name is data from the disk: a caller builds a path from it only
        through `provsnap._store.layout`, which checks its grammar.

        Args:
            handle: The directory's descriptor.
            path: Its path below the root, or `ROOT`.

        Returns:
            Each name, sorted.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            return tuple(sorted(self._disk.entries(handle)))
        except OSError as error:
            raise _failure(_Verb.LIST, path, error) from error

    def read(self, handle: int, path: PurePosixPath, size: int, offset: int) -> bytes:
        """Read bytes of a file at an offset.

        Args:
            handle: The file's descriptor.
            path: Its path below the root.
            size: The most bytes to read.
            offset: Where to start.

        Returns:
            The bytes, fewer than `size` at the end of the file.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            return self._disk.read(handle, size, offset)
        except OSError as error:
            raise _failure(_Verb.READ, path, error) from error

    def write(self, handle: int, path: PurePosixPath, data: bytes, offset: int) -> None:
        """Write every byte given into a file at an offset.

        Args:
            handle: The file's descriptor.
            path: Its path below the root.
            data: The bytes.
            offset: Where to start.

        Raises:
            NoSpaceError: If the disk has no room for them.
            IoFailedError: If a call fails otherwise, or writes no byte of
                those it is given, which would leave the loop with no end.
        """
        written = 0
        while written < len(data):
            try:
                count = self._disk.write(handle, data[written:], offset + written)
            except OSError as error:
                raise _failure(_Verb.WRITE, path, error) from error
            if count < 1:
                msg = f"{describe(path)} cannot be written (no byte was written)"
                raise IoFailedError(msg)
            written += count

    def truncate(self, handle: int, path: PurePosixPath, length: int) -> None:
        """Make a file a given length.

        Args:
            handle: The file's descriptor.
            path: Its path below the root.
            length: The length in bytes.

        Raises:
            NoSpaceError: If the disk has no room for it.
            IoFailedError: If the call fails otherwise.
        """
        try:
            self._disk.truncate(handle, length)
        except OSError as error:
            raise _failure(_Verb.TRUNCATE, path, error) from error

    def set_mode(self, handle: int, path: PurePosixPath, mode: int) -> None:
        """Set an entry's mode exactly.

        Args:
            handle: The entry's descriptor.
            path: Its path below the root, or `ROOT`.
            mode: The mode.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            self._disk.set_mode(handle, mode)
        except OSError as error:
            raise _failure(_Verb.SET_MODE, path, error) from error

    def sync(self, handle: int, path: PurePosixPath) -> None:
        """Make a file or a directory durable.

        Args:
            handle: The entry's descriptor.
            path: Its path below the root, or `ROOT`.

        Raises:
            NoSpaceError: If the disk has no room to sync it.
            IoFailedError: If the call fails otherwise.
        """
        try:
            self._disk.sync(handle)
        except OSError as error:
            raise _failure(_Verb.SYNC, path, error) from error

    def rename(
        self,
        parent: int,
        path: PurePosixPath,
        target_parent: int,
        target: PurePosixPath,
    ) -> None:
        """Rename an entry below the root, replacing a file under the new name.

        Args:
            parent: The descriptor of the entry's directory.
            path: Its path below the root.
            target_parent: The descriptor of the new name's directory.
            target: The new path below the root.

        Raises:
            NoSpaceError: If the disk has no room for the new name.
            IoFailedError: If the call fails otherwise, as across file
                systems.
        """
        name, new_name = _parts(path)[-1], _parts(target)[-1]
        try:
            self._disk.rename(parent, name, target_parent, new_name)
        except OSError as error:
            raise _failure(_Verb.RENAME, path, error, target) from error

    def link(
        self,
        parent: int,
        path: PurePosixPath,
        target_parent: int,
        target: PurePosixPath,
    ) -> bool:
        """Make a hard link to an entry below the root, without following a link.

        Args:
            parent: The descriptor of the entry's directory.
            path: Its path below the root.
            target_parent: The descriptor of the new link's directory.
            target: The new link's path below the root.

        Returns:
            `True` once the link is made; `False` when the new name exists.

        Raises:
            NoSpaceError: If the disk has no room for the new name.
            IoFailedError: If the call fails otherwise.
        """
        name, new_name = _parts(path)[-1], _parts(target)[-1]
        try:
            self._disk.link(parent, name, target_parent, new_name)
        except FileExistsError:
            return False
        except OSError as error:
            raise _failure(_Verb.LINK, path, error, target) from error
        return True

    def remove(self, parent: int, path: PurePosixPath) -> bool:
        """Remove an entry below the root that is not a directory.

        Args:
            parent: The descriptor of the entry's directory.
            path: Its path below the root.

        Returns:
            `True` once it is removed; `False` when it was missing.

        Raises:
            IoFailedError: If the call fails otherwise.
        """
        name = _parts(path)[-1]
        try:
            self._disk.remove(parent, name)
        except FileNotFoundError:
            return False
        except OSError as error:
            raise _failure(_Verb.REMOVE, path, error) from error
        return True

    def remove_directory(self, parent: int, path: PurePosixPath) -> bool:
        """Remove an empty directory below the root.

        Args:
            parent: The descriptor of the directory that holds it.
            path: Its path below the root.

        Returns:
            `True` once it is removed; `False` when it was missing.

        Raises:
            IoFailedError: If the call fails otherwise, as when it is not
                empty.
        """
        name = _parts(path)[-1]
        try:
            self._disk.remove_directory(parent, name)
        except FileNotFoundError:
            return False
        except OSError as error:
            raise _failure(_Verb.REMOVE, path, error) from error
        return True

    def lock(self, handle: int, path: PurePosixPath, *, exclusive: bool) -> bool:
        """Take an advisory `flock` on an open file without waiting.

        Args:
            handle: The file's descriptor.
            path: Its path below the root.
            exclusive: Whether to take it exclusively, rather than shared.

        Returns:
            `True` once the lock is held; `False` when another open file
            holds a lock that excludes it.

        Raises:
            IoFailedError: If the call fails otherwise.
        """
        try:
            self._disk.lock(handle, exclusive=exclusive)
        except BlockingIOError:
            return False
        except OSError as error:
            raise _failure(_Verb.LOCK, path, error) from error
        return True

    def unlock(self, handle: int, path: PurePosixPath) -> None:
        """Let an advisory `flock` go.

        Args:
            handle: The file's descriptor.
            path: Its path below the root.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            self._disk.unlock(handle)
        except OSError as error:
            raise _failure(_Verb.UNLOCK, path, error) from error

    def free_space(self, handle: int, path: PurePosixPath) -> int:
        """Measure the bytes that the user may still write where an entry lies.

        Args:
            handle: The entry's descriptor.
            path: Its path below the root, or `ROOT`.

        Returns:
            The free space in bytes.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            return self._disk.free_space(handle)
        except OSError as error:
            raise _failure(_Verb.MEASURE, path, error) from error

    def close_handle(self, handle: int, path: PurePosixPath) -> None:
        """Close a descriptor that a method of the object opened.

        Args:
            handle: The descriptor.
            path: Its entry's path below the root, or `ROOT`.

        Raises:
            IoFailedError: If the call fails.
        """
        try:
            self._disk.close(handle)
        except OSError as error:
            raise _failure(_Verb.CLOSE, path, error) from error

    def _open_directory(self, parent: int, path: PurePosixPath) -> int | None:
        try:
            return self._disk.open_directory(parent, path.name)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP or (
                error.errno == errno.ENOTDIR and self._is_link(parent, path)
            ):
                raise _link_refused(path) from error
            if error.errno == errno.ENOTDIR:
                raise _not_directory(path) from error
            raise _failure(_Verb.OPEN, path, error) from error

    def _is_link(self, parent: int, path: PurePosixPath) -> bool:
        # Linux refuses a link that `O_DIRECTORY` and `O_NOFOLLOW` meet with
        # `ENOTDIR`, as it refuses a file, so the message asks `lstat` which
        # one it is.
        try:
            return self._disk.status_at(parent, path.name).kind is FileKind.LINK
        except OSError:
            return False

    def _make_directory(self, parent: int, path: PurePosixPath) -> tuple[int, bool]:
        # Another process may create the directory first, and then it is
        # taken as it is, once it passes its checks.
        try:
            self._disk.make_directory(parent, path.name, self._access.directory_mode)
        except FileExistsError:
            made = False
        except OSError as error:
            raise _failure(_Verb.CREATE, path, error) from error
        else:
            made = True
        handle = self._open_directory(parent, path)
        if handle is None:
            msg = f"{describe(path)} was removed as it was created"
            raise StoreUnusableError(msg)
        if made:
            with _ClosedOnFailure(lambda: self._disk.close(handle)):
                self._set_directory_mode(handle, path)
        return handle, made

    def _set_directory_mode(self, handle: int, path: PurePosixPath) -> None:
        # The setgid bit that the new directory inherited stays, and no other
        # is added.
        inherited = self.status(handle, path).mode & stat.S_ISGID
        self.set_mode(handle, path, self._access.directory_mode | inherited)

    def _check_owner(self, status: FileStatus, path: PurePosixPath) -> None:
        if self._access.shared:
            return
        if status.owner != self._access.user:
            msg = (
                f"{describe(path)} is not the user's own: it belongs to user"
                f" {status.owner}, and provsnap runs as user {self._access.user}"
            )
            raise StoreUnusableError(msg)
        if status.mode & _WRITTEN_BY_OTHERS:
            msg = (
                f"{describe(path)} can be written by users other than its owner,"
                f" and the store is not declared shared: its mode is"
                f" {status.mode:04o}"
            )
            raise StoreUnusableError(msg)


class _ClosedOnFailure:
    # Runs a cleanup when its block raises, passing over a failure of the
    # cleanup itself, so that the block's error is the one that goes on.

    def __init__(self, cleanup: Callable[[], object]) -> None:
        self._cleanup = cleanup

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        if kind is not None:
            with suppress(OSError, StoreError):
                self._cleanup()


def _parts(path: PurePosixPath) -> tuple[str, ...]:
    # A path below the root, as the layout builds it: relative, with one name
    # or more, and no `..`.
    if (
        type(path) is not PurePosixPath
        or path.is_absolute()
        or not path.parts
        or ".." in path.parts
    ):
        msg = "a path below the store's root is relative, with no '..'"
        raise InternalError(msg)
    return path.parts


def _open_root(disk: Disk, root: Path) -> int | None:
    try:
        return disk.open_root(root)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _failure(_Verb.OPEN, ROOT, error) from error


def _make_root(disk: Disk, root: Path) -> bool:
    # Like `os.makedirs`, but each missing directory above the root gets mode
    # 0700, and a directory that another process creates first is taken as it
    # is. Returns whether this call created the root itself.
    try:
        answer = _made(disk, root)
        if answer is not False:
            return answer is True
        missing = [root]
        path = root.parent
        while _made(disk, path) is False and path.parent != path:
            missing.append(path)
            path = path.parent
        made = False
        # The root comes last, so `made` ends as the root's own answer.
        for directory in reversed(missing):
            made = _made(disk, directory) is True
    except OSError as error:
        raise _failure(_Verb.CREATE, ROOT, error) from error
    return made


def _made(disk: Disk, path: Path) -> bool | None:
    # `True` when this call made the directory, `None` when it exists, and
    # `False` when its parent is missing.
    try:
        disk.make_root_directory(path, PARENT_MODE)
    except FileExistsError:
        return None
    except FileNotFoundError:
        return False
    return True

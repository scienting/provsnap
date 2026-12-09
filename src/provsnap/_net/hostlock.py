# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The per-user host-lock files, which hold each limit group's stored time.

ADR 0063 shares the rate of each limit group among every provsnap process of
one user on one machine, whatever store each one uses. Each group has one
file in the user's host-lock directory, and the file holds one thing: the
group's stored time, the earliest wall-clock time, in UTC, at which the
group's next request may start. Every process of the user reads and moves
it, and a pause that one of them earns is written there as well, so every
run of the user waits it out (ADR 0064).

**The lock.**
The lock is an advisory `flock` on the file, held only while one process
reads the stored time and writes it back. `HostLockFiles.update` opens the
file anew on each call, takes the lock without blocking, hands the stored
time to a function that returns the new one, writes that back, and lets the
lock go. A `flock` belongs to the open file, so opening the file anew shuts
out the other threads of the process as well as other processes. When
another holds the lock, `update` returns `False` at once and changes
nothing: it never waits. Its caller runs it in a worker thread (ADR 0009),
and on `False` waits through the `Clock` port for the policy's `lock_retry`
and tries again, so no process holds a lock while it waits for anything.

**The file.**
Its text is the stored time and a newline, 28 ASCII bytes in all, as in
`2026-12-01T09:30:00.250000Z`. That is the date, a `T`, the time of day to
the microsecond, and a `Z` for UTC: the form of RFC 3339 that has every
field at its full width. A file that is missing or empty holds no time. So does a
file that holds anything else, a write that a crash cut short among them,
and `update` hands the function `None` for it. A time that the file holds is
handed on as it is, however far ahead it lies: what such a time means is the
limiter's to decide. Storing no time empties the file and leaves it in place,
because a file that is removed while another process holds it would split
the lock in two. The file is not synced to disk, so a time lost in a crash
costs one wait at most.

**The directory.**
`lock_directory` finds the default from the environment, the platform, and
the home directory alone, or returns the directory that one setting gives in
its place. Each update opens the directory and checks it anew. A missing
directory is created with mode 0700, and so is each missing directory above
it. A directory that is not the user's own, or that users other than its
owner can write, is refused with `HostLockUnusableError`, a store error with
exit code 7 (ADR 0013), and so is one that cannot be opened or created.
Only the lock directory itself is checked, not the directories above it.

**The files' names.**
A group's file is named for the group, in lowercase ASCII letters, digits,
dots, hyphens, and underscores, so a listed group's file has the group's own
name and an unlisted host's file has its host and its port. A name longer
than 255 bytes, the most that common disk formats allow in one name, is
refused with `HostLockUnusableError` before the disk is touched. Only an
unlisted host of about 250 characters makes one, and such a host cannot be
reached. Each file is created with
mode 0600 and opened without following a link. A link, or anything other
than a regular file, in a file's place is refused with
`HostLockUnusableError`.

Every failure that the system reports, at any step of an update, its last
`close` included, is a `HostLockUnusableError` that names the error by its
number's name. A cleanup that fails while another error is already on its
way out is passed over, so that the first error is the one raised.
"""

import errno
import fcntl
import os
import re
import stat
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from provsnap._core.errors import InternalError
from provsnap._net.errors import HostLockUnusableError
from provsnap._net.policy import GROUP_NAME_PATTERN

APP_DIRECTORY = "provsnap"
"""The directory of provsnap's own in the user's state directory."""

LOCKS_DIRECTORY = "host-locks"
"""The directory of the host-lock files inside provsnap's own."""

MACOS = "darwin"
"""How `sys.platform` names macOS."""

STATE_VARIABLE = "XDG_STATE_HOME"
"""The variable that names the user's state directory, outside macOS."""

DIRECTORY_MODE = 0o700
"""The mode that the lock directory, and each missing one above it, is
created with."""

FILE_MODE = 0o600
"""The mode that each host-lock file is created with."""

MAX_FILE_NAME = 255
"""The longest name of a host-lock file, in bytes: the most that ext4, XFS,
Btrfs, and APFS allow in one name."""

_GROUP_NAME = re.compile(GROUP_NAME_PATTERN)
_STORED_TIME = re.compile(
    rb"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{6})Z\n"
)
_TEXT_LENGTH = len(b"2026-12-01T09:30:00.250000Z\n")
_WRITTEN_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# POSIX leaves opening a FIFO for reading and writing undefined, and a system may
# block it before the check that refuses it; on a regular file the flag changes
# nothing.
_FILE_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def lock_directory(
    environ: Mapping[str, str],
    platform: str,
    home: Path,
    override: Path | None = None,
) -> Path:
    """Return the directory of the host-lock files (ADR 0063).

    The default is `$XDG_STATE_HOME/provsnap/host-locks`, or
    `~/.local/state/provsnap/host-locks` when the variable is unset, empty,
    or not an absolute path, as the XDG Base Directory Specification asks.
    On macOS it is `~/Library/Application Support/provsnap/host-locks`,
    and the variable is not read. Nothing else counts: not the working
    directory, and not where the store is. The function reads no disk.

    Args:
        environ: The environment's variables.
        platform: The platform, as `sys.platform` names it.
        home: The user's home directory.
        override: The directory that the user's setting names in place of the
            default, or `None`.

    Returns:
        The override if one is given, and the default otherwise.

    Examples:
        >>> home = Path("/home/ada")
        >>> lock_directory({"XDG_STATE_HOME": "/state"}, "linux", home).as_posix()
        '/state/provsnap/host-locks'
        >>> lock_directory({}, "linux", home).as_posix()
        '/home/ada/.local/state/provsnap/host-locks'
        >>> lock_directory({"XDG_STATE_HOME": "/state"}, "darwin", home).as_posix()
        '/home/ada/Library/Application Support/provsnap/host-locks'
    """
    if override is not None:
        return override
    if platform == MACOS:
        state = home / "Library" / "Application Support"
    else:
        named = Path(environ.get(STATE_VARIABLE, ""))
        state = named if named.is_absolute() else home / ".local" / "state"
    return state / APP_DIRECTORY / LOCKS_DIRECTORY


def check_lock_directory(directory: Path, status: os.stat_result, *, user: int) -> None:
    """Refuse a lock directory that is not the user's own (ADR 0063).

    Args:
        directory: The directory, for the message.
        status: What `os.stat` says of it.
        user: The user who runs provsnap, as `os.geteuid` gives it.

    Raises:
        HostLockUnusableError: If it is not a directory, if another user owns
            it, or if a user other than its owner can write it, through its
            group's permission or everyone's.
    """
    if not stat.S_ISDIR(status.st_mode):
        msg = f"the host-lock directory {directory} is not a directory"
        raise HostLockUnusableError(msg)
    if status.st_uid != user:
        msg = (
            f"the host-lock directory {directory} is not the user's own: it"
            f" belongs to user {status.st_uid}, and provsnap runs as user {user}"
        )
        raise HostLockUnusableError(msg)
    mode = stat.S_IMODE(status.st_mode)
    if mode & _WRITTEN_BY_OTHERS:
        msg = (
            f"the host-lock directory {directory} can be written by users other"
            f" than its owner: its mode is {mode:04o}"
        )
        raise HostLockUnusableError(msg)


class HostLockFiles:
    """Each limit group's stored time, in its file in the host-lock directory.

    It keeps no state but its directory and the user who must own the
    directory, neither of which changes, so one object may serve every
    thread of a process.
    """

    def __init__(self, directory: Path, *, user: int | None = None) -> None:
        """Use the host-lock files in one directory, which need not exist yet.

        Args:
            directory: The directory, as `lock_directory` gives it.
            user: The user who must own the directory, by user ID; the
                effective user of the process, as `os.geteuid` gives it,
                when `None`.

        Raises:
            HostLockUnusableError: If it is not an absolute path, so that
                where it lies would depend on the working directory, or if it
                holds a null character, which the system takes in no path.
        """
        if "\0" in str(directory):
            msg = "the host-lock directory holds a null character, which no path may"
            raise HostLockUnusableError(msg)
        if not directory.is_absolute():
            msg = f"the host-lock directory {directory} is not an absolute path"
            raise HostLockUnusableError(msg)
        self._directory = directory
        self._user = os.geteuid() if user is None else user

    @property
    def directory(self) -> Path:
        """The host-lock directory."""
        return self._directory

    def lock_file(self, group: str) -> Path:
        """Return the path of a group's host-lock file.

        Args:
            group: The limit group's name.

        Returns:
            The file in the host-lock directory that is named for the group.

        Raises:
            InternalError: If the name is not one that names a file.
            HostLockUnusableError: If the name is longer than `MAX_FILE_NAME`.
        """
        return self._directory / _file_name(group)

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Read and update one group's stored time as one step under its lock.

        The call never waits: when another process, or another thread of
        this one, holds the group's lock, it returns `False` at once.

        Args:
            group: The limit group's name.
            change: Given the stored time, an aware `datetime` in UTC, or
                `None` if the file holds none, returns the time to store, or
                `None` to store none. It runs under the lock, so it must be
                short and must not wait.

        Returns:
            `True` once `change` has run and its result is stored; `False`,
            without calling `change`, if the group's lock is held elsewhere.

        Raises:
            HostLockUnusableError: If the group's file would have a name
                longer than `MAX_FILE_NAME`. It is raised as well if the
                directory or the file cannot be used: see
                `check_lock_directory`, and a file that is a link or not a
                regular file, or any failure that the system reports at any
                step.
            InternalError: If the group's name is not one that names a file,
                or `change` returns something other than an aware
                `datetime` or `None`. The file is then left as it was.
        """
        name = _file_name(group)
        path = self._directory / name
        directory = _open_directory(self._directory)
        with _Cleanup(
            lambda: os.close(directory),
            lambda error: _directory_unusable(self._directory, "closed", error),
        ):
            _check_directory(self._directory, directory, user=self._user)
            handle = _open_file(directory, name, path)
            with _Cleanup(
                lambda: os.close(handle),
                lambda error: _file_unusable(path, "closed", error),
            ):
                _check_file(handle, path)
                return _update_locked(handle, path, change)


class _Cleanup:
    # Runs a cleanup when its block ends. After a block that succeeded, a
    # failure of the cleanup is raised as the lock's own error; after one that
    # raised, it is passed over, so the block's error is the one that goes on.

    def __init__(
        self,
        cleanup: Callable[[], None],
        unusable: Callable[[OSError], HostLockUnusableError],
    ) -> None:
        self._cleanup = cleanup
        self._unusable = unusable

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if kind is not None:
            with suppress(OSError):
                self._cleanup()
            return
        try:
            self._cleanup()
        except OSError as failure:
            raise self._unusable(failure) from failure


def _update_locked(
    handle: int, path: Path, change: Callable[[datetime | None], datetime | None]
) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as error:
        raise _file_unusable(path, "locked", error) from error
    # Unlocked before it is closed, so that a copy of the descriptor in a child
    # that another thread forked meanwhile holds no lock.
    with _Cleanup(
        lambda: fcntl.flock(handle, fcntl.LOCK_UN),
        lambda error: _file_unusable(path, "unlocked", error),
    ):
        _store(handle, path, change(_read(handle, path)))
    return True


def _file_name(group: str) -> str:
    if type(group) is not str or _GROUP_NAME.fullmatch(group) is None:
        msg = (
            "a limit group's name must be lowercase ASCII letters, digits, dots,"
            " hyphens, and underscores, starting with a letter or a digit,"
            " because it names the group's host-lock file"
        )
        raise InternalError(msg)
    # The pattern admits ASCII alone, so each character is one byte.
    if len(group) > MAX_FILE_NAME:
        msg = (
            "the host's name is too long for a host-lock file: the file of the"
            f" group {group} would have a name of {len(group)} bytes, and a file's"
            f" name may have at most {MAX_FILE_NAME}"
        )
        raise HostLockUnusableError(msg)
    return group


def _check_directory(directory: Path, handle: int, *, user: int) -> None:
    try:
        status = os.fstat(handle)
    except OSError as error:
        raise _directory_unusable(directory, "examined", error) from error
    check_lock_directory(directory, status, user=user)


def _check_file(handle: int, path: Path) -> None:
    try:
        status = os.fstat(handle)
    except OSError as error:
        raise _file_unusable(path, "examined", error) from error
    if not stat.S_ISREG(status.st_mode):
        msg = f"the host-lock file {path} is not a regular file"
        raise HostLockUnusableError(msg)


def _open_directory(directory: Path) -> int:
    try:
        try:
            return os.open(directory, _DIRECTORY_FLAGS)
        except FileNotFoundError:
            _create(directory)
            return os.open(directory, _DIRECTORY_FLAGS)
    except OSError as error:
        raise _directory_unusable(directory, "opened or created", error) from error


def _create(directory: Path) -> None:
    # Like `os.makedirs`, but every directory it creates gets the lock
    # directory's mode, and a directory that another process creates first is
    # taken as it is.
    missing: list[Path] = []
    path = directory
    while True:
        try:
            path.mkdir(mode=DIRECTORY_MODE)
        except FileNotFoundError:
            missing.append(path)
            path = path.parent
            continue
        except FileExistsError:
            pass
        break
    for path in reversed(missing):
        with suppress(FileExistsError):
            path.mkdir(mode=DIRECTORY_MODE)


def _open_file(directory: int, name: str, path: Path) -> int:
    try:
        return os.open(name, _FILE_FLAGS, FILE_MODE, dir_fd=directory)
    except OSError as error:
        if error.errno == errno.ELOOP:
            msg = f"the host-lock file {path} is a link, which is never followed"
            raise HostLockUnusableError(msg) from error
        raise _file_unusable(path, "opened or created", error) from error


def _read(handle: int, path: Path) -> datetime | None:
    try:
        # One byte more than a stored time, so that a longer file is no time.
        text = os.pread(handle, _TEXT_LENGTH + 1, 0)
    except OSError as error:
        raise _file_unusable(path, "read", error) from error
    match = _STORED_TIME.fullmatch(text)
    if match is None:
        return None
    try:
        return datetime(*(int(field) for field in match.groups()), tzinfo=UTC)
    except ValueError:
        return None


def _store(handle: int, path: Path, stored: object) -> None:
    text = _text(stored)
    try:
        written = 0
        while written < len(text):
            written += os.pwrite(handle, text[written:], written)
        os.ftruncate(handle, len(text))
    except OSError as error:
        raise _file_unusable(path, "written", error) from error


def _text(stored: object) -> bytes:
    if stored is None:
        return b""
    if not isinstance(stored, datetime):
        msg = (
            "a host-lock update must store a datetime or None, not a"
            f" {type(stored).__name__}"
        )
        raise InternalError(msg)
    if stored.utcoffset() is None:
        msg = "a host-lock update must store an aware datetime, not a naive one"
        raise InternalError(msg)
    try:
        utc = stored.astimezone(UTC)
    except OverflowError:
        msg = "a host-lock update must store a time that lies within UTC's range"
        raise InternalError(msg) from None
    moment = utc.replace(tzinfo=None).isoformat(timespec="microseconds")
    return f"{moment}Z\n".encode("ascii")


def _directory_unusable(
    directory: Path, verb: str, error: OSError
) -> HostLockUnusableError:
    return HostLockUnusableError(
        f"the host-lock directory {directory} cannot be {verb} ({_reason(error)})"
    )


def _file_unusable(path: Path, verb: str, error: OSError) -> HostLockUnusableError:
    return HostLockUnusableError(
        f"the host-lock file {path} cannot be {verb} ({_reason(error)})"
    )


def _reason(error: OSError) -> str:
    # The name of the error number, such as `ENOTDIR`: a token from a closed
    # list, unlike the system's own message, which changes with its language.
    return errno.errorcode.get(error.errno or -1, "an unknown error")

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Reading what a user hands provsnap: a recipe, the files it names, and a lock.

None of them is trusted. A recipe travels with its lock, and a lock may come
from anyone. So a path in a recipe may have been written to reach a file
that the user never meant to share: a link to a private key, a FIFO that
blocks a read forever, or a device. The pure core refuses, by their
text alone, the paths that could leave the recipe's directory
(`provsnap._core.recipe.recipe_path_problem`). This module refuses the rest
as it opens each file:

- The directory that the user named, the recipe's or the lock's, is opened
  as a directory, following links, since the user chose it.
- From that directory's descriptor, each part of the path is opened in turn
  with `O_NOFOLLOW`, so that a link at any part is never followed, and with
  `O_NONBLOCK`, so that opening a FIFO never waits for a writer. A path that
  starts with `/`, holds a null character or another character that no
  filename can hold, has `..` as a part, or ends in a directory is refused
  before anything is opened. A part that is `.`, and
  two slashes in a row, stay in the directory and are allowed, as the
  recipe's own rules allow them.
- The opened descriptor is checked with `fstat`: only a regular file within
  its size cap is read, and the read takes at most the cap and one byte, so
  that a file that grows meanwhile is never read whole.

A file that is a link at any part of its path is refused with
`input.file_refused`, a usage error, exit 2. So is a FIFO, a device, a
socket, or a directory, a file that the system refuses to open or read, a
file that does not exist, and a file that the recipe names over its cap.
Over its cap, the recipe itself is `recipe.too_large` and the lock
`lock.too_large`, the conditions of the lock specification. A message names
the file by its path as the user or the recipe wrote it, escaped as Python
escapes the `repr` of a string, and never holds a byte of the file.

A recipe is at most `MAX_RECIPE_SIZE` bytes, and so is each file that it
names: every ID of such a file ends up in a lock, which "General Rules" in
the lock specification caps at the same size. A lock is at most
`MAX_LOCK_SIZE` bytes. A caller that needs a short cap, as a test does,
passes its own.

Each read runs in one worker thread, which polls for cancellation before
each chunk (ADR 0009). A read takes each chunk through `os.read`, or through
a reader of the same form that its caller gives, as a test does to cancel
it between two chunks. A data error that the recipe's text raises carries
the origin `user_input`, so that it keeps its exit code wherever it ends up
(ADR 0070); `user_input` attaches the same origin to what its block raises,
such as the normalization of the recipe.

The fixture server reads its data tree through `read_tree_file`, the same
walk, which tells a file that does not exist from one that is refused.
"""

import errno
import os
import stat
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final

from anyio import from_thread, to_thread

from provsnap._core.errors import (
    DataError,
    InputFileRefusedError,
    LockTooLargeError,
    Origin,
    ProvsnapError,
    RecipeTooLargeError,
)
from provsnap._core.reader import MAX_LOCK_SIZE
from provsnap._core.recipe import MAX_RECIPE_SIZE, Recipe, parse_recipe, recipe_files

__all__ = [
    "CHUNK",
    "Reader",
    "RecipeInput",
    "read_lock_file",
    "read_recipe",
    "read_tree_file",
    "user_input",
]

CHUNK: Final = 1 << 20
"""The most bytes that one read of a file takes, between two polls."""

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_PART_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_STAYS = frozenset({"", "."})

Oversize = Callable[[str], ProvsnapError]
"""Makes the error for a file over its cap, from a description of its size."""

Reader = Callable[[int, int], bytes]
"""Reads at most a number of bytes from a descriptor, as `os.read` does."""


class _AbsentError(Exception):
    """No entry has the name of a part of the path."""


class _ThroughFileError(_AbsentError):
    """A part before the last names an entry that is neither a directory nor a link.

    No file lies under it, so a data tree has none at the path, while a file
    that the user's input names is refused, with the reason it carries.
    """

    def __init__(self, refusal: InputFileRefusedError) -> None:
        super().__init__()
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class _Reading:
    # How to read one file: how a message shows it, its cap, the error for a
    # file over the cap, and the call that reads each chunk.
    shown: str
    limit: int
    oversize: Oversize
    read: Reader


@dataclass(frozen=True, slots=True)
class RecipeInput:
    """A recipe, parsed, with the bytes of each file that it names.

    Attributes:
        recipe: The recipe, not yet normalized.
        files: The bytes of each file that `recipe_files` lists, by its path
            as the recipe writes it, as `normalize_recipe` takes them. They
            stay out of the `repr`, since a file could hold a secret.
    """

    recipe: Recipe
    files: Mapping[str, bytes] = field(repr=False)


@contextmanager
def user_input() -> Generator[None]:
    """Attach the origin `user_input` to a data error that the block raises.

    The recipe, the files it names, and the lock given to `verify` are the
    user's input, so a data error about them exits with the usage code.

    Yields:
        Nothing; the block runs inside.
    """
    try:
        yield
    except DataError as error:
        error.attach_origin(Origin.USER_INPUT)
        raise


async def read_recipe(
    path: Path, *, limit: int = MAX_RECIPE_SIZE, read: Reader = os.read
) -> RecipeInput:
    """Read and parse a recipe, and read each file that it names.

    The recipe's directory is opened once, and the recipe and each of its
    files are read from that one descriptor, so that the directory cannot be
    swapped between them.

    Args:
        path: The recipe's path, as the user gave it.
        limit: The most bytes that the recipe, and each file it names, may
            have.
        read: The call that reads each chunk of a file.

    Returns:
        The parsed recipe and the bytes of its files.

    Raises:
        InputFileRefusedError: If the recipe or a file it names is refused,
            or does not exist, or a file it names is over the cap.
        RecipeTooLargeError: If the recipe is over the cap.
        ProvsnapError: Each error of `parse_recipe`, a data error carrying the
            origin `user_input`.
    """
    return await to_thread.run_sync(lambda: _read_recipe(path, limit, read))


async def read_lock_file(
    path: Path, *, limit: int = MAX_LOCK_SIZE, read: Reader = os.read
) -> bytes:
    """Read the bytes of a lock that the user named, before anything parses them.

    Args:
        path: The lock's path, as the user gave it.
        limit: The most bytes that the lock may have.
        read: The call that reads each chunk of the lock.

    Returns:
        The lock's bytes, for `read_lock`.

    Raises:
        InputFileRefusedError: If the lock is refused, or does not exist.
        LockTooLargeError: If it is over the cap.
    """
    return await to_thread.run_sync(lambda: _read_lock_file(path, limit, read))


async def read_tree_file(
    root: Path, path: str, *, limit: int = MAX_RECIPE_SIZE, read: Reader = os.read
) -> bytes | None:
    """Read a file of a data tree, by its path under the tree's root.

    Args:
        root: The tree's root, opened as a directory, following links.
        path: The file's path under the root, with `/` between its parts.
        limit: The most bytes that the file may have.
        read: The call that reads each chunk of the file.

    Returns:
        The file's bytes, or `None` when no file lies at its path: a part is
        missing, or a part before the last is a file or another entry that
        is neither a directory nor a link.

    Raises:
        InputFileRefusedError: If the path or the file is refused, or the
            file is over the cap.
    """
    return await to_thread.run_sync(lambda: _read_tree_file(root, path, limit, read))


def _read_recipe(path: Path, limit: int, read: Reader) -> RecipeInput:
    shown = f"the recipe {str(path)!r}"
    directory = _open_directory(path, shown)
    try:
        data = _read_present(
            directory,
            _last_part(path, shown),
            _Reading(
                shown=shown,
                limit=limit,
                oversize=lambda size: RecipeTooLargeError(
                    f"{shown} has {size}, and the cap is {limit}"
                ),
                read=read,
            ),
        )
        with user_input():
            recipe = parse_recipe(data)
        files: dict[str, bytes] = {}
        for name in recipe_files(recipe):
            files[name] = _read_present(
                directory, name, _file_reading(f"the file {name!r}", limit, read)
            )
    finally:
        os.close(directory)
    return RecipeInput(recipe=recipe, files=MappingProxyType(files))


def _read_lock_file(path: Path, limit: int, read: Reader) -> bytes:
    shown = f"the lock {str(path)!r}"
    directory = _open_directory(path, shown)
    try:
        return _read_present(
            directory,
            _last_part(path, shown),
            _Reading(
                shown=shown,
                limit=limit,
                oversize=lambda size: LockTooLargeError(
                    f"{shown} has {size}, and the cap is {limit}"
                ),
                read=read,
            ),
        )
    finally:
        os.close(directory)


def _read_tree_file(root: Path, path: str, limit: int, read: Reader) -> bytes | None:
    shown = f"the file {path!r} of the data tree"
    try:
        directory = os.open(root, _DIRECTORY_FLAGS)
    except OSError as error:
        raise _refused(shown, f"its tree cannot be opened ({_name(error)})") from None
    try:
        return _read_at(directory, path, _file_reading(shown, limit, read))
    except _AbsentError:
        return None
    finally:
        os.close(directory)


def _file_reading(shown: str, limit: int, read: Reader) -> _Reading:
    # A file other than the recipe and the lock: over its cap, it is refused.
    return _Reading(
        shown=shown,
        limit=limit,
        oversize=lambda size: _refused(shown, f"it has {size}, and the cap is {limit}"),
        read=read,
    )


def _open_directory(path: Path, shown: str) -> int:
    # The directory that holds a file that the user named on the command
    # line: the user chose it, so a link on the way to it is followed.
    _check_text(str(path), shown)
    try:
        return os.open(path.parent, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        raise _refused(shown, "it does not exist") from None
    except OSError as error:
        reason = f"its directory cannot be opened ({_name(error)})"
        raise _refused(shown, reason) from None


def _last_part(path: Path, shown: str) -> str:
    # The name of a file that the user named, in its directory. `.`, `..`,
    # and a path that ends at the root name a directory, never a file.
    if path.name in {"", ".", ".."}:
        raise _refused(shown, "it is a directory")
    return path.name


def _read_present(directory: int, path: str, reading: _Reading) -> bytes:
    # A file of the user's input: one that is absent is refused, and so is
    # one whose path runs through a file, with the reason that it carries.
    try:
        return _read_at(directory, path, reading)
    except _ThroughFileError as error:
        raise error.refusal from None
    except _AbsentError:
        raise _refused(reading.shown, "it does not exist") from None


def _read_at(directory: int, path: str, reading: _Reading) -> bytes:
    handle = _open_at(directory, path, reading.shown)
    try:
        return _read_regular(handle, reading)
    finally:
        os.close(handle)


def _check_text(text: str, shown: str) -> None:
    # A caller of the API could pass a null character, which no path holds,
    # or a lone surrogate, which no filename holds: the filesystem's
    # encoding takes only the surrogates that stand for bytes that do not
    # decode.
    if "\x00" in text:
        raise _refused(shown, "it holds a null character")
    try:
        os.fsencode(text)
    except UnicodeEncodeError:
        raise _refused(
            shown, "it holds a character that no filename can hold"
        ) from None


def _parts(path: str, shown: str) -> list[str]:
    # The parts to open in turn, the last one the file's name.
    _check_text(path, shown)
    parts = path.split("/")
    if path.startswith("/"):
        raise _refused(shown, "it is absolute, so it does not lead from its directory")
    if ".." in parts:
        raise _refused(shown, "it has .. as a part, which could leave its directory")
    if parts[-1] in _STAYS:
        raise _refused(shown, "it ends in a directory")
    return [part for part in parts if part not in _STAYS]


def _open_at(directory: int, path: str, shown: str) -> int:
    # Each part from the directory's descriptor, without following a link;
    # every descriptor of a part is closed once the file is open.
    *between, name = _parts(path, shown)
    opened: list[int] = []
    try:
        parent = directory
        for part in between:
            try:
                child = os.open(part, _PART_FLAGS, dir_fd=parent)
            except OSError as error:
                raise _part_refused(parent, part, shown, error) from None
            opened.append(child)
            parent = child
        try:
            return os.open(name, _FILE_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            raise _AbsentError from None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _refused(shown, "it is a link") from None
            reason = f"it cannot be opened ({_name(error)})"
            raise _refused(shown, reason) from None
    finally:
        for handle in opened:
            os.close(handle)


def _part_refused(
    parent: int, part: str, shown: str, error: OSError
) -> _AbsentError | InputFileRefusedError:
    if isinstance(error, FileNotFoundError):
        return _AbsentError()
    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
        # `O_DIRECTORY` with `O_NOFOLLOW` meets a link with `ENOTDIR` on
        # Linux, as it meets a file, so the entry itself says which it is.
        try:
            entry = os.stat(part, dir_fd=parent, follow_symlinks=False)
        except OSError:
            return _refused(shown, f"its part {part!r} is not a directory")
        if stat.S_ISLNK(entry.st_mode):
            return _refused(shown, f"its part {part!r} is a link")
        return _ThroughFileError(
            _refused(shown, f"its part {part!r} is not a directory")
        )
    return _refused(shown, f"its part {part!r} cannot be opened ({_name(error)})")


def _read_regular(handle: int, reading: _Reading) -> bytes:
    shown, limit = reading.shown, reading.limit
    status = os.fstat(handle)
    kind = _kind(status.st_mode)
    if kind is not None:
        raise _refused(shown, f"it is {kind}")
    if status.st_size > limit:
        size = f"{status.st_size} bytes"
        raise reading.oversize(size)
    chunks: list[bytes] = []
    held = 0
    while held <= limit:
        from_thread.check_cancelled()
        try:
            chunk = reading.read(handle, min(CHUNK, limit + 1 - held))
        except OSError as error:
            raise _refused(shown, f"it cannot be read ({_name(error)})") from None
        if not chunk:
            break
        chunks.append(chunk)
        held += len(chunk)
    if held > limit:
        # The file grew after `fstat`, or a filesystem reported less than
        # it holds; the read stopped one byte past the cap.
        size = f"more than {limit} bytes"
        raise reading.oversize(size)
    return b"".join(chunks)


def _kind(mode: int) -> str | None:
    # What an entry that is not a regular file is, for a message.
    if stat.S_ISREG(mode):
        return None
    kinds = (
        (stat.S_ISDIR, "a directory"),
        (stat.S_ISFIFO, "a FIFO"),
        (stat.S_ISCHR, "a device"),
        (stat.S_ISBLK, "a device"),
        (stat.S_ISSOCK, "a socket"),
    )
    return next((kind for test, kind in kinds if test(mode)), "not a regular file")


def _name(error: OSError) -> str:
    # The error number's symbolic name: a fixed token, never the system's
    # message, which could hold the path in another form.
    if error.errno is None:
        return "an unknown error"
    return errno.errorcode.get(error.errno, f"error {error.errno}")


def _refused(shown: str, reason: str) -> InputFileRefusedError:
    return InputFileRefusedError(f"{shown} is refused: {reason}")

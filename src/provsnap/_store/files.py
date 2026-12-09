# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The store's file rules, put on the disk seam.

ADR 0037 keeps each raw file once, read-only, under its SHA-256, and writes
every file of the store in four steps. This module holds those rules above
`provsnap._store.disk`, whose `StoreRoot` opens each directory and file
below the root without following a link, checks it, and sets every mode
exactly (ADR 0073). Nothing here makes a system call of its own, and
nothing here knows the catalog: the blob store joins these files to their
rows.

**Temporary files.**
Every file enters the store through `tmp/`. A temporary file is created
exclusively, without following a link, with its exact mode, under a name
drawn from the source of random bits that the caller passes in: a kind and
128 random bits. A name that exists is drawn again, and when each of
`layout.NAME_DRAWS` draws is taken, the store is unusable, because only a
broken source draws so many names in use.

A partial download is its holder's from its opening to its promotion or
its removal, through its open descriptor and an exclusive `flock` on it,
so that no other run appends to it or removes it. A run that takes over a
partial that an earlier run left takes that lock too, and gives the file
its exact mode back (ADR 0073). A partial that another user owns, or that
its owner cannot read, is not this user's to continue, and is left alone.
A run's close removes each temporary that it holds through its own open
file, so a partial goes only under its lock.

**The four steps.**
A file is written in `tmp/`, made durable, renamed into place, and made
durable in its directory (ADR 0037). Making a blob or a snapshot's lock
durable sets its mode to 0444 first and then syncs it, with the
`F_FULLFSYNC` command of `fcntl` where the platform has one. The rename
never replaces a link, a directory, or anything else that is not a regular
file (ADR 0072). After it, the directory that holds the new name is synced.
So is the parent of each directory created on the way to it, up to the
first that existed, so that the name is durable all the way from the root.

**The hashing reader.**
A blob is read in chunks and hashed as it is read, every time (ADR 0072). A
blob whose bytes do not hash to its name fails with `BlobMismatchError`,
naming the blob, once its last chunk has been read, and a blob that is
missing, or of another size than its row's, fails before any chunk. The same
reader checks a blob that a promotion finds under its name, and gives a
rebuild a blob's two digests. The second pass over a finished download reads
the partial once more for its two digests.

**Free space.**
Free space is measured in `tmp/`, and a need above it is `NoSpaceError`
(ADR 0076). The seam maps `ENOSPC` and `EDQUOT` at any call to the same
error.

**Reads by position.**
A record set's table is read where its reader asks, not from its first byte
on. `StoreFiles.open_reader` opens a regular file below the root, one
component at a time and without following a link, as `FileReader`, and
`TemporaryFile.read_at` reads a temporary file the same way, as the table
store reads back its sorted runs. Each read is a few short calls of at most
a chunk each. Neither polls for cancellation: the Parquet library makes
these reads inside its own calls, which a cancellation is not let into, and
the table store polls between the batches that it reads instead.

**Threads.**
Every method but `StoreFiles.read_blob` is synchronous, and the store calls
it in a worker thread (ADR 0009). A method that reads or writes a file of
any size works in chunks and polls for cancellation before each one with
`anyio.from_thread.check_cancelled`, so it must run in a thread that
`anyio.to_thread.run_sync` started. The reads by position are the
exception that the paragraph above gives. Each other method makes a few
short calls, except that the sync of a large file is one long call, since a
sync cannot poll. `StoreFiles.read_blob` is async, and reads each chunk in a
short call of its own.
"""

import hashlib
import stat
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from types import TracebackType
from typing import Self

from anyio import from_thread, to_thread

from provsnap._core.artifacts import content_sha256
from provsnap._core.canonical import format_digest, is_digest_string
from provsnap._core.errors import InternalError, InvalidGzipError, Origin, StoreError
from provsnap._store.disk import (
    PRIVATE_FILE_MODE,
    READ_ONLY_MODE,
    FileKind,
    FileStatus,
    OpenedDirectory,
    StoreRoot,
    describe,
)
from provsnap._store.errors import BlobMismatchError, NoSpaceError, StoreUnusableError
from provsnap._store.layout import (
    BLOBS,
    NAME_DRAWS,
    ROOT,
    RUNS,
    SNAPSHOTS,
    TMP,
    RandomSource,
    TemporaryKind,
    blob_path,
    temporary_name,
    temporary_path,
)

CHUNK_SIZE = 1 << 20
"""The most bytes that one read or write of a file moves, 1 MiB, unless a
caller sets another size.

Each chunk is one short call, and a reader or writer polls for cancellation
between chunks (ADR 0009)."""

STORE_DIRECTORIES = (TMP, BLOBS, RUNS, SNAPSHOTS)
"""The directories below the root that every store holds."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Digests:
    """The two digests of a file of the store, and its size.

    Attributes:
        raw_sha256: The digest string of the file's bytes.
        content_sha256: The digest string of its content, its bytes with one
            layer of gzip removed, as "`content_sha256`" in the lock
            specification says.
        size: Its size in bytes.
    """

    raw_sha256: str
    content_sha256: str
    size: int


class Unavailable(StrEnum):
    """Why a partial that an earlier run left cannot be taken over."""

    MISSING = "missing"
    """No file has its name, so its row may go."""

    HELD = "held"
    """It is not this user's to continue, so it is left alone: another open
    file holds its lock, as another run does while it downloads, or another
    user owns it, or its owner cannot read it."""


@dataclass(frozen=True, slots=True)
class _Opened:
    # The descriptors of a temporary file: its directory's, and its own, open
    # for reading and writing, which holds a partial's lock.
    directory: int
    handle: int


class TemporaryFile:
    """A temporary file of the store, in `tmp/`, open for reading and writing.

    `StoreFiles` makes it, by creating a file or by taking over a partial
    download that an earlier run left. The caller closes it, which lets its
    lock go, and calls its methods from one thread at a time.
    """

    def __init__(self, files: "StoreFiles", name: str, opened: _Opened) -> None:
        """Hold a temporary file that `StoreFiles` opened.

        Args:
            files: The store's files.
            name: The file's name in `tmp/`.
            opened: Its descriptors, which the object now owns.
        """
        self._root = files.root
        self._chunk = files.chunk_size
        self._name = name
        self._path = temporary_path(name)
        self._opened = opened
        self._durable = False
        self._placed = False
        self._removed = False
        self._closed = False

    @property
    def name(self) -> str:
        """The file's name in `tmp/`, which keys a partial's row."""
        return self._name

    @property
    def path(self) -> PurePosixPath:
        """The file's path below the root."""
        return self._path

    @property
    def kind(self) -> TemporaryKind:
        """What the file holds, as its name starts."""
        return TemporaryKind(self._name.partition("-")[0])

    @property
    def durable(self) -> bool:
        """Whether the file was made durable after the last change to its bytes."""
        return self._durable

    def size(self) -> int:
        """Say how many bytes the file holds, with `fstat`.

        Returns:
            The count.

        Raises:
            IoFailedError: If the call fails.
        """
        return self._root.status(self._opened.handle, self._path).size

    def read_chunks(self) -> Iterator[bytes]:
        """Read the file's bytes back from its first, in chunks.

        It polls for cancellation before each chunk, so it runs in a worker
        thread of anyio's.

        Yields:
            Each chunk, in order, until the end of the file.

        Raises:
            IoFailedError: If a read fails.
        """
        offset = 0
        while True:
            from_thread.check_cancelled()
            chunk = self._root.read(
                self._opened.handle, self._path, self._chunk, offset
            )
            if not chunk:
                return
            offset += len(chunk)
            yield chunk

    def read_at(self, offset: int, size: int) -> bytes:
        """Read bytes of the file at an offset, as a reader by position asks.

        It makes one short call for each chunk and does not poll for
        cancellation, so its caller polls between the reads it makes.

        Args:
            offset: Where to start, from 0.
            size: The most bytes to read.

        Returns:
            The bytes, fewer than `size` only at the end of the file.

        Raises:
            InternalError: If `offset` or `size` is negative or not a whole
                number.
            IoFailedError: If a read fails.
        """
        root, handle, path = self._root, self._opened.handle, self._path
        return _read_at(
            lambda count, at: root.read(handle, path, count, at),
            offset,
            size,
            self._chunk,
        )

    def append(self, data: bytes) -> None:
        """Write bytes after those the file holds, a chunk at a time.

        It polls for cancellation before each chunk, so it runs in a worker
        thread of anyio's.

        Args:
            data: The bytes.

        Raises:
            InternalError: If `data` is not `bytes`, or the file is no longer
                in `tmp/`.
            NoSpaceError: If the disk has no room for them.
            IoFailedError: If a call fails otherwise.
        """
        if type(data) is not bytes:
            msg = "a temporary file is given bytes to append"
            raise InternalError(msg)
        self._still_in_tmp("written")
        if not data:
            return
        offset = self.size()
        self._durable = False
        for start in range(0, len(data), self._chunk):
            from_thread.check_cancelled()
            piece = data[start : start + self._chunk]
            self._root.write(self._opened.handle, self._path, piece, offset)
            offset += len(piece)

    def empty(self) -> None:
        """Drop every byte the file holds.

        Raises:
            InternalError: If the file is no longer in `tmp/`.
            NoSpaceError: If the disk has no room for the change.
            IoFailedError: If the call fails otherwise.
        """
        self._still_in_tmp("emptied")
        self._durable = False
        self._root.truncate(self._opened.handle, self._path, 0)

    def second_pass(self, raw_sha256: str) -> Digests:
        """Read a finished download once more for its two digests.

        This is the second pass of a promotion (ADR 0072): the file's bytes
        are hashed again as they lie on the disk, and its content is decoded
        with the decoder of `provsnap._core.artifacts`. It polls for
        cancellation before each chunk, so it runs in a worker thread of
        anyio's.

        Args:
            raw_sha256: The digest string that the download computed for the
                bytes it wrote.

        Returns:
            The digests and the size of the bytes on the disk.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
            BlobMismatchError: If the bytes do not hash to `raw_sha256`, whether
                or not they decode.
            InvalidGzipError: If the bytes hash to `raw_sha256` and are a gzip
                file that the decoder rejects, with the origin upstream, since
                a download's bytes were fetched in this run.
            IoFailedError: If a read fails.
        """
        if not is_digest_string(raw_sha256):
            msg = "a downloaded file's raw_sha256 must be a digest string"
            raise InternalError(msg)
        hashed = _Hashed()

        def check() -> None:
            if hashed.digest != raw_sha256:
                msg = (
                    f"the file downloaded as {raw_sha256} hashes to {hashed.digest}"
                    " when it is read again before its promotion"
                )
                raise BlobMismatchError(msg)

        chunks = (hashed.take(chunk) for chunk in self.read_chunks())
        content = _content(chunks, check, Origin.UPSTREAM)
        return Digests(raw_sha256=raw_sha256, content_sha256=content, size=hashed.size)

    def make_durable(self) -> None:
        """Make the file durable, the second of the four steps (ADR 0037).

        The file's kind sets its mode, which comes first, so that the sync
        covers it. A download, an API body, or a snapshot's lock becomes
        read-only, 0444, before it is renamed into place; a rebuild's new
        catalog keeps the catalog's mode. A sync cannot poll for cancellation,
        so the sync of a large file is one long call.

        Raises:
            NoSpaceError: If the disk has no room to sync it.
            IoFailedError: If a call fails otherwise.
        """
        if self.kind is not TemporaryKind.CATALOG:
            self._root.set_mode(self._opened.handle, self._path, READ_ONLY_MODE)
        self._root.sync(self._opened.handle, self._path)
        self._durable = True

    def place(self, destination: "Destination") -> None:
        """Rename the file into place and make its name durable.

        These are the last two of the four steps (ADR 0037). The rename
        replaces a regular file under the destination's name, as a promotion
        heals a blob, and nothing else; the directory that takes the name is
        synced, and so is the parent of each directory created on the way.

        Args:
            destination: Where the file goes.

        Raises:
            InternalError: If the file was not made durable since its last
                change, or is no longer in `tmp/`.
            StoreUnusableError: If a link, a directory, or anything else that is
                not a regular file has the destination's name, and the file
                then stays in `tmp/`. After the rename, also if the parent of a
                directory created on the way was removed or fails its checks.
            NoSpaceError: If the disk has no room for the rename or a sync.
            IoFailedError: If a call fails otherwise. Once the rename is made,
                the name holds the whole file, synced.
        """
        self._still_in_tmp("placed")
        if not self._durable:
            msg = f"{describe(self._path)} must be made durable before it is placed"
            raise InternalError(msg)
        destination.existing()
        self._root.rename(
            self._opened.directory, self._path, destination.handle, destination.target
        )
        self._placed = True
        destination.sync()

    def remove(self) -> bool:
        """Remove the file from `tmp/`, as a promotion that keeps a valid blob does.

        A partial's own open descriptor holds its lock, so a run removes a
        partial that it still holds open this way, under that lock.

        Returns:
            `True` once it is removed; `False` when it was missing.

        Raises:
            InternalError: If the file was placed.
            IoFailedError: If the call fails.
        """
        if self._placed:
            msg = f"{describe(self._path)} was placed, so it is no longer in tmp"
            raise InternalError(msg)
        self._removed = True
        return self._root.remove(self._opened.directory, self._path)

    def close(self) -> None:
        """Close the file's descriptors, which lets its lock go; once is enough.

        Raises:
            IoFailedError: If the system fails to close one; each is closed
                all the same.
        """
        if self._closed:
            return
        self._closed = True
        _close_all(
            self._root,
            [(self._opened.handle, self._path), (self._opened.directory, TMP)],
        )

    def _still_in_tmp(self, done: str) -> None:
        if self._placed or self._removed:
            msg = f"{describe(self._path)} is no longer in tmp, so it cannot be {done}"
            raise InternalError(msg)

    def __enter__(self) -> Self:
        """Use the file in a `with` block, which closes it.

        Returns:
            The file.
        """
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the file; after an error, a failure to close is passed over.

        Args:
            kind: The class of the error that ended the block, or `None`.
            error: That error, or `None`.
            traceback: Its traceback, or `None`.
        """
        if kind is None:
            self.close()
            return
        with suppress(StoreError):
            self.close()


class Destination:
    """The open directory that a finished file is renamed into, and its name.

    `StoreFiles.open_destination` opens it, creating each missing directory
    on the way with the store's directory mode. The caller closes it.
    """

    def __init__(
        self, root: StoreRoot, target: PurePosixPath, opened: OpenedDirectory | None
    ) -> None:
        """Hold a destination that `StoreFiles` opened.

        Args:
            root: The store's root.
            target: The path below the root that the file will take.
            opened: The directory that will hold it, which the object now owns,
                or `None` for the root itself, which it never closes.
        """
        self._root = root
        self._target = target
        self._opened = opened
        self._closed = False

    @property
    def target(self) -> PurePosixPath:
        """The path below the root that the file will take."""
        return self._target

    @property
    def handle(self) -> int:
        """The descriptor of the directory that will hold the file."""
        return self._root.handle if self._opened is None else self._opened.handle

    @property
    def created(self) -> tuple[PurePosixPath, ...]:
        """Each directory that the opening created, from the one nearest the root."""
        return () if self._opened is None else self._opened.created

    def existing(self) -> FileStatus | None:
        """Say what has the destination's name, without following a link.

        Returns:
            The status of the regular file that has the name, or `None` when
            nothing has it.

        Raises:
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has it.
            IoFailedError: If the call fails otherwise.
        """
        status = self._root.status_at(self.handle, self._target)
        if status is not None:
            self._root.check_file(status, self._target)
        return status

    def sync(self) -> None:
        """Make the destination's name durable in each directory on its path.

        The directory is synced, and so is the parent of each directory that
        the opening created, up to the first that existed, so that a new name
        is durable in every directory on its path.

        Raises:
            StoreUnusableError: If the parent of a created directory was
                removed meanwhile, or no longer passes its checks.
            NoSpaceError: If the disk has no room to sync one.
            IoFailedError: If a call fails otherwise.
        """
        self._root.sync(self.handle, self._target.parent)
        _sync_parents(self._root, self.created)

    def close(self) -> None:
        """Close the directory's descriptor, unless it is the root's; once is enough.

        Raises:
            IoFailedError: If the system fails to close it.
        """
        if self._closed or self._opened is None:
            return
        self._closed = True
        self._root.close_handle(self._opened.handle, self._target.parent)

    def __enter__(self) -> Self:
        """Use the destination in a `with` block, which closes it.

        Returns:
            The destination.
        """
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the destination; after an error, a failure to close is passed over.

        Args:
            kind: The class of the error that ended the block, or `None`.
            error: That error, or `None`.
            traceback: Its traceback, or `None`.
        """
        if kind is None:
            self.close()
            return
        with suppress(StoreError):
            self.close()


class FileReader:
    """A regular file below the root, open for reading by position.

    `StoreFiles.open_reader` opens it. The caller closes it, and calls its
    methods from one thread at a time.
    """

    def __init__(self, files: "StoreFiles", path: PurePosixPath, handle: int) -> None:
        """Hold a file that `StoreFiles` opened.

        Args:
            files: The store's files.
            path: The file's path below the root.
            handle: Its descriptor, open for reading, which the object now owns.
        """
        self._root = files.root
        self._chunk = files.chunk_size
        self._path = path
        self._handle = handle
        self._closed = False

    def size(self) -> int:
        """Say how many bytes the file holds, with `fstat`.

        Returns:
            The count.

        Raises:
            IoFailedError: If the call fails.
        """
        return self._root.status(self._handle, self._path).size

    def read_at(self, offset: int, size: int) -> bytes:
        """Read bytes of the file at an offset.

        It makes one short call for each chunk and does not poll for
        cancellation, so its caller polls between the reads it makes.

        Args:
            offset: Where to start, from 0.
            size: The most bytes to read.

        Returns:
            The bytes, fewer than `size` only at the end of the file.

        Raises:
            InternalError: If `offset` or `size` is negative or not a whole
                number.
            IoFailedError: If a read fails.
        """
        root, handle, path = self._root, self._handle, self._path
        return _read_at(
            lambda count, at: root.read(handle, path, count, at),
            offset,
            size,
            self._chunk,
        )

    def close(self) -> None:
        """Close the file's descriptor; once is enough.

        Raises:
            IoFailedError: If the system fails to close it.
        """
        if self._closed:
            return
        self._closed = True
        self._root.close_handle(self._handle, self._path)

    def __enter__(self) -> Self:
        """Use the file in a `with` block, which closes it.

        Returns:
            The file.
        """
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the file; after an error, a failure to close is passed over.

        Args:
            kind: The class of the error that ended the block, or `None`.
            error: That error, or `None`.
            traceback: Its traceback, or `None`.
        """
        if kind is None:
            self.close()
            return
        with suppress(StoreError):
            self.close()


class StoreFiles:
    """The store's file rules, over one open store root.

    It keeps no state of its own but its root, its source of random bits,
    and its chunk size, so one object serves every thread of a run. It does
    not close the root, which its caller owns.
    """

    def __init__(
        self, root: StoreRoot, source: RandomSource, *, chunk_size: int = CHUNK_SIZE
    ) -> None:
        """Put the rules on an open store root.

        Args:
            root: The store's root, open and checked.
            source: The source of random bits for temporary names, a
                `random.SystemRandom` in the process and a seeded
                `random.Random` in a test (ADR 0008).
            chunk_size: The most bytes that one read or write moves; a test
                may pass a small one.

        Raises:
            InternalError: If `chunk_size` is not a whole number of bytes, at
                least one.
        """
        if type(chunk_size) is not int or chunk_size < 1:
            msg = "a chunk is a whole number of bytes, one or more"
            raise InternalError(msg)
        self._root = root
        self._source = source
        self._chunk = chunk_size

    @property
    def root(self) -> StoreRoot:
        """The store's root."""
        return self._root

    @property
    def chunk_size(self) -> int:
        """The most bytes that one read or write moves."""
        return self._chunk

    def check_directories(self, *, create: bool) -> None:
        """Check each directory that every store holds, before the store is used.

        Each of `STORE_DIRECTORIES` is opened through the root, one component
        at a time, and checked. A directory that this call creates is made
        durable in its parent.

        Args:
            create: Whether to create each missing directory, rather than pass
                over it.

        Raises:
            StoreUnusableError: If a directory on the way is a link, is not a
                directory, cannot be opened or created, or fails the checks of
                a private store.
            NoSpaceError: If the disk has no room for a new directory.
            IoFailedError: If a call fails otherwise.
        """
        for path in STORE_DIRECTORIES:
            opened = self._root.directory(path, create=create)
            if opened is None:
                continue
            with _Handles(self._root) as handles:
                handles.add(opened.handle, path)
                _sync_parents(self._root, opened.created)

    def create_temporary(self, kind: TemporaryKind) -> TemporaryFile:
        """Create a temporary file in `tmp/`, exclusively, under a drawn name.

        Its mode is 0600, or the catalog's mode for a rebuild's new catalog,
        which becomes the catalog (ADR 0073). A partial download's file holds
        an exclusive lock from its creation. A new file whose mode cannot be
        set, or whose lock is held already or fails, is removed, since this
        call made it, before another name is drawn or the failure is raised.

        Args:
            kind: What the file will hold.

        Returns:
            The file, open, which the caller closes.

        Raises:
            InternalError: If `kind` is not a `TemporaryKind`.
            StoreUnusableError: If every name drawn, up to `NAME_DRAWS`, was
                taken, or `tmp/` fails its checks or cannot be created.
            NoSpaceError: If the disk has no room for the file.
            IoFailedError: If a call fails otherwise.
        """
        if type(kind) is not TemporaryKind:
            msg = "a temporary file's kind is a TemporaryKind"
            raise InternalError(msg)
        if kind is TemporaryKind.CATALOG:
            mode = self._root.access.common_mode
        else:
            mode = PRIVATE_FILE_MODE
        with _Handles(self._root) as handles:
            directory = handles.add(self._directory(TMP).handle, TMP)
            for _ in range(NAME_DRAWS):
                name = temporary_name(kind, self._source)
                path = temporary_path(name)
                handle = self._root.create_file(
                    directory, path, mode, remove_on_failure=True
                )
                if handle is None:
                    continue
                handles.add(handle, path)
                if kind is TemporaryKind.PARTIAL and not self._lock_new(
                    directory, handle, path
                ):
                    handles.close_one(handle)
                    continue
                handles.hand_over(directory, handle)
                return TemporaryFile(self, name, _Opened(directory, handle))
        msg = (
            f"no new temporary file can be made in {describe(TMP)}: each of the"
            f" {NAME_DRAWS} names drawn was taken"
        )
        raise StoreUnusableError(msg)

    def take_partial(self, name: str) -> TemporaryFile | Unavailable:
        """Take over a partial download that an earlier run left in `tmp/`.

        The file must be a regular file, found and opened without following
        a link, and it is taken only with its exclusive lock, which a run that
        still holds the file keeps from its opening to its close. A partial
        that another user owns, or that its owner cannot read, is not this
        user's to continue, and is answered held before any open; another
        member of a store declared shared owns the partials of their runs.

        The file is opened for reading first, under a shared lock that a run
        holding it excludes. A file whose mode is not its exact mode, 0600,
        gets that mode back there (ADR 0073), since a run that was killed
        between making the file read-only and renaming it leaves it at 0444,
        which its owner cannot open for writing. The file is then opened for
        writing while the shared lock still keeps every holder out. The
        exclusive lock is taken on that descriptor, because on NFS `flock` is
        emulated with byte-range locks and an exclusive one needs a
        descriptor open for writing. A lock holds a file, not its name, so
        once each lock is held the name is looked at again. A file that a
        holder or another taker promotes or removes meanwhile is missing,
        whether at an open or under a lock, and one that another taker locks
        first is held.

        Args:
            name: The partial's name in `tmp/`, as its row keeps it.

        Returns:
            The file, open, holding its lock, which the caller closes; or why
            it cannot be taken.

        Raises:
            InternalError: If `name` is not a partial download's name.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the name, or `tmp/` fails its checks.
                It is raised too if the file is replaced while it is taken over,
                or cannot be opened although it was this user's when found.
            IoFailedError: If a call fails otherwise.
        """
        path = temporary_path(name)
        if not name.startswith(f"{TemporaryKind.PARTIAL}-"):
            msg = "only a partial download's file is taken over"
            raise InternalError(msg)
        with _Handles(self._root) as handles:
            opened = self._root.directory(TMP, create=False)
            if opened is None:
                return Unavailable.MISSING
            directory = handles.add(opened.handle, TMP)
            found = self._root.status_at(directory, path)
            if found is None:
                return Unavailable.MISSING
            self._root.check_file(found, path)
            taken = self._take(directory, path, found)
            if isinstance(taken, Unavailable):
                return taken
            handles.add(taken, path)
            handles.hand_over(directory, taken)
            return TemporaryFile(self, name, _Opened(directory, taken))

    def remove_temporaries(self, names: Iterable[str]) -> tuple[str, ...]:
        """Remove temporary files from `tmp/` by name.

        A partial goes only while this call holds its exclusive lock, taken
        as `take_partial` takes it, so a partial that another run has taken
        over since, or that another user owns, is left in place and named.
        Every other temporary goes as it is. A name that nothing has is
        passed over, and a link under a name is removed itself, never its
        target. Each name is tried even when an earlier one fails.

        The run's store does not use this method. Its blob store records
        each temporary file that the run creates or takes over, and keeps it
        open until the file is placed, removed, or let go at the run's close.
        So it removes each through that file's own `TemporaryFile.remove`,
        since the run's own descriptor holds a partial's lock, which a
        removal by name would find held. The method stays for a cleanup that
        knows temporaries only by their names, as one by `gc` or by a later
        run may.

        Args:
            names: The files' names in `tmp/`.

        Returns:
            The names of the partials left in place, because they are not this
            run's to remove, in the order given.

        Raises:
            InternalError: If a name is not a temporary file's, before any
                file is removed.
            StoreUnusableError: If `tmp/` fails its checks, or a partial is
                replaced while it is taken for its removal.
            IoFailedError: If a removal fails, once every name has been tried;
                the first failure is raised.
        """
        given = list(names)
        paths = [temporary_path(name) for name in given]
        if not paths:
            return ()
        opened = self._root.directory(TMP, create=False)
        if opened is None:
            return ()
        kept: list[str] = []
        failure: StoreError | None = None
        with _Handles(self._root) as handles:
            handles.add(opened.handle, TMP)
            for name, path in zip(given, paths, strict=True):
                try:
                    if not name.startswith(f"{TemporaryKind.PARTIAL}-"):
                        self._root.remove(opened.handle, path)
                    elif not self._remove_partial(opened.handle, path):
                        kept.append(name)
                except StoreError as error:
                    failure = failure or error
        if failure is not None:
            raise failure
        return tuple(kept)

    def free_space(self) -> int:
        """Measure the free space in `tmp/`: `f_bavail` times `f_frsize`.

        Returns:
            The bytes that the user may still write there.

        Raises:
            StoreUnusableError: If `tmp/` fails its checks or cannot be
                created.
            IoFailedError: If a call fails otherwise.
        """
        with _Handles(self._root) as handles:
            directory = handles.add(self._directory(TMP).handle, TMP)
            return self._root.free_space(directory, TMP)

    def require_room(self, need: int) -> None:
        """Check that the disk has room for a need, with no margin (ADR 0076).

        Args:
            need: The bytes needed: a run's declared total, a file's length
                with its declared unpacked size, what a resumed file still
                lacks with that size, or an API body's length.

        Raises:
            InternalError: If `need` is not a whole number of bytes.
            NoSpaceError: If the free space is less than the need.
            StoreUnusableError: If `tmp/` fails its checks or cannot be
                created.
            IoFailedError: If a call fails otherwise.
        """
        if type(need) is not int or need < 0:
            msg = "a need for space is a whole number of bytes, zero or more"
            raise InternalError(msg)
        free = self.free_space()
        if need > free:
            msg = (
                f"{describe(TMP)} has {free} bytes free, fewer than the {need} bytes"
                " needed"
            )
            raise NoSpaceError(msg)

    def open_destination(self, target: PurePosixPath) -> Destination:
        """Open the directory that a finished file will be renamed into.

        Each missing directory on the way is created with the store's
        directory mode, and `Destination.sync` makes each durable once the
        file has its name.

        Args:
            target: The path below the root that the file will take, as
                `provsnap._store.layout` builds it, such as a blob's path.

        Returns:
            The destination, open, which the caller closes.

        Raises:
            InternalError: If `target` is not a path below the root.
            StoreUnusableError: If a directory on the way is a link, is not a
                directory, cannot be opened or created, or fails the checks of
                a private store.
            NoSpaceError: If the disk has no room for a new directory.
            IoFailedError: If a call fails otherwise.
        """
        _check_below_root(target)
        if target.parent == ROOT:
            return Destination(self._root, target, None)
        return Destination(self._root, target, self._directory(target.parent))

    def open_reader(self, path: PurePosixPath) -> FileReader | None:
        """Open a regular file below the root for reading by position.

        Each directory on the way is opened one component at a time, and the
        file itself, without following a link, and each is checked.

        Args:
            path: The file's path below the root, as `provsnap._store.layout`
                builds it, such as a table's path.

        Returns:
            The file, open, which the caller closes; or `None` when it, or a
            directory on the way to it, is missing.

        Raises:
            InternalError: If `path` is not a path below the root.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the file's name, or a directory on
                the way fails its checks.
            IoFailedError: If a call fails otherwise.
        """
        _check_below_root(path)
        with _Handles(self._root) as handles:
            if path.parent == ROOT:
                directory = self._root.handle
            else:
                opened = self._root.directory(path.parent, create=False)
                if opened is None:
                    return None
                directory = handles.add(opened.handle, path.parent)
            handle = self._root.open_file(directory, path)
            if handle is None:
                return None
            handles.add(handle, path)
            handles.hand_over(handle)
            return FileReader(self, path, handle)

    def blob_size(self, raw_sha256: str) -> int | None:
        """Find a blob's file, without following a link, and say its size.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            The size of the regular file under the blob's name, or `None`
            when it, or a directory on the way to it, is missing.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the blob's name, or a directory on
                the way fails its checks.
            IoFailedError: If a call fails otherwise.
        """
        path = blob_path(raw_sha256)
        opened = self._root.directory(path.parent, create=False)
        if opened is None:
            return None
        with _Handles(self._root) as handles:
            handles.add(opened.handle, path.parent)
            status = self._root.status_at(opened.handle, path)
            if status is None:
                return None
            self._root.check_file(status, path)
            return status.size

    def check_blob(self, raw_sha256: str, *, size: int | None = None) -> None:
        """Read a blob whole through the hashing reader, as a promotion's heal does.

        It polls for cancellation before each chunk, so it runs in a worker
        thread of anyio's.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.
            size: The size that the blob must have, or `None` to accept any.

        Raises:
            InternalError: If `raw_sha256` is not a digest string, or `size`
                is not a whole number of bytes.
            BlobMismatchError: If the blob is missing or has another size, or
                its bytes do not hash to its name; the message names the blob
                and says which.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the blob's name, or a directory on
                the way fails its checks.
            IoFailedError: If a call fails otherwise.
        """
        with _BlobRead(self, raw_sha256, size) as blob:
            _drain(blob.chunks())
            blob.finish()

    def blob_digests(self, raw_sha256: str, *, size: int | None = None) -> Digests:
        """Read a blob whole through the hashing reader for its two digests.

        A rebuild fills a blob's row this way. It polls for cancellation
        before each chunk, so it runs in a worker thread of anyio's.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.
            size: The size that the blob must have, or `None` to accept any.

        Returns:
            The blob's digests and size.

        Raises:
            InternalError: If `raw_sha256` is not a digest string, or `size`
                is not a whole number of bytes.
            BlobMismatchError: If the blob is missing or has another size, or
                its bytes do not hash to its name, even when they decode.
            InvalidGzipError: If the blob hashes to its name and is a gzip file
                that the decoder rejects, with the origin stored.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the blob's name, or a directory on
                the way fails its checks.
            IoFailedError: If a call fails otherwise.
        """
        with _BlobRead(self, raw_sha256, size) as blob:
            content = _content(blob.chunks(), blob.finish, Origin.STORED)
            return Digests(
                raw_sha256=raw_sha256, content_sha256=content, size=blob.size
            )

    async def read_blob(
        self, raw_sha256: str, *, size: int | None = None
    ) -> AsyncGenerator[bytes]:
        """Read a blob's bytes in chunks, hashing them as they are read (ADR 0072).

        Each chunk is read and hashed in a short call in a worker thread
        (ADR 0009). A caller must not treat what it derived from the chunks as
        valid until the generator has ended without an error, and a caller
        that stops early closes the generator, as `contextlib.aclosing` does.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.
            size: The size that the blob's row records, or `None` when it has
                no row.

        Yields:
            The chunks, which hold the blob's bytes in order.

        Raises:
            InternalError: If `raw_sha256` is not a digest string, or `size`
                is not a whole number of bytes.
            BlobMismatchError: If the blob is missing or has another size,
                before any chunk; or if its bytes do not hash to its name, once
                the last chunk has been read. The message names the blob and
                says which.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the blob's name, or a directory on
                the way fails its checks.
            IoFailedError: If a call fails otherwise.
        """
        blob = await to_thread.run_sync(lambda: _BlobRead(self, raw_sha256, size))
        # On a local filesystem, closing a descriptor opened for reading waits
        # on no disk, so the close runs here, where a cancellation cannot skip
        # it.
        try:
            while chunk := await to_thread.run_sync(blob.read):
                yield chunk
            blob.finish()
        except BaseException:
            with suppress(StoreError):
                blob.close()
            raise
        blob.close()

    def _directory(self, path: PurePosixPath) -> OpenedDirectory:
        # Opens a directory below the root, creating what is missing.
        opened = self._root.directory(path, create=True)
        if opened is None:
            msg = f"{describe(path)} was not found by a walk that creates it"
            raise InternalError(msg)
        return opened

    def _lock_new(self, directory: int, handle: int, path: PurePosixPath) -> bool:
        # Locks a partial that this call just made. Only something outside
        # provsnap can hold the lock of a new file under a random name, or
        # make the lock fail; either way the file goes, since this call made
        # it and the run will never know its name. A failure to remove it is
        # passed over, so that the lock's own failure goes on.
        try:
            locked = self._root.lock(handle, path, exclusive=True)
        except StoreError:
            with suppress(StoreError):
                self._root.remove(directory, path)
            raise
        if not locked:
            self._root.remove(directory, path)
        return locked

    def _take(
        self, directory: int, path: PurePosixPath, found: FileStatus
    ) -> int | Unavailable:
        # Takes the regular file that a lookup found, with its exclusive lock
        # on a descriptor open for writing, which it returns; or says why not.
        # See `take_partial` for the order of the steps.
        if found.owner != self._root.access.user or not found.mode & stat.S_IRUSR:
            return Unavailable.HELD
        with _Handles(self._root) as handles:
            reader = self._root.open_file(directory, path)
            if reader is None:
                return Unavailable.MISSING
            handles.add(reader, path)
            held = self._root.status(reader, path)
            _same_file(held, found, path)

            def lock(handle: int, *, exclusive: bool) -> Unavailable | None:
                # A lock holds the file, not its name: a holder may promote
                # the file and let it go before the lock is taken. So the name
                # is looked at again once the lock is held, and while the lock
                # stands no other run can move the file.
                if not self._root.lock(handle, path, exclusive=exclusive):
                    return Unavailable.HELD
                named = self._root.status_at(directory, path)
                if named is None or (named.device, named.inode) != (
                    held.device,
                    held.inode,
                ):
                    return Unavailable.MISSING
                return None

            if (answer := lock(reader, exclusive=False)) is not None:
                return answer
            if held.mode != PRIVATE_FILE_MODE:
                self._root.set_mode(reader, path, PRIVATE_FILE_MODE)
            # The file is opened for writing while the shared lock still keeps
            # out every run that could make it read-only meanwhile.
            writer = self._root.open_file(directory, path, write=True)
            if writer is None:
                return Unavailable.MISSING
            handles.add(writer, path)
            _same_file(self._root.status(writer, path), found, path)
            # Closing the reader lets the shared lock go, and a taker that
            # gets the exclusive lock in between makes this one held.
            handles.close_one(reader)
            if (answer := lock(writer, exclusive=True)) is not None:
                return answer
            handles.hand_over(writer)
            return writer

    def _remove_partial(self, directory: int, path: PurePosixPath) -> bool:
        # Removes a partial under its exclusive lock, and says whether it is
        # gone; one that is not this run's to remove stays. A link or any
        # other entry that is not a regular file holds no lock, and goes as
        # it is, never followed.
        found = self._root.status_at(directory, path)
        if found is None:
            return True
        if found.kind is not FileKind.REGULAR:
            self._root.remove(directory, path)
            return True
        taken = self._take(directory, path, found)
        if taken is Unavailable.HELD:
            return False
        if taken is Unavailable.MISSING:
            return True
        with _Handles(self._root) as handles:
            handles.add(taken, path)
            self._root.remove(directory, path)
        return True


def _check_below_root(path: object) -> None:
    # A path that the store builds: relative, not empty, and never climbing.
    if (
        type(path) is not PurePosixPath
        or path.is_absolute()
        or not path.parts
        or ".." in path.parts
    ):
        msg = "a path below the store's root is relative, with no '..'"
        raise InternalError(msg)


def _read_at(
    read: Callable[[int, int], bytes], offset: int, size: int, chunk: int
) -> bytes:
    # Reads up to `size` bytes from `offset`, a chunk a call, until the end of
    # the file. `read` takes a count and an offset, as the seam's read does.
    if type(offset) is not int or offset < 0 or type(size) is not int or size < 0:
        msg = "a read by position takes an offset and a size, each a whole number"
        raise InternalError(msg)
    pieces: list[bytes] = []
    held = 0
    while held < size:
        piece = read(min(chunk, size - held), offset + held)
        if not piece:
            break
        pieces.append(piece)
        held += len(piece)
    return b"".join(pieces)


def _same_file(opened: FileStatus, found: FileStatus, path: PurePosixPath) -> None:
    # Refuses a file that another took the place of between two looks.
    if (opened.device, opened.inode) != (found.device, found.inode):
        msg = f"{describe(path)} was replaced while it was taken over"
        raise StoreUnusableError(msg)


class _Hashed:
    # The bytes of a file as they are read: counted, and hashed.

    def __init__(self) -> None:
        self._sha = hashlib.sha256()
        self.size = 0

    def take(self, chunk: bytes) -> bytes:
        self._sha.update(chunk)
        self.size += len(chunk)
        return chunk

    @property
    def digest(self) -> str:
        return format_digest(self._sha.digest())


class _BlobRead:
    # One hashing read of a blob's file, from its opening to its close. A
    # blob that is missing, or of another size than the one asked for, fails
    # as it is opened, before any chunk.

    def __init__(self, files: StoreFiles, raw_sha256: str, size: int | None) -> None:
        if size is not None and (type(size) is not int or size < 0):
            msg = "a blob's size is a whole number of bytes, zero or more"
            raise InternalError(msg)
        self._root = files.root
        self._chunk = files.chunk_size
        self._digest = raw_sha256
        self._path = blob_path(raw_sha256)
        self._hashed = _Hashed()
        self._handle = self._open(size)

    @property
    def size(self) -> int:
        return self._hashed.size

    def read(self) -> bytes:
        chunk = self._root.read(
            self._handle, self._path, self._chunk, self._hashed.size
        )
        return self._hashed.take(chunk)

    def chunks(self) -> Iterator[bytes]:
        while True:
            from_thread.check_cancelled()
            chunk = self.read()
            if not chunk:
                return
            yield chunk

    def finish(self) -> None:
        if self._hashed.digest != self._digest:
            msg = (
                f"the blob {self._digest} does not hash to its name: its bytes hash"
                f" to {self._hashed.digest}"
            )
            raise BlobMismatchError(msg)

    def close(self) -> None:
        self._root.close_handle(self._handle, self._path)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if kind is None:
            self.close()
            return
        with suppress(StoreError):
            self.close()

    def _open(self, size: int | None) -> int:
        missing = f"the blob {self._digest} is missing from the store"
        with _Handles(self._root) as handles:
            opened = self._root.directory(self._path.parent, create=False)
            if opened is None:
                raise BlobMismatchError(missing)
            handles.add(opened.handle, self._path.parent)
            handle = self._root.open_file(opened.handle, self._path)
            if handle is None:
                raise BlobMismatchError(missing)
            handles.add(handle, self._path)
            held = self._root.status(handle, self._path).size
            if size is not None and held != size:
                msg = (
                    f"the blob {self._digest} holds {held} bytes, not the {size}"
                    " bytes recorded for it"
                )
                raise BlobMismatchError(msg)
            handles.hand_over(handle)
            return handle


class _Handles:
    # The descriptors that a method opened so far. When the method fails,
    # each is closed and a failure to close passed over, so that the method's
    # error goes on. When it ends otherwise, those it did not hand over are
    # closed, and the first failure to close is raised.

    def __init__(self, root: StoreRoot) -> None:
        self._root = root
        self._held: list[tuple[int, PurePosixPath]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        held, self._held = self._held, []
        if kind is None:
            _close_all(self._root, reversed(held))
            return
        for handle, path in reversed(held):
            with suppress(StoreError):
                self._root.close_handle(handle, path)

    def add(self, handle: int, path: PurePosixPath) -> int:
        self._held.append((handle, path))
        return handle

    def close_one(self, handle: int) -> None:
        (path,) = [path for held, path in self._held if held == handle]
        self._held.remove((handle, path))
        self._root.close_handle(handle, path)

    def hand_over(self, *handles: int) -> None:
        # Closes every other descriptor. If a close fails, the block fails,
        # and the ones handed over are closed as it ends.
        others = [entry for entry in self._held if entry[0] not in handles]
        self._held = [entry for entry in self._held if entry[0] in handles]
        _close_all(self._root, reversed(others))
        self._held = []


def _close_all(root: StoreRoot, handles: Iterable[tuple[int, PurePosixPath]]) -> None:
    # Closes each descriptor, and raises the first failure once each is tried.
    failure: StoreError | None = None
    for handle, path in handles:
        try:
            root.close_handle(handle, path)
        except StoreError as error:
            failure = failure or error
    if failure is not None:
        raise failure


def _sync_parents(root: StoreRoot, created: tuple[PurePosixPath, ...]) -> None:
    # Makes each created directory durable in its parent, from the deepest.
    for path in reversed(created):
        parent = path.parent
        if parent == ROOT:
            root.sync(root.handle, ROOT)
            continue
        opened = root.directory(parent, create=False)
        if opened is None:
            msg = f"{describe(parent)} was removed before it was synced"
            raise StoreUnusableError(msg)
        with _Handles(root) as handles:
            root.sync(handles.add(opened.handle, parent), parent)


def _content(chunks: Iterator[bytes], check: Callable[[], None], origin: Origin) -> str:
    # The content digest of a file's chunks, read to their end, and then the
    # check of its raw digest. A raw digest that fails ranks before a gzip
    # file that the decoder rejects, because then the file is not the one
    # whose content was asked for.
    try:
        content = content_sha256(chunks)
    except InvalidGzipError as error:
        _drain(chunks)
        check()
        error.attach_origin(origin)
        raise
    _drain(chunks)
    check()
    return content


def _drain(chunks: Iterator[bytes]) -> None:
    deque(chunks, maxlen=0)

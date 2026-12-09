# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Opening one store for one run, or for reading, and closing it on every exit path.

ADR 0037 keeps the store in one directory, and a run uses it from its first
request to its last. `open_run` composes the store's parts for one run, in
this order:

1. It resolves the store's location from the environment, the platform,
   and the home directory, as `provsnap._store.layout.store_location` says
   (ADR 0078).
2. It opens the store's root, creating it and each missing directory above
   it when they are missing, and checks it (ADR 0073). A root that this
   open creates is made durable in its parent, and so is each directory
   created above it, up to the first that existed, as every new name of the
   store is (ADR 0037).
3. It checks each directory that every store holds, creating the missing
   ones.
4. It takes the store lock shared. While `gc` or a rebuild holds it, the
   run waits for it without a limit, and a cancellation ends the wait. One
   notice goes first to the callable that its caller passes (ADR 0080).
5. It opens the catalog by its checked open (ADR 0074), which migrates an
   older version, the run's blob store over the files and the catalog, and
   the run's journal, whose sink the caller hands to the run's one network
   client (ADR 0079).

The run's store exposes its files and its catalog, over which the engine
composes the run's table store and adds each table's row, since this
module imports no table store. It also exposes its snapshot writer, which
takes the lock's bytes and the retrieval manifest's.

The caller opens its network client inside the context and closes it
before the context exits, so that the journal's last line is the client's
`closed` event. On every way out, the context then closes the parts in the
reverse order, each in a shielded scope with a bound (ADR 0009). It closes
the journal, then clears the run's temporary files, keeping the partials
that a later run could resume when the run ended in any way but its own
normal return (ADR 0075). It then closes the catalog, lets the store lock
go, and closes the root. After a run that failed, a close that fails is
passed over, so that the run's own error goes on; after a run that
returned, it is raised.

**A store opened for reading.**
`open_read` opens the store as `verify` uses it (ADR 0088): it writes no
journal, blob, partial, or snapshot, and creates no store. A missing root is not
created, and the context then yields no files, catalog, or blobs. An
existing root is opened and checked, and so is each directory that every
store holds, none of them created. The store lock is held shared, as a
run holds it (ADR 0080); its file is created when it is missing, since
`gc` and the rebuild must see the hold. The catalog is opened when it
exists, by the same checked open, which migrates an older version as every
open does; a missing catalog is not created, and the context then yields
no catalog or blobs. The store's files draw no temporary name, so no
temporary file can be created through them. Reading a blob through the
blob store may still delete a damaged blob's revalidation rows before it
raises, which heals the next `lock` (ADR 0072).
"""

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

import anyio
from anyio import to_thread

from provsnap._core.errors import InternalError, StoreError
from provsnap._net.policy import POLICIES
from provsnap._ports import Clock
from provsnap._store.blobs import StoreBlobs
from provsnap._store.catalog import CatalogSettings, SqliteCatalog
from provsnap._store.disk import (
    NO_ROOM,
    Access,
    Disk,
    StoreRoot,
    SystemDisk,
    describe,
    error_name,
)
from provsnap._store.errors import IoFailedError, NoSpaceError, StoreUnusableError
from provsnap._store.files import CHUNK_SIZE, StoreFiles
from provsnap._store.journal import QUEUE_EVENTS, Journal, open_journal
from provsnap._store.layout import ROOT, RandomSource, store_location
from provsnap._store.lock import shared_lock
from provsnap._store.snapshots import WrittenSnapshot, write_snapshot

_CLOSE_GRACE = POLICIES.default.numbers.close_grace


@dataclass(frozen=True, slots=True, kw_only=True)
class RunOptions:
    """How a run opens its store, which a run leaves at its defaults.

    Attributes:
        disk: The store's system calls: the system's own, or a test's fake
            of the seam.
        catalog: How the catalog is opened, or `None` for its defaults; its
            close takes the run's `close_grace` in either case.
        chunk_size: The most bytes that one read or write of a file moves.
        journal_bound: The most events that wait for the journal's writer.
        close_grace: How long each part's close may wait, the catalog's
            included, in seconds: the default policy's grace for a canceled
            run's cleanup (ADR 0064).
    """

    disk: Disk = field(default_factory=SystemDisk)
    catalog: CatalogSettings | None = None
    chunk_size: int = CHUNK_SIZE
    journal_bound: int = QUEUE_EVENTS
    close_grace: float = _CLOSE_GRACE


class RunStore:
    """One run's open store: its files, catalog, blob store, journal, and snapshots."""

    def __init__(
        self,
        *,
        location: Path,
        files: StoreFiles,
        catalog: SqliteCatalog,
        blobs: StoreBlobs,
        journal: Journal,
    ) -> None:
        """Hold the parts that `open_run` opened.

        Args:
            location: The store's root, as an absolute path.
            files: The store's files.
            catalog: The store's catalog.
            blobs: The run's blob store, over the files and the catalog.
            journal: The run's journal.
        """
        self._location = location
        self._files = files
        self._catalog = catalog
        self._blobs = blobs
        self._journal = journal

    @property
    def location(self) -> Path:
        """The store's root, as an absolute path, which is the user's own."""
        return self._location

    @property
    def files(self) -> StoreFiles:
        """The store's files, over which the run's table store is built."""
        return self._files

    @property
    def catalog(self) -> SqliteCatalog:
        """The store's catalog, both `Catalog` and `SnapshotCatalog` of the ports."""
        return self._catalog

    @property
    def blobs(self) -> StoreBlobs:
        """The run's blob store, the `BlobStore` of `provsnap._ports`."""
        return self._blobs

    @property
    def journal(self) -> Journal:
        """The run's journal, whose sink the run's one network client takes."""
        return self._journal

    @property
    def run_id(self) -> str:
        """The run's ID."""
        return self._journal.run_id

    async def write_snapshot(
        self, lock: bytes, *, manifest: bytes | None
    ) -> WrittenSnapshot:
        """Write a snapshot, once the run has succeeded, as `write_snapshot` does.

        The run's retrieval manifest goes first, then the lock, then the link
        to the run's journal, and then the snapshot's rows.

        Args:
            lock: The lock's bytes, which the strict lock reader must accept.
            manifest: The bytes of the retrieval manifest that the lock
                names, or `None` when it names none.

        Returns:
            The snapshot's ID, and whether an existing `snapshot.lock` was kept.
        """
        return await write_snapshot(
            self._files, self._catalog, lock, manifest=manifest, run_id=self.run_id
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ReadStore:
    """A store opened for reading, with each part that exists.

    Attributes:
        location: The store's root, as an absolute path, which is the user's
            own.
        files: The store's files, through which no temporary file can be
            created, or `None` when the root is missing.
        catalog: The store's catalog, migrated to this provsnap's version, or
            `None` when the root or the catalog is missing.
        blobs: The blob store over the files and the catalog, through which
            blobs are found and read, or `None` when the catalog is missing.
    """

    location: Path
    files: StoreFiles | None
    catalog: SqliteCatalog | None
    blobs: StoreBlobs | None


@asynccontextmanager
async def open_run(  # noqa: PLR0913 - the run's parts, each a keyword after the environment
    environ: Mapping[str, str],
    *,
    platform: str,
    home: Path,
    access: Access,
    clock: Clock,
    source: RandomSource,
    notice: Callable[[str], object],
    options: RunOptions | None = None,
) -> AsyncGenerator[RunStore]:
    """Open the store for one run, and close it on every way out of the context.

    Args:
        environ: The environment's variables, from which `PROVSNAP_HOME` or
            the default location is read.
        platform: The platform, as `sys.platform` names it.
        home: The user's home directory.
        access: Who runs provsnap, and whether the store is declared shared.
        clock: The clock: the run's start, the waits for the store lock and
            for a busy catalog, and the time of each new partial file.
        source: The source of random bits for the run's ID and the temporary
            files' names, a `random.SystemRandom` in the process (ADR 0008).
        notice: What is handed the store lock's notice, once, when the run
            must wait for another provsnap process.
        options: How the store is opened, or `None` for the defaults.

    Yields:
        The run's open store.

    Raises:
        StoreUnusableError: If the location is not an absolute path, or the
            root, a directory, or a file of the store fails its checks or
            cannot be created or opened.
        CatalogUnusableError: If the catalog cannot be trusted.
        StoreLockedError: If the catalog stays busy past its bound, or one of
            the parts cannot be closed within its bound.
        NoSpaceError: If the disk has no room for what the store writes.
        IoFailedError: If a system call fails otherwise.
        BaseExceptionGroup: Once the journal is open, what the block raised
            and the journal's own failure, as the journal's context raises
            them; see `provsnap._store.journal.open_journal`.
    """
    options = options or RunOptions()
    location = store_location(environ, platform, home)
    disk, grace = options.disk, options.close_grace
    root = await to_thread.run_sync(lambda: _open_root(disk, location, access))
    async with _closing(lambda: _close_root(root, grace)):
        files = StoreFiles(root, source, chunk_size=options.chunk_size)
        await to_thread.run_sync(lambda: files.check_directories(create=True))
        async with shared_lock(root, clock=clock, notice=notice, close_grace=grace):
            settings = replace(options.catalog or CatalogSettings(), close_grace=grace)
            catalog = await SqliteCatalog.open(
                root, location, clock=clock, settings=settings
            )
            async with _closing(catalog.close):
                blobs = StoreBlobs(files, catalog, clock=clock, close_grace=grace)
                async with (
                    _closed_run(blobs),
                    open_journal(
                        root,
                        clock=clock,
                        source=source,
                        bound=options.journal_bound,
                        close_grace=grace,
                    ) as journal,
                ):
                    yield RunStore(
                        location=location,
                        files=files,
                        catalog=catalog,
                        blobs=blobs,
                        journal=journal,
                    )


@asynccontextmanager
async def open_read(  # noqa: PLR0913 - the store's parts, each a keyword after the environment
    environ: Mapping[str, str],
    *,
    platform: str,
    home: Path,
    access: Access,
    clock: Clock,
    notice: Callable[[str], object],
    options: RunOptions | None = None,
) -> AsyncGenerator[ReadStore]:
    """Open the store for reading only, and close it on every way out of the context.

    Args:
        environ: The environment's variables, from which `PROVSNAP_HOME` or
            the default location is read.
        platform: The platform, as `sys.platform` names it.
        home: The user's home directory.
        access: Who runs provsnap, and whether the store is declared shared.
        clock: The clock through which the waits for the store lock and for a
            busy catalog wait.
        notice: What is handed the store lock's notice, once, when the open
            must wait for another provsnap process.
        options: How the store is opened, or `None` for the defaults; its
            journal's bound goes unused.

    Yields:
        The store's parts that exist, open.

    Raises:
        StoreUnusableError: If the location is not an absolute path, or the
            root, a directory, or a file of the store fails its checks or
            cannot be opened.
        CatalogUnusableError: If the catalog cannot be trusted.
        StoreLockedError: If the catalog stays busy past its bound, or one of
            the parts cannot be closed within its bound.
        NoSpaceError: If the disk has no room for the catalog's migration.
        IoFailedError: If a system call fails otherwise.
    """
    options = options or RunOptions()
    location = store_location(environ, platform, home)
    disk, grace = options.disk, options.close_grace
    root = await to_thread.run_sync(lambda: _open_existing_root(disk, location, access))
    if root is None:
        yield ReadStore(location=location, files=None, catalog=None, blobs=None)
        return
    async with _closing(lambda: _close_root(root, grace)):
        files = StoreFiles(root, _NoDraws(), chunk_size=options.chunk_size)
        await to_thread.run_sync(lambda: files.check_directories(create=False))
        async with shared_lock(
            root, clock=clock, notice=notice, close_grace=grace, read_only=True
        ):
            settings = replace(options.catalog or CatalogSettings(), close_grace=grace)
            catalog = await SqliteCatalog.open_existing(
                root,
                location,
                clock=clock,
                settings=settings,
                read_only_fallback=True,
            )
            if catalog is None:
                yield ReadStore(
                    location=location, files=files, catalog=None, blobs=None
                )
                return
            async with _closing(catalog.close):
                blobs = StoreBlobs(files, catalog, clock=clock, close_grace=grace)
                async with _closing(lambda: blobs.close(returned=True)):
                    yield ReadStore(
                        location=location, files=files, catalog=catalog, blobs=blobs
                    )


class _NoDraws:
    # The source of random bits of a store opened for reading, which creates
    # no temporary file, and so draws no name for one.
    def getrandbits(self, k: int, /) -> int:
        msg = f"a store opened for reading creates no temporary file ({k} bits drawn)"
        raise InternalError(msg)


@asynccontextmanager
async def _closing(close: Callable[[], Awaitable[None]]) -> AsyncGenerator[None]:
    # Each close shields and bounds itself. After a block that failed, a
    # failure to close is passed over, so that the block's error goes on.
    try:
        yield
    except BaseException:
        with suppress(StoreError):
            await close()
        raise
    await close()


@asynccontextmanager
async def _closed_run(blobs: StoreBlobs) -> AsyncGenerator[None]:
    # The run's temporaries are cleared once the journal has closed. A run
    # that ends by anything but its own normal return keeps its resumable
    # partials: an error, an interrupt, or a cancellation, through which a
    # Ctrl-C reaches it (ADR 0075).
    try:
        yield
    except BaseException:
        with suppress(StoreError):
            await blobs.close(returned=False)
        raise
    await blobs.close(returned=True)


async def _close_root(root: StoreRoot, grace: float) -> None:
    with anyio.move_on_after(grace, shield=True):
        await to_thread.run_sync(root.close, abandon_on_cancel=True)


def _open_root(disk: Disk, location: Path, access: Access) -> StoreRoot:
    # Runs in a worker thread. A root that the open creates, with any
    # directory above it, is durable only once each is synced in its parent,
    # up to the first that existed (ADR 0037).
    existed = _first_existing(disk, location)
    root = StoreRoot.open(disk, location, access)
    if existed is None or existed == location:
        return root
    try:
        for directory in (location, *location.parents):
            if directory == existed:
                break
            _sync_directory(disk, directory.parent)
    except BaseException:
        with suppress(StoreError):
            root.close()
        raise
    return root


def _open_existing_root(disk: Disk, location: Path, access: Access) -> StoreRoot | None:
    # Runs in a worker thread. The root, opened and checked as
    # `StoreRoot.open` checks a root that exists, or `None` when it is
    # missing; nothing is created.
    try:
        handle = disk.open_root(location)
    except FileNotFoundError:
        return None
    except OSError as error:
        msg = f"{describe(ROOT)} cannot be opened ({error_name(error)})"
        raise StoreUnusableError(msg) from error
    root = StoreRoot(disk, handle, access)
    try:
        root.check_directory(root.status(handle, ROOT), ROOT)
    except BaseException:
        with suppress(StoreError):
            root.close()
        raise
    return root


def _first_existing(disk: Disk, location: Path) -> Path | None:
    # The nearest of the root and the directories above it that exists, or
    # `None` when one cannot be told, as when a directory cannot be read; the
    # root's own open then reports what is wrong.
    for directory in (location, *location.parents):
        try:
            handle = disk.open_root(directory)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        with suppress(OSError):
            disk.close(handle)
        return directory
    return None


def _sync_directory(disk: Disk, directory: Path) -> None:
    # A directory above the root, which a message never names, since where
    # the store lies is the user's own.
    try:
        handle = disk.open_root(directory)
    except OSError as error:
        raise _failure(_Done.OPENED, error) from error
    try:
        disk.sync(handle)
    except OSError as error:
        with suppress(OSError):
            disk.close(handle)
        raise _failure(_Done.SYNCED, error) from error
    try:
        disk.close(handle)
    except OSError as error:
        raise _failure(_Done.CLOSED, error) from error


class _Done(StrEnum):
    # What a call does to a directory above the root, as a message words it.
    OPENED = "opened"
    SYNCED = "synced"
    CLOSED = "closed"


def _failure(done: _Done, error: OSError) -> StoreError:
    subject = f"a directory above the store's root cannot be {done}"
    name = error_name(error)
    if error.errno in NO_ROOM:
        return NoSpaceError(f"{subject}: the disk has no room ({name})")
    return IoFailedError(f"{subject} ({name})")

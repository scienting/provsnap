# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The operations under the exclusive store lock: the removals of `gc`, the rebuild.

ADR 0037 has `gc` remove blobs that no snapshot references, only when the
user asks, and makes the catalog an index that can be rebuilt from the
files. ADR 0080 settles how each runs. Both hold the store lock
exclusively from start to end, and fail at once with `store.locked` when
another process holds it, shared or not, so no run is open while they
work. Their commands are the engine milestone's: the caller opens the
store's root with `provsnap._store.disk.StoreRoot.open`, passes it with
the root's location, and closes it afterward.

**`gc`.**
`collect_garbage` lists the store, decides with the pure rule of
`provsnap._store.gc`, and removes what the rule selects. The listing names
only what the layout of `provsnap._store.layout` names: each entry below
`blobs/sha256/` at the path of a digest, as `blob_digest` finds it, and
each entry of `tmp/` whose name `is_temporary_name` accepts. Everything
else stays where it is, as do `runs/`, `snapshots/`, and `tables/`, which
the walk never enters: `gc` removes no table. The rule then takes the
listing, the set of `raw_sha256` values that the snapshots reference, and
the wall-clock time.

The caller passes a callable that reads the referenced set from the files
under `snapshots/`, never from the catalog's rows (ADR 0037, ADR 0087).
`gc` calls it once it holds the store lock, before it opens the catalog or
lists anything, so that no run can write a snapshot between the read and
the removals. A failure of the callable ends `gc` before anything is removed.

A blob goes in two steps: one transaction of the catalog deletes its row,
its encodings, and its revalidation rows, and then its file is removed.
So every blob row has its file at every point, and a crash between the two
steps leaves a file without a row, which the next `gc` removes again. A
temporary file goes the same way, its partial's row first when it is a
partial download. A file is removed only while it is the regular file that
the listing found, on the same device and inode and with the same
modification time, so neither a link nor a file that changed since is
removed.

**The rebuild.**
`rebuild_catalog` builds a new catalog in `tmp/` with
`provsnap._store.catalog.SqliteCatalog.build`, which gives it the
catalog's mode for the store's kind, since it becomes the catalog. It
walks `blobs/` as `gc` does, reads each blob through the hashing reader,
and gives the new catalog a row for each blob whose bytes hash to its
name. It then walks `tables/`, and gives a record set's row to each table
that verifies against the digest it is stored under, through a callable
that its caller passes, since the table store is the engine's to compose.
Last, it walks `snapshots/`, and gives a snapshot's rows to each
`snapshot.lock` that the strict lock reader accepts with the ID that its
directory is named by, whether or not its record sets' tables got rows.
No encoding, revalidation, or partial row is rebuilt, since the files
cannot tell them. The rebuild deletes nothing: it skips each entry that
yields no row, without following it, and returns each with its reason.
Such an entry has a name outside the layout, or a blob's name under other
fan-out directories than its own. It may also be a link, an entry of the
wrong kind, or the file that a table's or a snapshot's directory lacks. A
blob whose bytes do not hash to its name is skipped too, and the next
promotion of its digest heals it (ADR 0072). So is a gzip blob that the
decoder rejects, whose content digest no row could hold. So is a table that
fails its verification, which the next `lock` that needs it writes again,
and a `snapshot.lock` that the reader refuses or that is another
snapshot's.

Once the new catalog is closed and synced, it is moved into place:

1. A log that a crash left beside the old catalog is first merged into
   it. Such a log is a write-ahead log that holds bytes, or a rollback
   journal whose first byte is not zero, which SQLite plays back as hot;
   SQLite ignores a journal whose first byte is zero. The old catalog is
   opened through the checked open and closed, and SQLite ends the close
   by applying the log and removing it. Its last transactions are then in
   the old catalog's own file, so removing its side files loses none of
   them; otherwise a crash before the rename could bring back rows that a
   `gc` had deleted, without their files. A log that is still there after
   the close stops the rebuild with `store.locked` before anything is
   removed, since another process may hold the old catalog open.
   An old catalog that the checked open refuses after its connection is
   merged all the same, since the refused open's close is the last
   connection. One that it refuses before the connection, such as a
   private store's catalog that is not the user's own or that others can
   write, keeps its log until step 2 removes it. A crash between that
   removal and the rename then leaves the old catalog without its log. A
   later repair of its owner or mode can then bring back rows whose files
   are gone, which the store never trusts over their files.
2. The old catalog's `-wal`, `-shm`, and `-journal` files are removed,
   since SQLite would apply a write-ahead log or a hot rollback journal
   that it finds beside the new catalog to the new catalog, as its own.
   The root is then synced, so that the removals are durable before the
   new catalog takes the name, even where the disk does not keep the order
   of changes to a directory.
3. The new catalog is renamed over `catalog.sqlite`, and the root is
   synced again.

A crash at any step leaves the old catalog or the new one. The old catalog
keeps every transaction it committed, except in the residual case of step
1. A new catalog that a crash left in `tmp/` is a temporary file that `gc`
removes once it is old. A link or anything
else that is not a regular file at `catalog.sqlite` is refused, and left
for the user to remove.

**Threads.**
The walks and removals are synchronous calls on the store's seam, made in
worker threads that poll for cancellation between entries (ADR 0009). Each
blob is hashed in a call of its own, each table is verified by the caller's
callable, and the catalog makes its own calls.
"""

from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Generator,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath

import anyio
from anyio import from_thread, to_thread

from provsnap._core.canonical import DIGEST_PREFIX, is_digest_string, misuse
from provsnap._core.errors import (
    DataError,
    IntegrityError,
    InternalError,
    InvalidGzipError,
    ProvsnapError,
    StoreError,
)
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._net.policy import POLICIES
from provsnap._ports import BlobRecord, Clock, SnapshotRow, TableRecord
from provsnap._store.catalog import CatalogSettings, SqliteCatalog
from provsnap._store.disk import FileKind, FileStatus, StoreRoot, describe
from provsnap._store.errors import (
    BlobMismatchError,
    CatalogUnusableError,
    StoreLockedError,
    StoreUnusableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.gc import (
    GRACE_PERIOD,
    ListedBlob,
    ListedTemporary,
    select_removals,
)
from provsnap._store.layout import (
    BLOBS,
    CATALOG,
    ROOT,
    SNAPSHOT_LOCK_NAME,
    SNAPSHOT_RUNS_NAME,
    SNAPSHOTS,
    TABLE_NAME,
    TABLES,
    TMP,
    RandomSource,
    TemporaryKind,
    blob_digest,
    blob_path,
    catalog_journal,
    catalog_side_files,
    fan_out_directory,
    is_fan_out_name,
    is_temporary_name,
    manifest_run_id,
    snapshot_digest,
    snapshot_directory,
    snapshot_lock_path,
    table_digest,
    table_directory,
    table_path,
    temporary_path,
)
from provsnap._store.lock import exclusive_lock
from provsnap._store.snapshots import read_whole, snapshot_row

# The bound of shielded cleanup (ADR 0009), whose 5 seconds live in the
# default policy's numbers (ADR 0064), read from there as the store lock
# reads it.
_CLOSE_GRACE = POLICIES.default.numbers.close_grace

_PARTIAL_PREFIX = f"{TemporaryKind.PARTIAL.value}-"


class SkipReason(StrEnum):
    """Why the rebuild gave no row to an entry below a directory that it walked."""

    UNEXPECTED = "unexpected"
    """Its name is not one that the store's layout puts there."""

    MISPLACED = "misplaced"
    """It has a blob's name, under other fan-out directories than its own, or
    it is a `snapshot.lock` that the strict lock reader accepts with another
    snapshot ID than the one that its directory is named by."""

    LINK = "link"
    """It is a symbolic link, which the store never follows."""

    NOT_A_DIRECTORY = "not_a_directory"
    """It has the name of a fan-out directory, a table's directory, or a
    snapshot's directory, and is not a directory."""

    NOT_A_FILE = "not_a_file"
    """It has the name of a blob, a table, or a snapshot's lock, and is not a
    regular file."""

    MISSING = "missing"
    """It is the file that a table's or a snapshot's directory lacks: the
    table's `records.parquet` or the snapshot's `snapshot.lock`."""

    MISMATCH = "mismatch"
    """It is a blob whose bytes do not hash to its name."""

    GZIP_INVALID = "gzip_invalid"
    """It is a blob that hashes to its name, and a gzip file that the decoder
    rejects, so it has no content digest for a row."""

    TABLE_INVALID = "table_invalid"
    """It is a table that fails its verification against the digest that it is
    stored under."""

    LOCK_INVALID = "lock_invalid"
    """It is a `snapshot.lock` that the strict lock reader refuses."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Skipped:
    """An entry that the rebuild skipped and left in place, or a file it lacked.

    Attributes:
        path: Its path below the store's root. A name that the layout does
            not know is the name as listed, which the caller escapes before
            it prints it.
        reason: Why it got no row.
    """

    path: PurePosixPath
    reason: SkipReason


@dataclass(frozen=True, slots=True, kw_only=True)
class Rebuilt:
    """What the rebuild of the catalog did.

    Attributes:
        indexed: How many blobs the new catalog has a row for.
        record_sets: How many record sets' tables it has a row for.
        snapshots: How many snapshots it has rows for.
        skipped: Each entry that it skipped, sorted by path.
    """

    indexed: int
    record_sets: int
    snapshots: int
    skipped: tuple[Skipped, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Collected:
    """What `gc` removed, each kind sorted.

    Attributes:
        blobs: The `raw_sha256` of each blob removed, with its rows.
        temporaries: The name of each temporary file removed, with its
            partial's row where it had one.
    """

    blobs: tuple[str, ...]
    temporaries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Shelf:
    # What a walk found in one directory of blobs, `blobs/sha256/<h0h1>/<h2h3>/`:
    # each entry under a blob's name, whatever its kind, and each other
    # entry, skipped.
    blobs: tuple[ListedBlob, ...]
    skipped: tuple[Skipped, ...]


async def collect_garbage(  # noqa: PLR0913 - the parts of one `gc`, each the caller's
    root: StoreRoot,
    location: Path,
    *,
    referenced: Callable[[], Awaitable[Collection[str]]],
    clock: Clock,
    grace: timedelta = GRACE_PERIOD,
    settings: CatalogSettings | None = None,
) -> Collected:
    """Remove the old blobs that no snapshot references, and the old temporaries.

    Args:
        root: The store's open root.
        location: The root's absolute path, as `root` was opened with it.
        referenced: What reads the `raw_sha256` of each blob that a snapshot
            references, as digest strings, from the files under
            `snapshots/`. It is called once, after the store lock is held and
            before anything else.
        clock: The clock whose wall-clock time ages the files, and through
            which a busy catalog waits.
        grace: How long a file stays after its last change.
        settings: How to open the catalog, or `None` for the defaults.

    Returns:
        What was removed.

    Raises:
        InternalError: If `referenced` is not callable, before the store lock
            is taken; or if a referenced digest is not a digest string, or
            the grace period is not a `timedelta` of zero or more, before
            anything is removed.
        StoreLockedError: If another process holds the store lock, or the
            catalog stays busy past its bound.
        CatalogUnusableError: If the catalog cannot be trusted.
        StoreUnusableError: If a directory on the way fails its checks, or
            the catalog's file cannot be used. Whatever `referenced` raises,
            such as this error for a manifest that cannot be read, ends
            `gc` before anything is removed.
        NoSpaceError: If the disk has no room for the catalog's writes.
        IoFailedError: If any other system call fails.
    """
    if not callable(referenced):
        raise misuse(referenced, "a callable that reads the referenced set")
    async with exclusive_lock(root):
        held = await referenced()
        catalog = await SqliteCatalog.open(
            root, location, clock=clock, settings=settings
        )
        async with _closed_after(catalog):
            blobs = await _listed_blobs(root)
            temporaries = await to_thread.run_sync(partial(_listed_temporaries, root))
            selection = select_removals(
                blobs=blobs,
                temporaries=temporaries,
                referenced=held,
                now=clock.wall(),
                grace=grace,
            )
            found = {blob.raw_sha256: blob.status for blob in blobs}
            removed_blobs: list[str] = []
            for raw in selection.blobs:
                await catalog.remove_blob(raw)
                path = blob_path(raw)
                if await to_thread.run_sync(
                    partial(_remove_listed, root, path, found[raw])
                ):
                    removed_blobs.append(raw)
            aged = {temporary.name: temporary.status for temporary in temporaries}
            removed_temporaries: list[str] = []
            for name in selection.temporaries:
                if name.startswith(_PARTIAL_PREFIX):
                    await catalog.remove_partial(name)
                path = temporary_path(name)
                if await to_thread.run_sync(
                    partial(_remove_listed, root, path, aged[name])
                ):
                    removed_temporaries.append(name)
    return Collected(blobs=tuple(removed_blobs), temporaries=tuple(removed_temporaries))


async def rebuild_catalog(  # noqa: PLR0913 - the parts of one rebuild, each the caller's
    root: StoreRoot,
    location: Path,
    *,
    clock: Clock,
    source: RandomSource,
    verify_table: Callable[[str], Awaitable[TableRecord | None]],
    settings: CatalogSettings | None = None,
) -> Rebuilt:
    """Rebuild the catalog from the files of blobs, tables, and snapshots.

    Args:
        root: The store's open root.
        location: The root's absolute path, as `root` was opened with it.
        clock: The clock through which a busy catalog waits.
        source: The source of the random bits of the new catalog's name.
        verify_table: What verifies the table under a record-set digest
            against that digest, as `TableStore.verify_table` of
            `provsnap._ports` does, and returns its record, or `None` when
            no table lies there. An integrity or data error that it raises
            skips the table; any other error ends the rebuild.
        settings: How to open the catalogs, or `None` for the defaults.

    Returns:
        How many blobs, tables, and snapshots the new catalog indexes, and
        each entry skipped.

    Raises:
        InternalError: If `location` is not an absolute path, the settings
            are malformed, or `verify_table` is not callable or returns
            anything but `None` or the record of the table under the digest
            that it was given.
        StoreLockedError: If another process holds the store lock, a catalog
            stays busy past its bound, or another process keeps the old
            catalog's log from being merged.
        StoreUnusableError: If `catalog.sqlite` is a link or not a regular
            file, a directory on the way fails its checks, or no name can be
            drawn for the new catalog.
        CatalogUnusableError: If SQLite is below the floor or lacks a
            protection.
        NoSpaceError: If the disk has no room.
        IoFailedError: If any other system call fails.
    """
    if not callable(verify_table):
        raise misuse(verify_table, "a callable that verifies a table")
    async with exclusive_lock(root):
        await to_thread.run_sync(partial(_check_catalog_name, root))
        new = await SqliteCatalog.build(
            root, location, clock=clock, source=source, settings=settings
        )
        try:
            files = StoreFiles(root, source)
            indexed, skipped = await _index(root, files, new)
            record_sets = await _index_tables(root, verify_table, new, skipped)
            snapshots = await _index_snapshots(files, new, skipped)
            await new.finish()
        except BaseException:
            # The discard is shielded and bounded; its own failure is passed
            # over, so that the rebuild's error goes on.
            with suppress(StoreError):
                await new.discard()
            raise
        try:
            await _merge_old_log(root, location, clock, settings)
            await to_thread.run_sync(partial(_swap_in, root, new.path))
        except BaseException:
            # Removing by name in `tmp/` is safe even when a cancellation
            # arrived once the rename was made, since the name is then gone.
            # The removal's own failure is passed over, so that the rebuild's
            # error goes on.
            with suppress(StoreError):
                await _bounded(partial(_remove_new, root, new.path))
            raise
        await to_thread.run_sync(partial(root.sync, root.handle, ROOT))
    return Rebuilt(
        indexed=indexed,
        record_sets=record_sets,
        snapshots=snapshots,
        skipped=tuple(sorted(skipped, key=lambda entry: entry.path)),
    )


@asynccontextmanager
async def _closed_after(catalog: SqliteCatalog) -> AsyncGenerator[None]:
    # Close the catalog after the block; after a failure, a failure to close
    # is passed over, so that the block's error goes on. The close is
    # shielded and bounded by the catalog itself.
    try:
        yield
    except BaseException:
        with suppress(StoreError):
            await catalog.close()
        raise
    await catalog.close()


async def _bounded(cleanup: Callable[[], None]) -> None:
    # A cleanup in a worker thread, in a shielded scope bounded by the grace
    # (ADR 0009), as the store lock lets go. Past the bound the thread is
    # passed over and finishes on its own. A limiter of its own keeps it from
    # waiting for a token that other calls hold.
    with anyio.move_on_after(_CLOSE_GRACE, shield=True):
        await to_thread.run_sync(
            cleanup, abandon_on_cancel=True, limiter=anyio.CapacityLimiter(1)
        )


# The walks, each run in a worker thread.


@contextmanager
def _opened(root: StoreRoot, path: PurePosixPath) -> Generator[int | None]:
    # A directory below the root, opened and checked one component at a time,
    # or `None` when it is missing; closed after the block.
    opened = root.directory(path, create=False)
    if opened is None:
        yield None
        return
    try:
        yield opened.handle
    except BaseException:
        with suppress(StoreError):
            root.close_handle(opened.handle, path)
        raise
    root.close_handle(opened.handle, path)


async def _listed_blobs(root: StoreRoot) -> list[ListedBlob]:
    shelves, _ = await to_thread.run_sync(partial(_shelves, root))
    listed: list[ListedBlob] = []
    for first, second in shelves:
        shelf = await to_thread.run_sync(partial(_shelf, root, first, second))
        listed.extend(shelf.blobs)
    return listed


def _shelves(root: StoreRoot) -> tuple[list[tuple[str, str]], list[Skipped]]:
    # The directories of blobs below `blobs/sha256/`, each by its two names,
    # and each entry on the way that is not one.
    skipped: list[Skipped] = []
    top = BLOBS.parent
    with _opened(root, top) as handle:
        if handle is None:
            return [], skipped
        for name in root.entries(handle, top):
            from_thread.check_cancelled()
            if name != BLOBS.name:
                skipped.append(Skipped(path=top / name, reason=SkipReason.UNEXPECTED))
    with _opened(root, BLOBS) as handle:
        if handle is None:
            return [], skipped
        firsts = _fan_out(root, handle, BLOBS, _first_level, skipped)
    shelves: list[tuple[str, str]] = []
    for first in firsts:
        path = fan_out_directory(first)
        with _opened(root, path) as handle:
            if handle is None:
                continue
            seconds = _fan_out(
                root, handle, path, partial(fan_out_directory, first), skipped
            )
        shelves.extend((first, second) for second in seconds)
    return shelves, skipped


def _fan_out(
    root: StoreRoot,
    handle: int,
    path: PurePosixPath,
    child: Callable[[str], PurePosixPath],
    skipped: list[Skipped],
) -> list[str]:
    # The names of the fan-out directories in a directory, each of whose
    # paths `child` builds from its name; every other entry is skipped.
    names: list[str] = []
    for name in root.entries(handle, path):
        from_thread.check_cancelled()
        if not is_fan_out_name(name):
            skipped.append(Skipped(path=path / name, reason=SkipReason.UNEXPECTED))
            continue
        entry = child(name)
        status = root.status_at(handle, entry)
        if status is None:
            continue
        if status.kind is FileKind.LINK:
            skipped.append(Skipped(path=entry, reason=SkipReason.LINK))
        elif status.kind is not FileKind.DIRECTORY:
            skipped.append(Skipped(path=entry, reason=SkipReason.NOT_A_DIRECTORY))
        else:
            names.append(name)
    return names


def _first_level(name: str) -> PurePosixPath:
    return fan_out_directory(name)


def _shelf(root: StoreRoot, first: str, second: str) -> _Shelf:
    path = fan_out_directory(first, second)
    blobs: list[ListedBlob] = []
    skipped: list[Skipped] = []
    with _opened(root, path) as handle:
        if handle is None:
            return _Shelf((), ())
        for name in root.entries(handle, path):
            from_thread.check_cancelled()
            digest = blob_digest(first, second, name)
            if digest is None:
                # A blob's name here lies under other fan-out directories
                # than the ones `blob_path` builds for it.
                named = is_digest_string(DIGEST_PREFIX + name)
                reason = SkipReason.MISPLACED if named else SkipReason.UNEXPECTED
                skipped.append(Skipped(path=path / name, reason=reason))
                continue
            status = root.status_at(handle, blob_path(digest))
            if status is not None:
                blobs.append(ListedBlob(raw_sha256=digest, status=status))
    return _Shelf(tuple(blobs), tuple(skipped))


def _listed_temporaries(root: StoreRoot) -> list[ListedTemporary]:
    listed: list[ListedTemporary] = []
    with _opened(root, TMP) as handle:
        if handle is None:
            return listed
        for name in root.entries(handle, TMP):
            from_thread.check_cancelled()
            if not is_temporary_name(name):
                continue
            status = root.status_at(handle, temporary_path(name))
            if status is not None:
                listed.append(ListedTemporary(name=name, status=status))
    return listed


def _remove_listed(root: StoreRoot, path: PurePosixPath, listed: FileStatus) -> bool:
    # Remove a file that `gc` selected, only while it is the regular file
    # that the listing found, unchanged since; say whether it went.
    with _opened(root, path.parent) as handle:
        if handle is None:
            return False
        found = root.status_at(handle, path)
        if found is None or not _unchanged(found, listed):
            return False
        return root.remove(handle, path)


def _unchanged(found: FileStatus, listed: FileStatus) -> bool:
    return found.kind is FileKind.REGULAR and (
        found.device,
        found.inode,
        found.modified_ns,
    ) == (listed.device, listed.inode, listed.modified_ns)


# The rebuild.


async def _index(
    root: StoreRoot, files: StoreFiles, new: SqliteCatalog
) -> tuple[int, list[Skipped]]:
    # Give the new catalog a row for each blob that passes the hashing read,
    # one transaction for each directory of blobs.
    shelves, skipped = await to_thread.run_sync(partial(_shelves, root))
    indexed = 0
    for first, second in shelves:
        shelf = await to_thread.run_sync(partial(_shelf, root, first, second))
        skipped.extend(shelf.skipped)
        records: list[BlobRecord] = []
        for blob in shelf.blobs:
            path = blob_path(blob.raw_sha256)
            if blob.status.kind is FileKind.LINK:
                skipped.append(Skipped(path=path, reason=SkipReason.LINK))
                continue
            if blob.status.kind is not FileKind.REGULAR:
                skipped.append(Skipped(path=path, reason=SkipReason.NOT_A_FILE))
                continue
            try:
                digests = await to_thread.run_sync(
                    partial(files.blob_digests, blob.raw_sha256)
                )
            except BlobMismatchError:
                skipped.append(Skipped(path=path, reason=SkipReason.MISMATCH))
                continue
            except InvalidGzipError:
                skipped.append(Skipped(path=path, reason=SkipReason.GZIP_INVALID))
                continue
            records.append(
                BlobRecord(
                    raw_sha256=digests.raw_sha256,
                    size=digests.size,
                    content_sha256=digests.content_sha256,
                )
            )
        if records:
            await new.add_rebuilt_blobs(records)
            indexed += len(records)
    return indexed, skipped


async def _index_tables(
    root: StoreRoot,
    verify_table: Callable[[str], Awaitable[TableRecord | None]],
    new: SqliteCatalog,
    skipped: list[Skipped],
) -> int:
    # Give the new catalog a row for each table that verifies against the
    # digest it is stored under, in one transaction.
    digests = await to_thread.run_sync(partial(_listed_tables, root, skipped))
    records: list[TableRecord] = []
    for digest in digests:
        path = table_path(digest)
        try:
            record = await verify_table(digest)
        except (IntegrityError, DataError):
            skipped.append(Skipped(path=path, reason=SkipReason.TABLE_INVALID))
            continue
        if record is None:
            skipped.append(Skipped(path=path, reason=SkipReason.MISSING))
            continue
        if type(record) is not TableRecord or record.digest != digest:
            msg = (
                "the table's verifier returned the record of another table than"
                " the one under the digest that it was given"
            )
            raise InternalError(msg)
        records.append(record)
    if records:
        await new.add_rebuilt_record_sets(records)
    return len(records)


def _listed_tables(root: StoreRoot, skipped: list[Skipped]) -> list[str]:
    # The digest of each directory of `tables/` that holds a regular file under
    # the table's name; every other entry on the way is skipped.
    listed: list[str] = []
    for digest in _directories(root, TABLES, table_digest, skipped):
        directory = table_directory(digest)
        with _opened(root, directory) as handle:
            if handle is None:
                continue
            for name in root.entries(handle, directory):
                from_thread.check_cancelled()
                if name != TABLE_NAME:
                    entry = Skipped(path=directory / name, reason=SkipReason.UNEXPECTED)
                    skipped.append(entry)
            if _is_file(root, handle, table_path(digest), skipped):
                listed.append(digest)
    return listed


async def _index_snapshots(
    files: StoreFiles, new: SqliteCatalog, skipped: list[Skipped]
) -> int:
    # Give the new catalog the rows of each snapshot whose lock the strict
    # reader accepts with the ID that its directory is named by, one
    # snapshot read in each worker-thread call, and all rows in one
    # transaction.
    root = files.root
    snapshot_ids = await to_thread.run_sync(
        partial(_directories, root, SNAPSHOTS, snapshot_digest, skipped)
    )
    rows: list[SnapshotRow] = []
    for snapshot_id in snapshot_ids:
        row = await to_thread.run_sync(
            partial(_snapshot_row, files, snapshot_id, skipped)
        )
        if row is not None:
            rows.append(row)
    if rows:
        await new.add_rebuilt_snapshots(rows)
    return len(rows)


def _snapshot_row(
    files: StoreFiles, snapshot_id: str, skipped: list[Skipped]
) -> SnapshotRow | None:
    # One snapshot's rows, from its lock; every entry of its directory that
    # the layout does not put there is skipped.
    root = files.root
    directory = snapshot_directory(snapshot_id)
    path = snapshot_lock_path(snapshot_id)
    with _opened(root, directory) as handle:
        if handle is None:
            return None
        for name in root.entries(handle, directory):
            from_thread.check_cancelled()
            known = name in {SNAPSHOT_LOCK_NAME, SNAPSHOT_RUNS_NAME}
            if not known and manifest_run_id(name) is None:
                entry = Skipped(path=directory / name, reason=SkipReason.UNEXPECTED)
                skipped.append(entry)
        if not _is_file(root, handle, path, skipped):
            return None
        data = read_whole(
            root, handle, path, chunk_size=files.chunk_size, limit=MAX_LOCK_SIZE
        )
    if data is None:
        skipped.append(Skipped(path=path, reason=SkipReason.MISSING))
        return None
    try:
        lock = read_lock(data)
    except ProvsnapError:
        skipped.append(Skipped(path=path, reason=SkipReason.LOCK_INVALID))
        return None
    if lock.snapshot_id != snapshot_id:
        skipped.append(Skipped(path=path, reason=SkipReason.MISPLACED))
        return None
    return snapshot_row(lock)


def _directories(
    root: StoreRoot,
    top: PurePosixPath,
    named: Callable[[object], str | None],
    skipped: list[Skipped],
) -> list[str]:
    # The digest that `named` reads from the name of each directory in `top`;
    # every other entry is skipped.
    found: list[str] = []
    with _opened(root, top) as handle:
        if handle is None:
            return found
        for name in root.entries(handle, top):
            from_thread.check_cancelled()
            digest = named(name)
            path = top / name
            if digest is None:
                skipped.append(Skipped(path=path, reason=SkipReason.UNEXPECTED))
                continue
            status = root.status_at(handle, path)
            if status is None:
                continue
            if status.kind is FileKind.LINK:
                skipped.append(Skipped(path=path, reason=SkipReason.LINK))
            elif status.kind is not FileKind.DIRECTORY:
                skipped.append(Skipped(path=path, reason=SkipReason.NOT_A_DIRECTORY))
            else:
                found.append(digest)
    return found


def _is_file(
    root: StoreRoot, handle: int, path: PurePosixPath, skipped: list[Skipped]
) -> bool:
    # Whether the entry is a regular file; a missing one, a link, or another
    # kind is skipped.
    status = root.status_at(handle, path)
    if status is None:
        skipped.append(Skipped(path=path, reason=SkipReason.MISSING))
        return False
    if status.kind is FileKind.LINK:
        skipped.append(Skipped(path=path, reason=SkipReason.LINK))
        return False
    if status.kind is not FileKind.REGULAR:
        skipped.append(Skipped(path=path, reason=SkipReason.NOT_A_FILE))
        return False
    return True


def _check_catalog_name(root: StoreRoot) -> None:
    # Refuse a link, or anything else that is not a regular file, under the
    # catalog's name; a missing catalog is fine.
    found = root.status_at(root.handle, CATALOG)
    if found is not None:
        root.check_file(found, CATALOG)


def _logs(root: StoreRoot) -> tuple[PurePosixPath, ...]:
    # The logs beside the old catalog that hold what its own file may lack,
    # as SQLite reads them. One is a write-ahead log that holds bytes; the
    # other is a rollback journal whose first byte is not zero, which SQLite
    # plays back as hot. SQLite ignores a journal whose first byte is zero.
    found = root.status_at(root.handle, CATALOG)
    if found is None or found.kind is not FileKind.REGULAR:
        return ()
    wal, _ = catalog_side_files(CATALOG)
    journal = catalog_journal(CATALOG)
    held: list[PurePosixPath] = []
    if _holds_bytes(root, wal):
        held.append(wal)
    if _holds_bytes(root, journal) and _first_byte(root, journal) != 0:
        held.append(journal)
    return tuple(held)


def _holds_bytes(root: StoreRoot, path: PurePosixPath) -> bool:
    status = root.status_at(root.handle, path)
    return status is not None and status.kind is FileKind.REGULAR and status.size > 0


def _first_byte(root: StoreRoot, path: PurePosixPath) -> int | None:
    # The file's first byte, read through the seam; `None` when it is gone.
    handle = root.open_file(root.handle, path)
    if handle is None:
        return None
    try:
        first = root.read(handle, path, 1, 0)
    except BaseException:
        with suppress(StoreError):
            root.close_handle(handle, path)
        raise
    root.close_handle(handle, path)
    return first[0] if first else None


async def _merge_old_log(
    root: StoreRoot,
    location: Path,
    clock: Clock,
    settings: CatalogSettings | None,
) -> None:
    # Step 1 of the move: merge into the old catalog what its log holds.
    if not await to_thread.run_sync(partial(_logs, root)):
        return
    try:
        old = await SqliteCatalog.open(root, location, clock=clock, settings=settings)
    except (CatalogUnusableError, StoreUnusableError):
        # A refusal after the connection has merged the log at the refused
        # open's close. A refusal before it keeps the log, which the swap
        # then removes unmerged: the residual risk of the module's step 1.
        return
    await old.close()
    remaining = await to_thread.run_sync(partial(_logs, root))
    if remaining:
        msg = (
            f"{describe(remaining[0])} still holds transactions after the old"
            " catalog was closed; another process may have the catalog open, so"
            " the rebuild stops before it removes them"
        )
        raise StoreLockedError(msg)


def _swap_in(root: StoreRoot, new: PurePosixPath) -> None:
    # Steps 2 and 3 of the move, up to the rename.
    _check_catalog_name(root)
    wal, shm = catalog_side_files(CATALOG)
    for side in (wal, shm, catalog_journal(CATALOG)):
        root.remove(root.handle, side)
    root.sync(root.handle, ROOT)
    with _opened(root, TMP) as handle:
        if handle is None:
            msg = f"{describe(new)} was removed after it was built"
            raise StoreUnusableError(msg)
        root.rename(handle, new, root.handle, CATALOG)


def _remove_new(root: StoreRoot, new: PurePosixPath) -> None:
    # The cleanup of a new catalog that did not take the catalog's place.
    with _opened(root, TMP) as handle:
        if handle is not None:
            root.remove(handle, new)

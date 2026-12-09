# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The one writer of a snapshot's directory, `snapshots/<hex>/`, and its readers.

ADR 0082 gives the store one function that writes a snapshot's lock, so
that every rule of the lock binds every lock that reaches the disk.
`write_snapshot` takes the lock's bytes and refuses them unless provsnap's
strict lock reader, `provsnap._core.reader.read_lock`, accepts them. It then
builds the snapshot's directory from the snapshot ID that the reader
returns, never from an ID that its caller supplies, named by the ID's 64
hexadecimal digits (ADR 0078). A refusal is a defect in provsnap, an
`InternalError`, exit 1 (ADR 0013); no syntax guard governs how the lock's
parts were built.

The writer places, in this order, the run's retrieval manifest, then
`snapshot.lock`, then the link to the run's journal. It then adds the
snapshot's rows to the catalog. So no `snapshot.lock` is ever in place
without the manifest that its run wrote, and no row without its file.

**The retrieval manifest** (ADR 0088).
The read-back lock's `context.retrieval_manifest` names the manifest's
file, `retrieval-<run_id>.jsonl` by the ID of the run that writes it, with
the SHA-256 of its bytes and its count of rows. That count is its count of
lines: the linefeeds it holds, and one more when its last line has none.
The writer checks the name and the bytes that it is handed against the
lock before it writes anything, and a disagreement is a defect in
provsnap, as a refused lock is, since provsnap builds both. A
lock that names no manifest, as one whose run read nothing, takes none.
The manifest is written in the four steps of ADR 0037 under a temporary
name `tmp/manifest-<32 hex digits>`, read-only, 0444, as `snapshot.lock` is
(ADR 0073). Each run's manifest has a name of its own, so a second run of
one snapshot adds its manifest beside the first's; a regular file under the
name, as after a retry of one run's writer, is replaced.

**The lock**, by the rule of a repeated `lock` (ADR 0088).
`snapshot.lock` is written in the same four steps, under a temporary name
`tmp/snapshot-<32 hex digits>`. A `snapshot.lock` of the same ID may exist
already, as after a second `lock` of one recipe on one upstream state. The
first valid lock stays: the writer keeps it, and writes nothing over it,
only when the strict reader accepts it and returns the same snapshot ID.
It then syncs its directory, as a run killed after its rename may not have
synced the name. The kept lock keeps the first run's `licensing` and
`context`. Any other regular file there is replaced in the four steps, as
a promotion heals a blob (ADR 0072). A link, a directory, or anything else
that is not a regular file under either name is refused with
`store.unusable`, and left for the user to remove. Files are read through
the store's seam, without following a link.

**The journals.**
For each successful run of the snapshot, the first and every later one,
the writer makes a hard link `snapshots/<hex>/runs/<run_id>.jsonl` to that
run's journal, `runs/<run_id>/run.jsonl` (ADR 0079). A hard link is the
journal's own file under a second name, so it needs no link to be followed
when it is read, and it outlives the removal of `runs/<run_id>/`. Lines
that the journal gains after the link, up to its `closed` event, are in it
too. The link's directory is then made durable, with each directory
created on its way.

**The rows.**
Once every file is durable, the writer adds the snapshot's rows to the
catalog: the snapshot ID, and the record-set digest of each of its record
sets ("The Record-Set Digest" in the lock specification). They are taken
from the lock that stays in place, so that the rows equal what the rebuild
restores from it (ADR 0080, ADR 0087).

**The readers.**
`referenced_blobs` reads the set of blobs that the snapshots reference for
`gc`, under the exclusive store lock that `gc` holds: the `raw_sha256` of
every row of every retrieval manifest under `snapshots/`, through a parser
that its caller passes. A manifest or `snapshot.lock` that cannot be read
fails the read with `store.unusable`, and so does a manifest that a lock
names and that is missing or is not the one named. A referenced set that
missed a snapshot would let `gc` delete what the snapshot references
(ADR 0037). `read_manifest` reads one manifest's bytes for `verify`, and
`read_whole` reads a file of the store through the seam, to a bound when it
is given one.

**The bound of a manifest.**
No manifest is read whole without a bound. Each is opened, and its size
taken with `fstat`, before any byte is read, and one larger than the strict
lock reader's cap, `MAX_LOCK_SIZE`, is refused unread; one that grows past
the cap while it is read is refused too. The writer never places a manifest
larger than the cap, so a larger one is not one that provsnap wrote, and it
is read as one that disagrees with its lock: `referenced_blobs` fails with
`store.unusable`, and `read_manifest` with `store.manifest_mismatch`.

The work runs in worker-thread calls, which poll for cancellation between
their chunks (ADR 0009); a temporary file of a write that fails or is
canceled is removed in that call.
"""

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath

from anyio import from_thread, to_thread

from provsnap._core.canonical import digest, misuse
from provsnap._core.errors import InternalError, ProvsnapError, StoreError
from provsnap._core.lock import Lock, RetrievalManifest
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._ports import SnapshotCatalog, SnapshotRow
from provsnap._store.disk import StoreRoot, describe
from provsnap._store.errors import ManifestMismatchError, StoreUnusableError
from provsnap._store.files import CHUNK_SIZE, Destination, StoreFiles
from provsnap._store.layout import (
    SNAPSHOT_LOCK_NAME,
    SNAPSHOTS,
    TemporaryKind,
    journal_path,
    manifest_path,
    manifest_run_id,
    snapshot_digest,
    snapshot_directory,
    snapshot_journal_path,
    snapshot_lock_path,
)

_LINEFEED = b"\n"


@dataclass(frozen=True, slots=True, kw_only=True)
class WrittenSnapshot:
    """What the snapshot writer did.

    Attributes:
        snapshot_id: The snapshot ID that the strict reader returned, which
            names the snapshot's directory.
        kept: Whether a `snapshot.lock` of that ID was there already, valid,
            and kept, so that nothing was written over it.
    """

    snapshot_id: str
    kept: bool


async def write_snapshot(
    files: StoreFiles,
    catalog: SnapshotCatalog,
    lock: bytes,
    *,
    manifest: bytes | None,
    run_id: str,
) -> WrittenSnapshot:
    """Write a snapshot's manifest and lock, link the run's journal, and add its rows.

    Call it once the run has succeeded, while the run holds the store; the
    run's journal may still be open.

    Args:
        files: The store's files, over its open root.
        catalog: The store's catalog, which takes the snapshot's rows.
        lock: The lock's bytes, as they are to be stored.
        manifest: The bytes of the retrieval manifest that the lock names, or
            `None` when it names none.
        run_id: The ID of the successful run, whose journal is linked.

    Returns:
        The snapshot's ID, and whether an existing `snapshot.lock` was kept.

    Raises:
        InternalError: If `lock` or `manifest` is not `bytes`, `run_id` is
            not a run ID, or the strict lock reader refuses the lock's bytes.
            It is raised too if the manifest that the lock names is not the
            run's own by its name, its bytes are more than `MAX_LOCK_SIZE`,
            or they are not the ones that the lock names. Nothing is written
            in `snapshots/` then. The reader's error is the cause.
        StoreUnusableError: If anything but a regular file has the
            manifest's or the lock's name, or anything but the journal has
            its link's name. It is raised too if the run's journal is
            missing, a directory on the way fails the store's checks, or no
            temporary name can be drawn.
        NoSpaceError: If the disk has no room for a file or the link.
        IoFailedError: If a system call fails otherwise.
        StoreLockedError: If the catalog stays busy past its bound.
    """
    if type(lock) is not bytes:
        raise misuse(lock, "a lock's bytes")
    if manifest is not None and type(manifest) is not bytes:
        raise misuse(manifest, "a manifest's bytes or None")
    # A malformed run ID is refused here, before any work.
    journal_path(run_id)
    written, row = await to_thread.run_sync(
        lambda: _write(files, lock, manifest, run_id)
    )
    await catalog.add_snapshot(row)
    return written


async def admit_snapshot(
    files: StoreFiles,
    catalog: SnapshotCatalog,
    lock: bytes,
    *,
    manifest: bytes | None,
    run_id: str,
) -> WrittenSnapshot:
    """Admit a verified snapshot lock and optional retrieval manifest from a bundle.

    Unlike `write_snapshot`, the retrieval manifest's filename may carry the
    original locking run's ID rather than the current sync run's `run_id`,
    while still verifying its name format, size bound, SHA-256, and row count
    against `lock.context.retrieval_manifest`.

    Args:
        files: The store's files, over its open root.
        catalog: The store's catalog, which takes the snapshot's rows.
        lock: The verified lock bytes from the bundle.
        manifest: The verified retrieval manifest bytes from the bundle, or
            `None` when the lock names none.
        run_id: The ID of the sync run, whose journal is linked.

    Returns:
        The snapshot's ID, and whether an existing valid `snapshot.lock` was
        kept.
    """
    if type(lock) is not bytes:
        raise misuse(lock, "a lock's bytes")
    if manifest is not None and type(manifest) is not bytes:
        raise misuse(manifest, "a manifest's bytes or None")
    journal_path(run_id)
    written, row = await to_thread.run_sync(
        lambda: _write(files, lock, manifest, run_id, require_same_run=False)
    )
    await catalog.add_snapshot(row)
    return written


def snapshot_row(lock: Lock) -> SnapshotRow:
    """Build the catalog's row of a snapshot from its lock.

    Args:
        lock: The lock, as the strict lock reader returned it.

    Returns:
        The snapshot ID, with the record-set digest of each record set,
        computed from its entry in `content` and the license root of its
        entry in `licensing`.

    Raises:
        InternalError: If `lock` is not a `Lock`.
    """
    if type(lock) is not Lock:
        raise misuse(lock, "a lock's model")
    entries = zip(lock.content.record_sets, lock.licensing.record_sets, strict=True)
    digests = frozenset(
        record_set_digest(
            entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
        )
        for entry, licensed in entries
    )
    return SnapshotRow(snapshot_id=lock.snapshot_id, record_sets=digests)


def manifest_rows(data: bytes) -> int:
    r"""Count the rows of a retrieval manifest, as a lock records them.

    Args:
        data: The manifest's bytes.

    Returns:
        Its count of lines: its linefeeds, and one more when its last line
        has none.

    Raises:
        InternalError: If `data` is not `bytes`.

    Examples:
        >>> manifest_rows(b"")
        0
        >>> manifest_rows(b'{"a":1}\n{"a":2}\n')
        2
        >>> manifest_rows(b'{"a":1}\n{"a":2}')
        2
    """
    if type(data) is not bytes:
        raise misuse(data, "a manifest's bytes")
    lines = data.count(_LINEFEED)
    if data and not data.endswith(_LINEFEED):
        lines += 1
    return lines


def manifest_agrees(data: bytes, named: RetrievalManifest) -> bool:
    """Say whether a manifest's bytes are the ones that a lock names.

    Args:
        data: The manifest's bytes.
        named: The lock's `context.retrieval_manifest`.

    Returns:
        Whether the bytes' SHA-256 and count of rows are the lock's.

    Raises:
        InternalError: If `data` is not `bytes`.
    """
    return manifest_rows(data) == named.rows and digest(data) == named.sha256


async def read_manifest(
    root: StoreRoot, snapshot_id: str, name: str, *, chunk_size: int = CHUNK_SIZE
) -> bytes | None:
    """Read a retrieval manifest's bytes from a snapshot's directory.

    Args:
        root: The store's open root.
        snapshot_id: The snapshot's ID, a digest string.
        name: The manifest's filename, as a lock names it.
        chunk_size: The most bytes that one read moves.

    Returns:
        The bytes, or `None` when the manifest or its directory is missing,
        or `name` is no manifest's.

    Raises:
        InternalError: If `snapshot_id` is not a digest string.
        ManifestMismatchError: If the manifest is larger than `MAX_LOCK_SIZE`
            bytes, which no manifest that provsnap writes is. Its size is
            taken with `fstat` before any byte is read, and it is read as
            one that disagrees with its lock.
        StoreUnusableError: If a directory on the way, or the manifest, is a
            link or of the wrong kind, or fails the store's checks.
        IoFailedError: If a call fails otherwise.
    """
    run_id = manifest_run_id(name)
    directory = snapshot_directory(snapshot_id)
    if run_id is None:
        return None
    path = manifest_path(snapshot_id, run_id)

    def read() -> bytes | None:
        with _opened(root, directory) as handle:
            if handle is None:
                return None
            try:
                return _bounded_manifest(root, handle, path, chunk_size)
            except _TooLargeError as error:
                msg = (
                    f"{describe(path)} is larger than the {MAX_LOCK_SIZE} bytes of"
                    " any retrieval manifest that provsnap writes, so it is not the"
                    " one that its lock names"
                )
                raise ManifestMismatchError(msg) from error

    return await to_thread.run_sync(read)


async def read_snapshot_lock(
    root: StoreRoot, snapshot_id: str, *, chunk_size: int = CHUNK_SIZE
) -> bytes | None:
    """Read a stored snapshot's `snapshot.lock` bytes bounded by `MAX_LOCK_SIZE`.

    Args:
        root: The store's open root.
        snapshot_id: The snapshot's ID, a digest string.
        chunk_size: The most bytes that one read moves.

    Returns:
        The lockfile bytes, or `None` when the snapshot directory or lock is absent.
    """
    directory = snapshot_directory(snapshot_id)
    path = snapshot_lock_path(snapshot_id)

    def read() -> bytes | None:
        with _opened(root, directory) as handle:
            if handle is None:
                return None
            return read_whole(
                root, handle, path, chunk_size=chunk_size, limit=MAX_LOCK_SIZE
            )

    return await to_thread.run_sync(read)


async def referenced_blobs(
    root: StoreRoot,
    *,
    digests: Callable[[bytes], Iterable[str]],
    chunk_size: int = CHUNK_SIZE,
) -> frozenset[str]:
    """Read the `raw_sha256` of each blob that a snapshot references.

    `gc` calls it once it holds the store lock exclusively, so that no run
    writes a snapshot between the read and the removals. Every retrieval
    manifest in every snapshot's directory is read, the ones that no lock
    names included, and an entry of `snapshots/` whose name is no
    snapshot's is passed over. A directory that holds manifests and no
    `snapshot.lock`, as a run killed between the two leaves, is read too.

    Args:
        root: The store's open root.
        digests: The manifest's parser, which takes a manifest's bytes and
            returns the `raw_sha256` of each of its rows, and raises an
            error of provsnap when it refuses them. It is called in a worker
            thread.
        chunk_size: The most bytes that one read moves.

    Returns:
        The digests, as the parser returned them.

    Raises:
        StoreUnusableError: If a directory or file under `snapshots/` is a
            link or of the wrong kind or fails the store's checks. So does a
            `snapshot.lock` that the strict lock reader refuses or that lies
            in another snapshot's directory, and a manifest that the parser
            refuses. So does a manifest that a lock names and that is
            missing or is not the one named, and a manifest larger than
            `MAX_LOCK_SIZE` bytes, which is refused unread. Nothing is then
            referenced, and `gc` removes nothing.
        IoFailedError: If a call fails otherwise.
    """
    snapshot_ids = await to_thread.run_sync(lambda: _snapshot_ids(root))
    referenced: set[str] = set()
    for snapshot_id in snapshot_ids:
        found = await to_thread.run_sync(
            partial(_snapshot_references, root, snapshot_id, digests, chunk_size)
        )
        referenced.update(found)
    return frozenset(referenced)


def read_whole(
    root: StoreRoot,
    parent: int,
    path: PurePosixPath,
    *,
    chunk_size: int = CHUNK_SIZE,
    limit: int | None = None,
) -> bytes | None:
    """Read a file of the store whole, through the seam, without following a link.

    It runs in a worker thread of anyio's, and polls for cancellation
    before each chunk.

    Args:
        root: The store's open root.
        parent: The descriptor of the file's directory.
        path: The file's path below the root.
        chunk_size: The most bytes that one read moves.
        limit: A bound on the file's length, or `None` for none. At most
            `limit + 1` bytes are then read, one past the bound, so that a
            caller tells a longer file by the length of what it gets: a lock
            read to one byte past the strict reader's cap is refused by it.

    Returns:
        The bytes, or `None` when the file is missing.

    Raises:
        StoreUnusableError: If it is a link or not a regular file.
        IoFailedError: If a call fails otherwise.
    """
    handle = root.open_file(parent, path)
    if handle is None:
        return None
    with _closing(root, handle, path):
        return _read_open(root, handle, path, chunk_size, limit)


def _read_open(
    root: StoreRoot,
    handle: int,
    path: PurePosixPath,
    chunk_size: int,
    limit: int | None,
) -> bytes:
    # The bytes of an open file, to one byte past `limit` when it is given.
    chunks: list[bytes] = []
    held = 0
    while limit is None or held <= limit:
        from_thread.check_cancelled()
        size = chunk_size if limit is None else min(chunk_size, limit + 1 - held)
        chunk = root.read(handle, path, size, held)
        if not chunk:
            break
        chunks.append(chunk)
        held += len(chunk)
    return b"".join(chunks)


class _TooLargeError(Exception):
    # A retrieval manifest larger than any that provsnap writes.
    pass


def _bounded_manifest(
    root: StoreRoot, parent: int, path: PurePosixPath, chunk_size: int
) -> bytes | None:
    # A manifest's bytes, or `None` when it is missing. Its size is taken
    # with `fstat` before any byte is read, and one over the bound raises
    # `_TooLargeError` unread; so does one that grew past it since.
    handle = root.open_file(parent, path)
    if handle is None:
        return None
    with _closing(root, handle, path):
        if root.status(handle, path).size > MAX_LOCK_SIZE:
            raise _TooLargeError
        data = _read_open(root, handle, path, chunk_size, MAX_LOCK_SIZE)
    if len(data) > MAX_LOCK_SIZE:
        raise _TooLargeError
    return data


def _write(
    files: StoreFiles,
    data: bytes,
    manifest: bytes | None,
    run_id: str,
    *,
    require_same_run: bool = True,
) -> tuple[WrittenSnapshot, SnapshotRow]:
    # Runs in a worker thread: the manifest, then the lock, then the link.
    new = _read_new(data)
    snapshot_id = new.snapshot_id
    target = _manifest_target(new, manifest, run_id, require_same_run=require_same_run)
    if target is not None and manifest is not None:
        with files.open_destination(target) as destination:
            _write_file(files, TemporaryKind.MANIFEST, manifest, destination)
    with files.open_destination(snapshot_lock_path(snapshot_id)) as destination:
        stored = None
        if destination.existing() is not None:
            stored = _stored_lock(files, destination, snapshot_id)
        if stored is not None:
            # A run killed after its rename may not have synced the name.
            destination.sync()
        else:
            _write_file(files, TemporaryKind.SNAPSHOT, data, destination)
    _link_journal(files, snapshot_id, run_id)
    written = WrittenSnapshot(snapshot_id=snapshot_id, kept=stored is not None)
    return written, snapshot_row(new if stored is None else stored)


def _read_new(data: bytes) -> Lock:
    # Only bytes that the strict reader accepts reach the disk (ADR 0082). The
    # message names the reader's code alone, since its own message may quote
    # the lock.
    try:
        return read_lock(data)
    except ProvsnapError as error:
        msg = (
            "the snapshot writer was handed a lock that the strict reader refuses"
            f" ({error.code}), which is a defect in provsnap"
        )
        raise InternalError(msg) from error


def _manifest_target(
    lock: Lock,
    manifest: bytes | None,
    run_id: str,
    *,
    require_same_run: bool = True,
) -> PurePosixPath | None:
    # Where the manifest goes, once its name is found to be valid and its
    # bytes the ones that the read-back lock names; `None` when the lock
    # names none.
    named = lock.context.retrieval_manifest
    if named is None:
        if manifest is not None:
            msg = (
                "the snapshot writer was handed a retrieval manifest that the lock"
                " does not name, which is a defect in provsnap"
            )
            raise InternalError(msg)
        return None
    if manifest is None:
        msg = (
            "the snapshot writer was not handed the retrieval manifest that the"
            " lock names, which is a defect in provsnap"
        )
        raise InternalError(msg)
    if len(manifest) > MAX_LOCK_SIZE:
        msg = (
            f"the snapshot writer was handed a retrieval manifest of {len(manifest)}"
            f" bytes, larger than the {MAX_LOCK_SIZE} of any that the store reads,"
            " which is a defect in provsnap"
        )
        raise InternalError(msg)
    named_run = manifest_run_id(named.name)
    if named_run is None:
        msg = (
            "the lock names a retrieval manifest whose name is not"
            " retrieval-<run ID>.jsonl, which is a defect in provsnap"
        )
        raise InternalError(msg)
    if require_same_run and named_run != run_id:
        msg = (
            "the lock names the retrieval manifest of another run than the one"
            " that writes the snapshot, which is a defect in provsnap"
        )
        raise InternalError(msg)
    if digest(manifest) != named.sha256:
        msg = (
            "the snapshot writer was handed a retrieval manifest whose SHA-256 is"
            " not the one that the lock names, which is a defect in provsnap"
        )
        raise InternalError(msg)
    rows = manifest_rows(manifest)
    if rows != named.rows:
        msg = (
            f"the snapshot writer was handed a retrieval manifest of {rows} rows,"
            f" while the lock names one of {named.rows}, which is a defect in"
            " provsnap"
        )
        raise InternalError(msg)
    return manifest_path(lock.snapshot_id, named_run)


def _stored_lock(
    files: StoreFiles, destination: Destination, snapshot_id: str
) -> Lock | None:
    # The lock under the destination's name, when the strict reader accepts
    # it with the same snapshot ID.
    data = read_whole(
        files.root,
        destination.handle,
        destination.target,
        chunk_size=files.chunk_size,
        limit=MAX_LOCK_SIZE,
    )
    if data is None:
        return None
    try:
        stored = read_lock(data)
    except ProvsnapError:
        return None
    return stored if stored.snapshot_id == snapshot_id else None


def _write_file(
    files: StoreFiles, kind: TemporaryKind, data: bytes, destination: Destination
) -> None:
    # The four steps (ADR 0037); a file that was not placed goes at once.
    with files.create_temporary(kind) as file:
        try:
            file.append(data)
            file.make_durable()
            file.place(destination)
        except BaseException:
            # A file that its rename placed is no longer in `tmp/`, and
            # `remove` refuses it as misuse; nothing is left to remove then.
            with suppress(StoreError, InternalError):
                file.remove()
            raise


def _link_journal(files: StoreFiles, snapshot_id: str, run_id: str) -> None:
    root = files.root
    source = journal_path(run_id)
    target = snapshot_journal_path(snapshot_id, run_id)
    missing = (
        f"{describe(source)} is missing, so the snapshot's directory cannot link it"
    )
    opened = root.directory(source.parent, create=False)
    if opened is None:
        raise StoreUnusableError(missing)
    with _closing(root, opened.handle, source.parent):
        journal = root.status_at(opened.handle, source)
        if journal is None:
            raise StoreUnusableError(missing)
        root.check_file(journal, source)
        with files.open_destination(target) as destination:
            if not root.link(opened.handle, source, destination.handle, target):
                # A name that exists must be this journal already, as when one
                # run's snapshot is written twice.
                found = root.status_at(destination.handle, target)
                if found is None or (found.device, found.inode) != (
                    journal.device,
                    journal.inode,
                ):
                    msg = f"{describe(target)} exists, and is not {describe(source)}"
                    raise StoreUnusableError(msg)
            destination.sync()


# The referenced set, each part run in a worker thread.


def _snapshot_ids(root: StoreRoot) -> list[str]:
    # The snapshot ID of each entry of `snapshots/` that has a snapshot's name.
    with _opened(root, SNAPSHOTS) as handle:
        if handle is None:
            return []
        found = (snapshot_digest(name) for name in root.entries(handle, SNAPSHOTS))
        return [snapshot_id for snapshot_id in found if snapshot_id is not None]


def _snapshot_references(
    root: StoreRoot,
    snapshot_id: str,
    digests: Callable[[bytes], Iterable[str]],
    chunk_size: int,
) -> set[str]:
    # The digests that one snapshot's manifests list, each manifest checked
    # against the lock when the lock names it.
    directory = snapshot_directory(snapshot_id)
    referenced: set[str] = set()
    with _opened(root, directory) as handle:
        if handle is None:
            return referenced
        named = _named_manifest(root, handle, snapshot_id, chunk_size)
        seen: set[str] = set()
        for entry in root.entries(handle, directory):
            from_thread.check_cancelled()
            if manifest_run_id(entry) is None:
                continue
            path = directory / entry
            try:
                data = _bounded_manifest(root, handle, path, chunk_size)
            except _TooLargeError as error:
                msg = (
                    f"{describe(path)} is larger than the {MAX_LOCK_SIZE} bytes of"
                    " any retrieval manifest that provsnap writes, so the blobs"
                    " that the snapshot references cannot be told"
                )
                raise StoreUnusableError(msg) from error
            if data is None:
                continue
            if named is not None and entry == named.name:
                if not manifest_agrees(data, named):
                    msg = (
                        f"{describe(path)} is not the retrieval manifest that"
                        f" {SNAPSHOT_LOCK_NAME} names, so the blobs that the"
                        " snapshot references cannot be told"
                    )
                    raise StoreUnusableError(msg)
                seen.add(entry)
            referenced.update(_parsed(path, data, digests))
        if named is not None and named.name not in seen:
            path = directory / named.name
            msg = (
                f"{describe(path)} is missing, while {SNAPSHOT_LOCK_NAME} names it,"
                " so the blobs that the snapshot references cannot be told"
            )
            raise StoreUnusableError(msg)
    return referenced


def _named_manifest(
    root: StoreRoot, handle: int, snapshot_id: str, chunk_size: int
) -> RetrievalManifest | None:
    # The manifest that the snapshot's lock names, or `None` when the lock
    # names none or is missing; a lock that cannot be read is refused.
    path = snapshot_lock_path(snapshot_id)
    data = read_whole(root, handle, path, chunk_size=chunk_size, limit=MAX_LOCK_SIZE)
    if data is None:
        return None
    try:
        lock = read_lock(data)
    except ProvsnapError as error:
        msg = (
            f"{describe(path)} cannot be read: the strict lock reader refuses it"
            f" ({error.code}), so the blobs that the snapshot references cannot"
            " be told"
        )
        raise StoreUnusableError(msg) from error
    if lock.snapshot_id != snapshot_id:
        msg = (
            f"{describe(path)} is the lock of another snapshot, so the blobs that"
            " the snapshot references cannot be told"
        )
        raise StoreUnusableError(msg)
    named = lock.context.retrieval_manifest
    if named is not None and manifest_run_id(named.name) is None:
        msg = (
            f"{describe(path)} names a retrieval manifest whose name is not"
            " retrieval-<run ID>.jsonl, so the blobs that the snapshot references"
            " cannot be told"
        )
        raise StoreUnusableError(msg)
    return named


def _parsed(
    path: PurePosixPath, data: bytes, digests: Callable[[bytes], Iterable[str]]
) -> set[str]:
    # The manifest's digests, as its parser reads them; a refusal names the
    # parser's code alone, since its message may quote the manifest.
    try:
        return set(digests(data))
    except (InternalError, StoreError):
        raise
    except ProvsnapError as error:
        msg = (
            f"{describe(path)} cannot be read: the manifest reader refuses it"
            f" ({error.code}), so the blobs that the snapshot references cannot"
            " be told"
        )
        raise StoreUnusableError(msg) from error


@contextmanager
def _opened(root: StoreRoot, path: PurePosixPath) -> Generator[int | None]:
    # A directory below the root, opened and checked one component at a time,
    # or `None` when it is missing; closed after the block.
    opened = root.directory(path, create=False)
    if opened is None:
        yield None
        return
    with _closing(root, opened.handle, path):
        yield opened.handle


@contextmanager
def _closing(root: StoreRoot, handle: int, path: PurePosixPath) -> Generator[None]:
    # Closes a descriptor after its block. After a failure, a failure to close
    # is passed over, so that the block's error goes on.
    try:
        yield
    except BaseException:
        with suppress(StoreError):
            root.close_handle(handle, path)
        raise
    root.close_handle(handle, path)

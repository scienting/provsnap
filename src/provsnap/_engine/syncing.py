# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `sync` run: staged verification and admission from a bundle, store, or upstream.

Implements ADR 0026, ADR 0038, and ADR 0098:

- Without `--from`, `sync_run` first verifies the local store through
  `verify_run`. If every item is present and valid, it succeeds with
  `source="store"`. If local bytes mismatch, `IntegrityError` (exit 4)
  propagates immediately. If items are absent (`VerifyAbsentError`) and the
  lock is a source lock (`content.sources` nonempty), `sync_run` rebuilds
  from upstream via the declared adapters and verifies every rebuilt record
  set and pinned artifact against the lock before admitting the snapshot
  (`source="upstream"`):
  - Any mismatch on an `exact`-tier record set raises `IntegrityError` (exit 4).
  - Any mismatch on `membership`, `dated`, or `forward` record sets raises
    `DriftDetectedError` (exit 5) without registering the snapshot.
  - Any upstream or network failure propagates as exit 6.
- With `--from BUNDLE`, `sync_run`:
  1. Validates the target lockfile and optional `expect_id` (`verify.unexpected_id`,
     exit 4) before opening the bundle or store.
  2. Opens `BUNDLE` through `O_NOFOLLOW` and checks that it is a regular file
     (`input.file_refused`, exit 2).
  3. Inspects the zip central directory before extracting any payload byte:
     rejects non-zip files, member counts above `max_members`, duplicate
     member names, any member outside `check_member_name`, directory entries,
     non-regular Unix modes (such as symlinks), and declared uncompressed
     sizes above `max_uncompressed_bytes` (`IntegrityError`, exit 4).
  4. Verifies bundled `snapshot.lock` and `bundle.json` against the target
     lock's `snapshot_id`, `licensing_id`, and record-set digests/roots.
  5. Opens the local store and stages Parquet payloads into `tmp/` via
     `StoreFiles.create_temporary` (`O_NOFOLLOW | O_EXCL`, mode `0o600`).
     It verifies every bundled blob's raw and content digests, recomputes
     every record set's data and license Merkle roots from its full index,
     and verifies every `complete` or `rows_only` table row by row through
     `ParquetTableStore` and `verify_partial_rows`.
  6. Admits verified blobs, complete tables, retrieval manifest, and snapshot
     lock to the store only after every check succeeds. Any mismatch raises
     `IntegrityError` (exit 4) and cleans up all staged files, leaving zero
     unverified files in the store.
  7. When any record set is partial or `by_reference`, raises
     `DriftDetectedError` (exit 5, carrying `.result` and reporting
     `"verified, partial: n of m rows"`) unless `allow_partial=True`, in
     which case verified blobs and complete tables are admitted and exit is 0.
"""

import errno
import os
import random
import stat
import sys
import zipfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, Literal, cast

from anyio import from_thread, to_thread

from provsnap._clock import SystemClock
from provsnap._core.adapters import ContentEncoding
from provsnap._core.artifacts import content_sha256
from provsnap._core.bundles import (
    MAX_BUNDLE_MEMBERS,
    MAX_BUNDLE_UNCOMPRESSED_BYTES,
    BundledRecordSet,
    BundleManifest,
    BundleMode,
    OmissionEntry,
    check_member_name,
    parse_bundle_manifest,
    parse_index_lines,
    verify_index_roots,
    verify_partial_rows,
)
from provsnap._core.canonical import DIGEST_PREFIX, JsonValue, digest
from provsnap._core.errors import (
    DataError,
    DriftDetectedError,
    InputFileRefusedError,
    IntegrityError,
    InternalError,
    InvalidGzipError,
    ProvsnapError,
    StoreError,
    UnexpectedSnapshotIdError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.lock import Lock
from provsnap._core.manifest import ManifestRow
from provsnap._core.manifest import read_manifest as parse_manifest
from provsnap._core.merkle import record_set_digest
from provsnap._core.model import freeze_object, thaw_object
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._core.recipe import Bounds, NormalizedRecipe, NormalizedSource
from provsnap._core.selection import (
    AnySource,
    ChemblSource,
    PubchemSource,
    RcsbSource,
)
from provsnap._engine.groups import one_error
from provsnap._engine.inputs import read_lock_file, user_input
from provsnap._engine.locking import (
    RebuiltSnapshot,
    RunParts,
    rebuild_from_sources,
    system_parts,
)
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._engine.verifying import verify_run
from provsnap._ports import TableRecord
from provsnap._store.disk import Access
from provsnap._store.files import CHUNK_SIZE, StoreFiles, TemporaryFile
from provsnap._store.layout import TemporaryKind
from provsnap._store.snapshots import admit_snapshot, manifest_agrees
from provsnap._store.store import RunOptions, open_run
from provsnap._store.tables import ParquetTableStore

__all__ = [
    "SYNC_RESULT_ATTRIBUTE",
    "SyncResult",
    "SyncedRecordSet",
    "sync_result_of",
    "sync_run",
]

SYNC_RESULT_ATTRIBUTE: Final = "result"
"""Attribute carrying the `SyncResult` on a partial-bundle `DriftDetectedError`."""

_OPEN_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_GZIP_MAGIC: Final = b"\x1f\x8b"

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SyncedRecordSet:
    """Outcome for one record set during `sync`.

    Attributes:
        name: The record set's full name.
        mode: `"complete"`, `"rows_only"`, or `"by_reference"`.
        complete: Whether all rows of the record set are present and verified.
        total_rows: Total rows pinned by the lock.
        synced_rows: Rows verified (and admitted if complete).
        omissions: Declared omissions by license and reason.
    """

    name: str
    mode: BundleMode
    complete: bool
    total_rows: int
    synced_rows: int
    omissions: tuple[OmissionEntry, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SyncResult:
    """What `sync` verified and admitted.

    Attributes:
        snapshot_id: The lock's `snapshot_id`.
        licensing_id: The lock's `licensing_id`.
        store: The store's root path.
        source: `"bundle"` when synced from a bundle, `"store"` when already
            verified locally, or `"upstream"` when rebuilt from upstream.
        partial: Whether any record set arrived in part.
        record_sets: Per-record-set sync summaries, in lock order.
        admitted_blobs: Number of verified blobs admitted to the store.
        admitted_tables: Number of verified complete tables admitted to the store.
        notices: Each notice handed on during the run.
    """

    snapshot_id: str
    licensing_id: str
    store: Path
    source: Literal["bundle", "store", "upstream"]
    partial: bool
    record_sets: tuple[SyncedRecordSet, ...]
    admitted_blobs: int = 0
    admitted_tables: int = 0
    notices: tuple[str, ...] = ()


def sync_result_of(error: BaseException) -> SyncResult | None:
    """Return the `SyncResult` carried by a `sync` error, if any.

    Args:
        error: An exception raised by `sync`.

    Returns:
        Its `SyncResult`, or `None` when none is attached.
    """
    value = getattr(error, SYNC_RESULT_ATTRIBUTE, None)
    return value if isinstance(value, SyncResult) else None


@dataclass(slots=True)
class _ByteBudget:
    """Running cap on total decompressed bytes read from a bundle archive."""

    limit: int
    used: int = 0

    def take(self, count: int) -> None:
        self.used += count
        if self.used > self.limit:
            msg = f"bundle uncompressed payload exceeds the cap of {self.limit} bytes"
            raise IntegrityError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class _InspectedArchive:
    """Pre-extraction validation results of a bundle `.zip` archive."""

    infos: dict[str, zipfile.ZipInfo]
    bundled_lock_bytes: bytes
    bundled_lock: Lock
    manifest: BundleManifest
    manifest_member: str | None


async def sync_run(  # noqa: PLR0913 - sync options are explicit keywords
    lock: Path,
    *,
    from_bundle: Path | None = None,
    expect_id: str | None = None,
    allow_partial: bool = False,
    environ: Mapping[str, str],
    max_members: int = MAX_BUNDLE_MEMBERS,
    max_uncompressed_bytes: int = MAX_BUNDLE_UNCOMPRESSED_BYTES,
    parts: RunParts | None = None,
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> SyncResult:
    """Verify and admit a snapshot from a bundle, local store, or upstream.

    Args:
        lock: Path to the target snapshot lockfile.
        from_bundle: Path to a `.zip` bundle archive, or `None` to verify the
            local store and rebuild missing source record sets from upstream.
        expect_id: Expected `snapshot_id`, or `None`.
        allow_partial: Whether to accept a verified partial bundle (exit 0)
            rather than raising `DriftDetectedError` (exit 5).
        environ: Process environment supplying settings and store location.
        max_members: Maximum archive member count allowed in a bundle.
        max_uncompressed_bytes: Maximum total uncompressed bytes allowed.
        parts: Optional process-level parts for upstream rebuilds in tests.
        run_options: Optional store open overrides for tests.
        notice: Optional callback receiving runtime notices.

    Returns:
        The `SyncResult` summarizing verified and admitted data.

    Raises:
        UsageError: If an option has the wrong type.
        InputFileRefusedError: If `lock` or `from_bundle` cannot be safely
            opened as a regular file.
        UnexpectedSnapshotIdError: If `expect_id` disagrees with the lock.
        IntegrityError: If local/bundled bytes or an `exact`-tier upstream
            rebuild fail cryptographic checks (zero unverified files admitted).
        DriftDetectedError: If the bundle is verified but partial and
            `allow_partial` is `False`, or if an upstream rebuild drifts on a
            `membership`, `dated`, or `forward` record set.
        UpstreamError: If upstream is unreachable or returns an error.
        StoreError: If the store cannot be opened or written.
    """
    if type(allow_partial) is not bool:
        msg = "allow_partial must be a bool"
        raise UsageError(msg)
    if from_bundle is None:
        return await _sync_local_or_upstream(
            lock,
            expect_id=expect_id,
            environ=environ,
            parts=parts,
            run_options=run_options,
            notice=notice,
        )

    with user_input():
        lock_bytes = await read_lock_file(lock)
        target_lock = await to_thread.run_sync(lambda: read_lock(lock_bytes))

    if expect_id is not None and target_lock.snapshot_id != expect_id:
        msg = (
            f"the lock's snapshot ID is {target_lock.snapshot_id}, not the one expected"
        )
        raise UnexpectedSnapshotIdError(msg)

    settings = read_settings(environ)
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    fd = await to_thread.run_sync(lambda: _open_bundle_fd(from_bundle))
    try:
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            budget = _ByteBudget(limit=max_uncompressed_bytes)
            zf, inspected = await to_thread.run_sync(
                lambda: _open_and_inspect_zip(
                    stream,
                    target_lock,
                    max_members=max_members,
                    max_uncompressed_bytes=max_uncompressed_bytes,
                    budget=budget,
                )
            )
            try:
                return await _stage_verify_and_admit(
                    zf,
                    inspected,
                    target_lock,
                    budget=budget,
                    allow_partial=allow_partial,
                    environ=environ,
                    shared=settings.store_shared,
                    run_options=run_options,
                    notices=notices,
                    hand_on=hand_on,
                )
            finally:
                zf.close()
    finally:
        if fd >= 0:
            os.close(fd)


async def _sync_local_or_upstream(  # noqa: PLR0913 - explicit sync inputs
    lock: Path,
    *,
    expect_id: str | None,
    environ: Mapping[str, str],
    parts: RunParts | None,
    run_options: RunOptions | None,
    notice: Notice | None,
) -> SyncResult:
    try:
        report = await verify_run(
            lock,
            environ=environ,
            expect_id=expect_id,
            run_options=run_options,
            notice=notice,
        )
    except VerifyAbsentError:
        return await _sync_from_upstream(
            lock,
            environ=environ,
            parts=parts,
            run_options=run_options,
            notice=notice,
        )
    with user_input():
        lock_bytes = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(lock_bytes))
    record_sets = tuple(
        SyncedRecordSet(
            name=entry.name,
            mode="complete",
            complete=True,
            total_rows=entry.records,
            synced_rows=entry.records,
        )
        for entry in parsed.content.record_sets
    )
    return SyncResult(
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        store=report.store,
        source="store",
        partial=False,
        record_sets=record_sets,
        notices=report.notices,
    )


async def _sync_from_upstream(
    lock: Path,
    *,
    environ: Mapping[str, str],
    parts: RunParts | None,
    run_options: RunOptions | None,
    notice: Notice | None,
) -> SyncResult:
    with user_input():
        lock_bytes = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(lock_bytes))
    if not parsed.content.sources:
        msg = (
            f"snapshot {parsed.snapshot_id} is a derived lock with no upstream"
            " sources to rebuild; provide a bundle with --from or populate the"
            " local store first"
        )
        raise VerifyAbsentError(msg)

    normalized = normalized_recipe_from_lock(parsed)
    settings = read_settings(environ)
    run_parts = system_parts(environ, settings) if parts is None else parts
    rebuilt: RebuiltSnapshot | None = None
    caught: BaseExceptionGroup | None = None
    try:
        rebuilt = await rebuild_from_sources(
            normalized,
            environ=environ,
            settings=settings,
            parts=run_parts,
            before_admit=lambda assembled: _verify_rebuilt_lock(parsed, assembled.lock),
            run_options=run_options,
            notice=notice,
        )
    except BaseExceptionGroup as group:
        caught = group
    if caught is not None:
        raise one_error(caught)
    if rebuilt is None:  # pragma: no cover - unreachable
        msg = "upstream rebuild produced no snapshot"
        raise InternalError(msg)
    record_sets = tuple(
        SyncedRecordSet(
            name=entry.name,
            mode="complete",
            complete=True,
            total_rows=entry.records,
            synced_rows=entry.records,
        )
        for entry in parsed.content.record_sets
    )
    return SyncResult(
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        store=rebuilt.store,
        source="upstream",
        partial=False,
        record_sets=record_sets,
        admitted_blobs=rebuilt.admitted_blobs,
        admitted_tables=rebuilt.admitted_tables,
        notices=rebuilt.notices,
    )


def normalized_recipe_from_lock(lock: Lock) -> NormalizedRecipe:
    """Reconstruct a `NormalizedRecipe` from a source lock's `content.sources`.

    Args:
        lock: A validated source lock (`content.sources` nonempty).

    Returns:
        The `NormalizedRecipe` ready to pass to source adapters for rebuilding.
    """
    sources = tuple(_normalized_source_from_lock(src) for src in lock.content.sources)
    return NormalizedRecipe(
        name=lock.content.name,
        version=lock.content.version,
        sources=sources,
    )


def _normalized_source_from_lock(src: AnySource) -> NormalizedSource:
    pin = src.pin
    as_of = pin.as_of if pin.kind == "as_of" else None
    release = pin.release if pin.kind == "release" else None
    win = src.select.window
    window = None if win is None else Bounds(since=win.since, before=win.before)
    options = _normalized_options_from_lock(src)
    return NormalizedSource(
        id=src.id,
        as_of=as_of,
        release=release,
        ids=src.select.ids,
        record_sets=src.select.record_sets,
        window=window,
        options=freeze_object(options),
    )


def _normalized_options_from_lock(src: AnySource) -> dict[str, JsonValue]:
    if isinstance(src, RcsbSource):
        return {"files": list(src.select.options.files)}
    if isinstance(src, ChemblSource):
        return {
            "queries": [
                query.model_dump(mode="json") for query in src.select.options.queries
            ]
        }
    if isinstance(src, PubchemSource):
        opt = src.select.options
        headings: JsonValue = None
        if opt.headings is not None:
            headings = {
                "entries": [
                    entry.model_dump(mode="json") for entry in opt.headings.entries
                ],
                "linked_compounds": opt.headings.linked_compounds,
            }
        compounds: JsonValue = (
            None
            if opt.compounds is None
            else cast("JsonValue", opt.compounds.model_dump(mode="json"))
        )
        assays: JsonValue = None
        if opt.assays is not None:
            requested: list[JsonValue] = list[JsonValue](
                sorted(
                    [entry.aid for entry in opt.assays.entries]
                    + [entry.id for entry in opt.assays.missing]
                )
            )
            assays = {
                "requested": requested,
                "sources": cast(
                    "JsonValue", opt.assays.sources.model_dump(mode="json")
                ),
            }
        registry: JsonValue = (
            None
            if opt.registry is None
            else cast("JsonValue", opt.registry.model_dump(mode="json"))
        )
        return {
            "assays": assays,
            "compounds": compounds,
            "headings": headings,
            "registry": registry,
        }
    return thaw_object(src.select.options)


def _diff_rebuilt_record_sets(
    expected: Lock, rebuilt: Lock
) -> tuple[list[str], list[str]]:
    rebuilt_rs = {rs.name: rs for rs in rebuilt.content.record_sets}
    rebuilt_lic = {rs.name: rs for rs in rebuilt.licensing.record_sets}
    exact_diffs: list[str] = []
    drift_diffs: list[str] = []
    for exp_rs, exp_lic in zip(
        expected.content.record_sets, expected.licensing.record_sets, strict=True
    ):
        got_rs = rebuilt_rs.get(exp_rs.name)
        got_lic = rebuilt_lic.get(exp_rs.name)
        reason: str | None = None
        if got_rs is None or got_lic is None:
            reason = f"{exp_rs.name} (missing from rebuild)"
        elif (
            got_rs.root_sha256 != exp_rs.root_sha256
            or got_rs.schema_sha256 != exp_rs.schema_sha256
            or got_rs.records != exp_rs.records
            or got_lic.license_root_sha256 != exp_lic.license_root_sha256
        ):
            reason = f"{exp_rs.name} ({exp_rs.records}->{got_rs.records} rows)"
        if reason is not None:
            (exact_diffs if exp_rs.tier == "exact" else drift_diffs).append(reason)
    return exact_diffs, drift_diffs


def _diff_rebuilt_artifacts(
    expected: Lock, rebuilt: Lock
) -> tuple[list[str], list[str]]:
    rebuilt_art = {
        (art.source, art.name): art.content_sha256 for art in rebuilt.content.artifacts
    }
    exact_diffs: list[str] = []
    drift_diffs: list[str] = []
    for art in expected.content.artifacts:
        if rebuilt_art.get((art.source, art.name)) == art.content_sha256:
            continue
        exact_art = any(
            rs.tier == "exact"
            and rs.name.startswith(f"{art.source}.")
            and any(
                ref.kind == "artifact" and ref.digest == art.content_sha256
                for ref in rs.derived_from
            )
            for rs in expected.content.record_sets
        )
        detail = f"artifact {art.source}/{art.name}"
        (exact_diffs if exact_art else drift_diffs).append(detail)
    return exact_diffs, drift_diffs


def _verify_rebuilt_lock(expected: Lock, rebuilt: Lock) -> None:
    """Compare an upstream rebuild against the target lock per ADR 0026.

    Raises `IntegrityError` (exit 4) if any `exact`-tier record set (or pinned
    artifact feeding one) mismatches, or `DriftDetectedError` (exit 5) if only
    `membership`, `dated`, or `forward` record sets differ.
    """
    exact_rs, drift_rs = _diff_rebuilt_record_sets(expected, rebuilt)
    exact_art, drift_art = _diff_rebuilt_artifacts(expected, rebuilt)
    exact_diffs = [*exact_rs, *exact_art]
    drift_diffs = [*drift_rs, *drift_art]

    if exact_diffs:
        msg = (
            "upstream rebuild failed integrity check for exact record set(s): "
            + ", ".join(exact_diffs)
        )
        raise IntegrityError(msg)

    if drift_diffs:
        msg = "upstream data drifted from lock for record set(s): " + ", ".join(
            drift_diffs
        )
        raise DriftDetectedError(msg)

    if rebuilt.snapshot_id != expected.snapshot_id:
        any_exact = any(rs.tier == "exact" for rs in expected.content.record_sets)
        msg = (
            f"upstream rebuild produced snapshot_id {rebuilt.snapshot_id}, not"
            f" {expected.snapshot_id}"
        )
        if any_exact:
            raise IntegrityError(msg)
        raise DriftDetectedError(msg)


def _open_bundle_fd(path: Path) -> int:
    shown = f"the bundle {str(path)!r}"
    if "\x00" in str(path):
        msg = f"{shown} is refused: it holds a null character"
        raise InputFileRefusedError(msg)
    if path.name in {"", ".", ".."}:
        msg = f"{shown} is refused: it is a directory"
        raise InputFileRefusedError(msg)
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        msg = f"{shown} is refused: it does not exist"
        raise InputFileRefusedError(msg) from None
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"{shown} is refused: its directory cannot be opened ({code})"
        raise InputFileRefusedError(msg) from None
    try:
        fd = os.open(path.name, _OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        msg = f"{shown} is refused: it does not exist"
        raise InputFileRefusedError(msg) from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            msg = f"{shown} is refused: it is a link"
            raise InputFileRefusedError(msg) from None
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"{shown} is refused: it cannot be opened ({code})"
        raise InputFileRefusedError(msg) from None
    finally:
        os.close(dir_fd)
    status = os.fstat(fd)
    if not stat.S_ISREG(status.st_mode):
        os.close(fd)
        msg = f"{shown} is refused: it is not a regular file"
        raise InputFileRefusedError(msg)
    return fd


def _open_and_inspect_zip(
    stream: BinaryIO,
    target_lock: Lock,
    *,
    max_members: int,
    max_uncompressed_bytes: int,
    budget: _ByteBudget,
) -> tuple[zipfile.ZipFile, _InspectedArchive]:
    try:
        zf = zipfile.ZipFile(stream, mode="r")
    except (zipfile.BadZipFile, OSError):
        msg = "the bundle is not a valid zip archive"
        raise IntegrityError(msg) from None
    try:
        inspected = _inspect_archive(
            zf,
            target_lock,
            max_members=max_members,
            max_uncompressed_bytes=max_uncompressed_bytes,
            budget=budget,
        )
    except BaseException:
        zf.close()
        raise
    return zf, inspected


def _validate_zip_infolist(
    zf: zipfile.ZipFile, *, max_members: int, max_uncompressed_bytes: int
) -> dict[str, zipfile.ZipInfo]:
    infolist = zf.infolist()
    if len(infolist) > max_members:
        msg = (
            f"bundle contains {len(infolist)} members, exceeding the cap of"
            f" {max_members}"
        )
        raise IntegrityError(msg)

    infos: dict[str, zipfile.ZipInfo] = {}
    declared_total = 0
    for info in infolist:
        name = check_member_name(info.filename)
        if name in infos:
            msg = f"bundle contains duplicate member {name!r}"
            raise IntegrityError(msg)
        if info.is_dir():
            msg = f"bundle member {name!r} is a directory"
            raise IntegrityError(msg)
        unix_mode = info.external_attr >> 16
        if unix_mode != 0 and stat.S_IFMT(unix_mode) not in {0, stat.S_IFREG}:
            msg = f"bundle member {name!r} has non-regular file mode {oct(unix_mode)}"
            raise IntegrityError(msg)
        declared_total += info.file_size
        if declared_total > max_uncompressed_bytes:
            msg = (
                f"bundle declared uncompressed size {declared_total} exceeds"
                f" the cap of {max_uncompressed_bytes} bytes"
            )
            raise IntegrityError(msg)
        infos[name] = info
    return infos


def _inspect_archive(
    zf: zipfile.ZipFile,
    target_lock: Lock,
    *,
    max_members: int,
    max_uncompressed_bytes: int,
    budget: _ByteBudget,
) -> _InspectedArchive:
    infos = _validate_zip_infolist(
        zf, max_members=max_members, max_uncompressed_bytes=max_uncompressed_bytes
    )
    for required in ("snapshot.lock", "bundle.json"):
        if required not in infos:
            msg = f"bundle is missing required member {required!r}"
            raise IntegrityError(msg)

    bundled_lock_bytes = _read_member_bytes(
        zf, infos["snapshot.lock"], budget, cap=MAX_LOCK_SIZE
    )
    try:
        bundled_lock = read_lock(bundled_lock_bytes)
    except ProvsnapError as error:
        msg = f"bundled snapshot.lock is invalid: {error.code}"
        raise IntegrityError(msg) from None

    if bundled_lock.snapshot_id != target_lock.snapshot_id:
        msg = (
            f"bundled snapshot.lock has snapshot_id {bundled_lock.snapshot_id},"
            f" not {target_lock.snapshot_id}"
        )
        raise IntegrityError(msg)
    if bundled_lock.licensing_id != target_lock.licensing_id:
        msg = (
            f"bundled snapshot.lock has licensing_id {bundled_lock.licensing_id},"
            f" not {target_lock.licensing_id}"
        )
        raise IntegrityError(msg)

    manifest_bytes = _read_member_bytes(
        zf, infos["bundle.json"], budget, cap=MAX_LOCK_SIZE
    )
    manifest = parse_bundle_manifest(manifest_bytes)
    _check_manifest_against_lock(manifest, target_lock)
    manifest_member = _check_archive_membership(infos, manifest, target_lock)
    return _InspectedArchive(
        infos=infos,
        bundled_lock_bytes=bundled_lock_bytes,
        bundled_lock=bundled_lock,
        manifest=manifest,
        manifest_member=manifest_member,
    )


def _check_manifest_against_lock(manifest: BundleManifest, lock: Lock) -> None:
    if manifest.snapshot_id != lock.snapshot_id:
        msg = (
            f"bundle.json snapshot_id {manifest.snapshot_id} does not match"
            f" lock {lock.snapshot_id}"
        )
        raise IntegrityError(msg)
    if manifest.licensing_id != lock.licensing_id:
        msg = (
            f"bundle.json licensing_id {manifest.licensing_id} does not match"
            f" lock {lock.licensing_id}"
        )
        raise IntegrityError(msg)

    lock_entries = list(
        zip(lock.content.record_sets, lock.licensing.record_sets, strict=True)
    )
    if len(manifest.record_sets) != len(lock_entries):
        msg = "bundle.json record_sets do not match the lock's record_sets"
        raise IntegrityError(msg)

    for rs_manifest, (entry, licensed) in zip(
        manifest.record_sets, lock_entries, strict=True
    ):
        expected_digest = record_set_digest(
            entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
        )
        if (
            rs_manifest.name != entry.name
            or rs_manifest.record_set_digest != expected_digest
            or rs_manifest.root_sha256 != entry.root_sha256
            or rs_manifest.license_root_sha256 != licensed.license_root_sha256
            or rs_manifest.total_rows != entry.records
        ):
            msg = f"bundle.json entry for {rs_manifest.name} disagrees with the lock"
            raise IntegrityError(msg)


def _check_manifest_member(
    infos: Mapping[str, zipfile.ZipInfo], lock: Lock
) -> str | None:
    manifest_members = [name for name in infos if name.startswith("manifests/")]
    if len(manifest_members) > 1:
        msg = "bundle contains more than one retrieval manifest"
        raise IntegrityError(msg)
    if not manifest_members:
        return None
    manifest_member = manifest_members[0]
    named = lock.context.retrieval_manifest
    if named is None:
        msg = "bundle contains a retrieval manifest that the lock does not name"
        raise IntegrityError(msg)
    expected_name = f"manifests/{named.sha256.removeprefix(DIGEST_PREFIX)}.jsonl"
    if manifest_member != expected_name:
        msg = (
            f"bundle retrieval manifest {manifest_member!r} does not match"
            f" lock {expected_name!r}"
        )
        raise IntegrityError(msg)
    return manifest_member


def _expected_table_members(
    infos: Mapping[str, zipfile.ZipInfo], manifest: BundleManifest
) -> set[str]:
    expected_tables: set[str] = set()
    for rs in manifest.record_sets:
        hex_digest = rs.record_set_digest.removeprefix(DIGEST_PREFIX)
        index_name = f"tables/{hex_digest}.index.jsonl"
        parquet_name = f"tables/{hex_digest}.parquet"
        expected_tables.add(index_name)
        if index_name not in infos:
            msg = f"bundle is missing index {index_name!r} for {rs.name}"
            raise IntegrityError(msg)
        if rs.mode == "by_reference":
            if parquet_name in infos:
                msg = (
                    f"by_reference record set {rs.name} must not include"
                    f" {parquet_name!r}"
                )
                raise IntegrityError(msg)
        else:
            expected_tables.add(parquet_name)
            if parquet_name not in infos:
                msg = f"bundle is missing table {parquet_name!r} for {rs.name}"
                raise IntegrityError(msg)
    return expected_tables


def _check_archive_membership(
    infos: Mapping[str, zipfile.ZipInfo],
    manifest: BundleManifest,
    lock: Lock,
) -> str | None:
    expected_tables = _expected_table_members(infos, manifest)
    expected_blobs = {
        f"blobs/sha256/{raw.removeprefix(DIGEST_PREFIX)}" for raw in manifest.blobs
    }
    for blob_member in expected_blobs:
        if blob_member not in infos:
            msg = f"bundle is missing declared blob {blob_member!r}"
            raise IntegrityError(msg)

    for name in infos:
        if name.startswith("tables/") and name not in expected_tables:
            msg = f"bundle contains unexpected table member {name!r}"
            raise IntegrityError(msg)
        if name.startswith("blobs/") and name not in expected_blobs:
            msg = f"bundle contains undeclared blob member {name!r}"
            raise IntegrityError(msg)

    return _check_manifest_member(infos, lock)


def _read_member_bytes(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    budget: _ByteBudget,
    *,
    cap: int | None = None,
) -> bytes:
    chunks: list[bytes] = []
    member_read = 0
    try:
        with zf.open(info, mode="r") as member:
            while True:
                chunk = member.read(CHUNK_SIZE)
                if not chunk:
                    break
                member_read += len(chunk)
                if member_read > info.file_size:
                    msg = (
                        f"bundle member {info.filename!r} decompressed past its"
                        " declared size"
                    )
                    raise IntegrityError(msg)
                if cap is not None and member_read > cap:
                    msg = (
                        f"bundle member {info.filename!r} exceeds the cap of"
                        f" {cap} bytes"
                    )
                    raise IntegrityError(msg)
                budget.take(len(chunk))
                chunks.append(chunk)
    except (zipfile.BadZipFile, OSError, EOFError):
        msg = f"bundle member {info.filename!r} could not be decompressed"
        raise IntegrityError(msg) from None
    return b"".join(chunks)


def _copy_member_to_staged(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    staged: TemporaryFile,
    budget: _ByteBudget,
) -> None:
    member_read = 0
    with zf.open(info, mode="r") as member:
        while True:
            from_thread.check_cancelled()
            chunk = member.read(CHUNK_SIZE)
            if not chunk:
                break
            member_read += len(chunk)
            if member_read > info.file_size:
                msg = (
                    f"bundle member {info.filename!r} decompressed past its"
                    " declared size"
                )
                raise IntegrityError(msg)
            budget.take(len(chunk))
            staged.append(chunk)


def _stage_member_to_temporary(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    files: StoreFiles,
    budget: _ByteBudget,
) -> TemporaryFile:
    staged = files.create_temporary(TemporaryKind.TABLE)
    try:
        _copy_member_to_staged(zf, info, staged, budget)
    except (zipfile.BadZipFile, OSError, EOFError):
        with suppress(StoreError):
            staged.remove()
        with suppress(StoreError):
            staged.close()
        msg = f"bundle member {info.filename!r} could not be decompressed"
        raise IntegrityError(msg) from None
    except BaseException:
        with suppress(StoreError):
            staged.remove()
        with suppress(StoreError):
            staged.close()
        raise
    return staged


async def _stage_verify_and_admit(  # noqa: PLR0913 - staged sync context
    zf: zipfile.ZipFile,
    inspected: _InspectedArchive,
    target_lock: Lock,
    *,
    budget: _ByteBudget,
    allow_partial: bool,
    environ: Mapping[str, str],
    shared: bool,
    run_options: RunOptions | None,
    notices: list[str],
    hand_on: Callable[[str], None],
) -> SyncResult:
    caught: BaseExceptionGroup | None = None
    try:
        async with open_run(
            environ,
            platform=sys.platform,
            home=resolve_home_if_needed(environ, platform=sys.platform),
            access=Access(user=os.geteuid(), shared=shared),
            clock=SystemClock(),
            source=random.SystemRandom(),
            notice=hand_on,
            options=run_options,
        ) as store:
            verified_manifest, manifest_rows = await _verify_retrieval_manifest(
                zf, inspected, target_lock, budget
            )
            verified_blobs = await to_thread.run_sync(
                lambda: _verify_blobs(zf, inspected, manifest_rows, budget)
            )
            staged_files: list[TemporaryFile] = []
            try:
                tables = ParquetTableStore(store.files)
                verified_tables, synced_sets = await _verify_record_sets(
                    zf,
                    inspected,
                    target_lock=target_lock,
                    files=store.files,
                    tables=tables,
                    budget=budget,
                    staged_files=staged_files,
                )
                is_partial = any(not rs.complete for rs in synced_sets)
                if is_partial and not allow_partial:
                    bundled_total = sum(rs.synced_rows for rs in synced_sets)
                    expected_total = sum(rs.total_rows for rs in synced_sets)
                    partial_result = SyncResult(
                        snapshot_id=target_lock.snapshot_id,
                        licensing_id=target_lock.licensing_id,
                        store=store.location,
                        source="bundle",
                        partial=True,
                        record_sets=tuple(synced_sets),
                        admitted_blobs=0,
                        admitted_tables=0,
                        notices=tuple(notices),
                    )
                    msg = (
                        f"verified, partial: {bundled_total} of {expected_total}"
                        " rows; pass --allow-partial to accept partial data"
                    )
                    error = DriftDetectedError(msg)
                    vars(error)[SYNC_RESULT_ATTRIBUTE] = partial_result
                    raise error

                for blob_bytes, encoding in verified_blobs:
                    await store.blobs.put_body(blob_bytes, encoding)

                for staged, record in verified_tables:
                    await tables.promote_staged_table(staged, record)
                    staged_files.remove(staged)
                    await store.catalog.add_record_set(record)

                if (
                    inspected.bundled_lock.context.retrieval_manifest is None
                    or verified_manifest is not None
                ):
                    await admit_snapshot(
                        store.files,
                        store.catalog,
                        inspected.bundled_lock_bytes,
                        manifest=verified_manifest,
                        run_id=store.run_id,
                    )

                return SyncResult(
                    snapshot_id=target_lock.snapshot_id,
                    licensing_id=target_lock.licensing_id,
                    store=store.location,
                    source="bundle",
                    partial=is_partial,
                    record_sets=tuple(synced_sets),
                    admitted_blobs=len(verified_blobs),
                    admitted_tables=len(verified_tables),
                    notices=tuple(notices),
                )
            finally:
                await to_thread.run_sync(lambda: _cleanup_staged(staged_files))
    except BaseExceptionGroup as group:
        caught = group
    raise one_error(caught)


async def _verify_retrieval_manifest(
    zf: zipfile.ZipFile,
    inspected: _InspectedArchive,
    target_lock: Lock,
    budget: _ByteBudget,
) -> tuple[bytes | None, tuple[ManifestRow, ...]]:
    if inspected.manifest_member is None:
        return None, ()
    named = target_lock.context.retrieval_manifest
    if named is None:  # pragma: no cover - guarded by _check_archive_membership
        return None, ()
    info = inspected.infos[inspected.manifest_member]
    data = await to_thread.run_sync(
        lambda: _read_member_bytes(zf, info, budget, cap=MAX_LOCK_SIZE)
    )
    if not manifest_agrees(data, named):
        msg = "bundled retrieval manifest does not match the lock"
        raise IntegrityError(msg)
    rows = await to_thread.run_sync(lambda: parse_manifest(data, named))
    return data, rows


def _verify_blobs(
    zf: zipfile.ZipFile,
    inspected: _InspectedArchive,
    manifest_rows: tuple[ManifestRow, ...],
    budget: _ByteBudget,
) -> list[tuple[bytes, ContentEncoding]]:
    by_raw: dict[str, ManifestRow] = {row.raw_sha256: row for row in manifest_rows}
    verified: list[tuple[bytes, ContentEncoding]] = []
    for raw_sha256 in inspected.manifest.blobs:
        hex_digest = raw_sha256.removeprefix(DIGEST_PREFIX)
        info = inspected.infos[f"blobs/sha256/{hex_digest}"]
        blob_bytes = _read_member_bytes(zf, info, budget)
        actual_raw = digest(blob_bytes)
        if actual_raw != raw_sha256:
            msg = (
                f"bundled blob {raw_sha256} hashes to {actual_raw}, not its"
                " declared digest"
            )
            raise IntegrityError(msg)
        try:
            actual_content = content_sha256([blob_bytes])
        except InvalidGzipError:
            msg = f"bundled blob {raw_sha256} is corrupt gzip data"
            raise IntegrityError(msg) from None
        row = by_raw.get(raw_sha256)
        if row is not None:
            if actual_content != row.content_sha256 or len(blob_bytes) != row.size:
                msg = f"bundled blob {raw_sha256} disagrees with the retrieval manifest"
                raise IntegrityError(msg)
            encoding = row.content_encoding
        else:
            encoding = (
                ContentEncoding.GZIP
                if blob_bytes.startswith(_GZIP_MAGIC)
                else ContentEncoding.IDENTITY
            )
        verified.append((blob_bytes, encoding))
    return verified


async def _verify_record_sets(  # noqa: PLR0913 - staged verification inputs
    zf: zipfile.ZipFile,
    inspected: _InspectedArchive,
    *,
    target_lock: Lock,
    files: StoreFiles,
    tables: ParquetTableStore,
    budget: _ByteBudget,
    staged_files: list[TemporaryFile],
) -> tuple[list[tuple[TemporaryFile, TableRecord]], list[SyncedRecordSet]]:
    verified_tables: list[tuple[TemporaryFile, TableRecord]] = []
    synced_sets: list[SyncedRecordSet] = []
    lock_entries = zip(
        target_lock.content.record_sets,
        target_lock.licensing.record_sets,
        strict=True,
    )
    for rs_manifest, (entry, licensed) in zip(
        inspected.manifest.record_sets, lock_entries, strict=True
    ):
        hex_digest = rs_manifest.record_set_digest.removeprefix(DIGEST_PREFIX)
        index_info = inspected.infos[f"tables/{hex_digest}.index.jsonl"]
        index_bytes = await to_thread.run_sync(
            lambda info=index_info: _read_member_bytes(zf, info, budget)
        )
        index_entries = await to_thread.run_sync(
            lambda raw=index_bytes: parse_index_lines(raw)
        )
        await to_thread.run_sync(
            lambda rows=index_entries, e=entry, lic=licensed: verify_index_roots(
                rows,
                expected_records=e.records,
                expected_root=e.root_sha256,
                expected_license_root=lic.license_root_sha256,
            )
        )

        if rs_manifest.mode == "complete":
            parquet_info = inspected.infos[f"tables/{hex_digest}.parquet"]
            staged = await to_thread.run_sync(
                lambda info=parquet_info: _stage_member_to_temporary(
                    zf, info, files, budget
                )
            )
            staged_files.append(staged)
            expected = TableRecord(
                digest=rs_manifest.record_set_digest,
                name=entry.name,
                records=entry.records,
                schema_sha256=entry.schema_sha256,
                root_sha256=entry.root_sha256,
                license_root_sha256=licensed.license_root_sha256,
            )
            try:
                record = await tables.verify_staged_complete(staged, expected=expected)
            except DataError as error:
                msg = f"staged complete table for {entry.name} failed verification"
                raise IntegrityError(msg) from error
            verified_tables.append((staged, record))
        elif rs_manifest.mode == "rows_only":
            await _verify_partial_table(
                zf,
                inspected.infos[f"tables/{hex_digest}.parquet"],
                rs_manifest=rs_manifest,
                schema_sha256=entry.schema_sha256,
                index_entries=index_entries,
                files=files,
                tables=tables,
                budget=budget,
                staged_files=staged_files,
            )
        else:
            await to_thread.run_sync(
                lambda rows=index_entries, om=rs_manifest.omissions: (
                    verify_partial_rows(rows, (), om)
                )
            )

        synced_sets.append(
            SyncedRecordSet(
                name=rs_manifest.name,
                mode=rs_manifest.mode,
                complete=rs_manifest.complete,
                total_rows=rs_manifest.total_rows,
                synced_rows=rs_manifest.bundled_rows,
                omissions=rs_manifest.omissions,
            )
        )
    return verified_tables, synced_sets


async def _verify_partial_table(  # noqa: PLR0913 - partial verification inputs
    zf: zipfile.ZipFile,
    parquet_info: zipfile.ZipInfo,
    *,
    rs_manifest: BundledRecordSet,
    schema_sha256: str,
    index_entries: tuple[tuple[str, str, str], ...],
    files: StoreFiles,
    tables: ParquetTableStore,
    budget: _ByteBudget,
    staged_files: list[TemporaryFile],
) -> None:
    staged = await to_thread.run_sync(
        lambda: _stage_member_to_temporary(zf, parquet_info, files, budget)
    )
    staged_files.append(staged)
    try:
        try:
            bundled_rows = await tables.verify_staged_partial(
                staged,
                expected_name=rs_manifest.name,
                expected_schema_sha256=schema_sha256,
            )
        except DataError as error:
            msg = f"staged partial table for {rs_manifest.name} failed verification"
            raise IntegrityError(msg) from error
        if len(bundled_rows) != rs_manifest.bundled_rows:
            msg = (
                f"staged partial table for {rs_manifest.name} has"
                f" {len(bundled_rows)} rows, not {rs_manifest.bundled_rows}"
            )
            raise IntegrityError(msg)
        await to_thread.run_sync(
            lambda: verify_partial_rows(
                index_entries, bundled_rows, rs_manifest.omissions
            )
        )
    finally:
        staged_files.remove(staged)
        await to_thread.run_sync(lambda: _cleanup_staged([staged]))


def _cleanup_staged(staged_files: list[TemporaryFile]) -> None:
    for staged in staged_files:
        with suppress(StoreError):
            staged.remove()
        with suppress(StoreError):
            staged.close()
    staged_files.clear()

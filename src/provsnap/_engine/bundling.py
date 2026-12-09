# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `bundle` run: pack a verified snapshot into a portable `.zip` archive.

Implements ADR 0038 and ADR 0098:

1. Validates arguments, output path, and the input lockfile strictly.
2. Loads the shipped license registry and opens the local store for reading.
3. Reads and cryptographically verifies every record set's table in the
   store's single safe Parquet read mode (ADR 0086).
4. Writes each record set's full sorted index (`tables/<hex>.index.jsonl`)
   and applies the per-record export gate (`export_decision`):
   - All rows allowed -> `mode="complete"`, full Parquet table travels.
   - Some rows allowed -> `mode="rows_only"`, filtered Parquet table travels
     and exact omissions are recorded by license and reason.
   - Zero rows allowed -> `mode="by_reference"`, Parquet table is omitted and
     exact omissions are recorded by license and reason.
5. Raises `LicenseBlockedError` (exit 3) without writing the output archive
   only when `require_complete=True` and any record was omitted.
6. Includes verified raw blobs (when `include_blobs=True`) only for sources
   whose record sets are all complete, plus the verified retrieval manifest
   when present in the store, `ATTRIBUTION.md`, and `LICENSES/<license>.txt`.
7. Writes the `.zip` archive deterministically and atomically via a temporary
   file in the output directory and rename.
"""

import errno
import os
import random
import sys
import zipfile
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import aclosing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pyarrow as pa
from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core.bundles import (
    BUNDLE_VERSION,
    BundledRecordSet,
    BundleManifest,
    BundleMode,
    OmissionEntry,
    OmissionReason,
    check_member_name,
    export_decision,
    manifest_to_bytes,
    render_attribution,
    render_index_lines,
    render_license_notice,
)
from provsnap._core.canonical import DIGEST_PREFIX
from provsnap._core.errors import (
    IntegrityError,
    InternalError,
    InvalidRegistryError,
    LicenseBlockedError,
    Origin,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.licensing import Registry, read_registry
from provsnap._core.lock import Lock
from provsnap._core.manifest import ManifestRow
from provsnap._core.manifest import read_manifest as parse_manifest
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._engine.inputs import read_lock_file, read_tree_file, user_input
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.blobs import StoreBlobs
from provsnap._store.disk import Access
from provsnap._store.errors import ManifestMismatchError
from provsnap._store.snapshots import manifest_agrees, read_manifest
from provsnap._store.store import ReadStore, RunOptions, open_read
from provsnap._store.tables import ParquetTableStore, write_table_bytes

__all__ = [
    "BUNDLE_TIMESTAMP",
    "BundleResult",
    "bundle_run",
]

BUNDLE_TIMESTAMP: Final = (2026, 1, 1, 0, 0, 0)
"""Fixed DOS timestamp stored on every bundle zip member for determinism."""

_REGULAR_FILE_ATTR: Final = 0o100644 << 16
_PACKAGE: Final = Path(__file__).resolve().parent.parent
_LICENSES_DIR: Final = _PACKAGE / "licenses"
_REGISTRY_FILE: Final = "registry.toml"
_TEMP_BITS: Final = 64

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""


@dataclass(frozen=True, slots=True, kw_only=True)
class BundleResult:
    """What `bundle` produced.

    Attributes:
        snapshot_id: The bundled lock's `snapshot_id`.
        licensing_id: The bundled lock's `licensing_id`.
        output: The path where the `.zip` archive was written.
        manifest: The `BundleManifest` written to `bundle.json`.
        complete: Whether every record set in the bundle is complete.
        notices: Each notice handed on during the run.
    """

    snapshot_id: str
    licensing_id: str
    output: Path
    manifest: BundleManifest
    complete: bool
    notices: tuple[str, ...] = ()


async def bundle_run(  # noqa: PLR0913 - bundle options are explicit keywords
    lock: Path,
    output: Path,
    *,
    environ: Mapping[str, str],
    allow_noncommercial: bool = False,
    require_complete: bool = False,
    include_blobs: bool = True,
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> BundleResult:
    """Pack a verified snapshot into a portable `.zip` bundle.

    Args:
        lock: Path to the snapshot lockfile.
        output: Destination path for the `.zip` bundle archive.
        environ: Process environment supplying settings and store location.
        allow_noncommercial: Whether to allow noncommercial records to travel.
        require_complete: If `True`, raise `LicenseBlockedError` (exit 3) when
            any record is omitted by the export gate.
        include_blobs: Whether to pack raw blobs for sources whose record sets
            are all complete.
        run_options: Optional store open overrides for tests.
        notice: Optional callback receiving runtime notices.

    Returns:
        The `BundleResult` describing the written bundle.

    Raises:
        UsageError: If an option has the wrong type or `output` is unusable.
        InputFileRefusedError: If `lock` cannot be read safely.
        LicenseBlockedError: If `require_complete=True` and any record was
            gated by its license.
        VerifyAbsentError: If the local store lacks a required table or blob.
        IntegrityError: If any stored table, blob, or manifest fails
            verification.
        StoreError: If the store cannot be read.
    """
    _check_arguments(
        output,
        allow_noncommercial=allow_noncommercial,
        require_complete=require_complete,
        include_blobs=include_blobs,
    )
    with user_input():
        lock_bytes = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(lock_bytes))

    registry = await _load_shipped_registry()
    settings = read_settings(environ)
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    members: dict[str, bytes] = {"snapshot.lock": lock_bytes}

    async with open_read(
        environ,
        platform=sys.platform,
        home=resolve_home_if_needed(environ, platform=sys.platform),
        access=Access(user=os.geteuid(), shared=settings.store_shared),
        clock=SystemClock(),
        notice=hand_on,
        options=run_options,
    ) as store:
        if store.files is None:
            msg = (
                f"no store lies at {store.location}, so the snapshot cannot be bundled"
            )
            raise VerifyAbsentError(msg)

        record_sets, bundled_licenses = await _pack_record_sets(
            parsed,
            store,
            registry,
            members,
            allow_noncommercial=allow_noncommercial,
        )
        all_complete = all(rs.complete for rs in record_sets)
        if require_complete and not all_complete:
            omitted_total = sum(rs.total_rows - rs.bundled_rows for rs in record_sets)
            gated_names = ", ".join(rs.name for rs in record_sets if not rs.complete)
            msg = (
                f"export gate omitted {omitted_total} row(s) across"
                f" {gated_names}; remove --require-complete or allow"
                " noncommercial records to produce a bundle"
            )
            raise LicenseBlockedError(msg)

        manifest_rows = await _pack_retrieval_manifest(parsed, store, members)
        bundled_blobs = (
            await _pack_blobs(parsed, store, record_sets, manifest_rows, members)
            if include_blobs
            else ()
        )

    bundle_manifest = BundleManifest(
        bundle_version=BUNDLE_VERSION,
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        record_sets=tuple(record_sets),
        blobs=bundled_blobs,
    )
    members["bundle.json"] = manifest_to_bytes(bundle_manifest)
    members["ATTRIBUTION.md"] = render_attribution(
        parsed, bundle_manifest, registry
    ).encode("utf-8")
    for license_id in sorted(bundled_licenses):
        notice_text = render_license_notice(license_id, registry)
        members[f"LICENSES/{license_id}.txt"] = notice_text.encode("utf-8")

    await to_thread.run_sync(lambda: _write_zip_atomically(output, members))
    return BundleResult(
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        output=output,
        manifest=bundle_manifest,
        complete=all_complete,
        notices=tuple(notices),
    )


def _check_arguments(
    output: Path,
    *,
    allow_noncommercial: bool,
    require_complete: bool,
    include_blobs: bool,
) -> None:
    if type(allow_noncommercial) is not bool:
        msg = "allow_noncommercial must be a bool"
        raise UsageError(msg)
    if type(require_complete) is not bool:
        msg = "require_complete must be a bool"
        raise UsageError(msg)
    if type(include_blobs) is not bool:
        msg = "include_blobs must be a bool"
        raise UsageError(msg)
    if output.name in {"", ".", ".."}:
        msg = f"the bundle output path {str(output)!r} names no file"
        raise UsageError(msg)
    if output.exists() and output.is_dir():
        msg = f"the bundle output path {str(output)!r} is a directory"
        raise UsageError(msg)


async def _load_shipped_registry() -> Registry:
    data = await read_tree_file(_LICENSES_DIR, _REGISTRY_FILE)
    if data is None:  # pragma: no cover - shipped inside package
        msg = "the shipped license registry is missing"
        raise InvalidRegistryError(msg).attach_origin(Origin.DECLARATION)
    try:
        registry, _ = await to_thread.run_sync(lambda: read_registry(data))
    except (
        InvalidRegistryError
    ) as error:  # pragma: no cover - shipped registry is valid
        error.attach_origin(Origin.DECLARATION)
        raise
    return registry


async def _pack_record_sets(
    parsed: Lock,
    store: ReadStore,
    registry: Registry,
    members: dict[str, bytes],
    *,
    allow_noncommercial: bool,
) -> tuple[list[BundledRecordSet], set[str]]:
    if store.files is None:  # pragma: no cover - checked by caller
        msg = "store files must be open to pack record sets"
        raise InternalError(msg)
    tables = ParquetTableStore(store.files)
    bundled_sets: list[BundledRecordSet] = []
    bundled_licenses: set[str] = set()

    for entry, licensed in zip(
        parsed.content.record_sets,
        parsed.licensing.record_sets,
        strict=True,
    ):
        rs_digest = record_set_digest(
            entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
        )
        expected = TableRecord(
            digest=rs_digest,
            name=entry.name,
            records=entry.records,
            schema_sha256=entry.schema_sha256,
            root_sha256=entry.root_sha256,
            license_root_sha256=licensed.license_root_sha256,
        )
        loaded = await tables.load_verified_with_schema(rs_digest, expected=expected)
        if loaded is None:
            msg = (
                f"the store at {store.location} lacks the table of {entry.name},"
                " so the snapshot cannot be bundled"
            )
            raise VerifyAbsentError(msg)
        description, table = loaded

        ids = [str(v) for v in table.column("_id").to_pylist()]
        hashes = [str(v) for v in table.column("_record_sha256").to_pylist()]
        licenses = [str(v) for v in table.column("_license").to_pylist()]
        hex_digest = rs_digest.removeprefix(DIGEST_PREFIX)
        members[f"tables/{hex_digest}.index.jsonl"] = render_index_lines(
            zip(ids, hashes, licenses, strict=True)
        )

        keep_mask: list[bool] = []
        omission_counts: Counter[tuple[str, OmissionReason]] = Counter()
        for license_id in licenses:
            allowed, reason = export_decision(
                registry, license_id, allow_noncommercial=allow_noncommercial
            )
            keep_mask.append(allowed)
            if allowed:
                bundled_licenses.add(license_id)
            elif reason is not None:
                omission_counts[license_id, reason] += 1

        bundled_rows = sum(keep_mask)
        total_rows = entry.records
        omissions = tuple(
            OmissionEntry(license=lic, count=cnt, reason=reason)
            for (lic, reason), cnt in sorted(omission_counts.items())
        )
        mode: BundleMode
        if bundled_rows == total_rows:
            mode = "complete"
            complete = True
            members[f"tables/{hex_digest}.parquet"] = await to_thread.run_sync(
                lambda name=entry.name, desc=description, tbl=table: write_table_bytes(
                    name, desc, tbl
                )
            )
        elif bundled_rows > 0:
            mode = "rows_only"
            complete = False
            filtered = table.filter(pa.array(keep_mask, type=pa.bool_()))
            members[f"tables/{hex_digest}.parquet"] = await to_thread.run_sync(
                lambda name=entry.name, desc=description, tbl=filtered: (
                    write_table_bytes(name, desc, tbl)
                )
            )
        else:
            mode = "by_reference"
            complete = False

        bundled_sets.append(
            BundledRecordSet(
                name=entry.name,
                mode=mode,
                complete=complete,
                total_rows=total_rows,
                bundled_rows=bundled_rows,
                record_set_digest=rs_digest,
                root_sha256=entry.root_sha256,
                license_root_sha256=licensed.license_root_sha256,
                omissions=omissions,
            )
        )
    return bundled_sets, bundled_licenses


async def _pack_retrieval_manifest(
    parsed: Lock, store: ReadStore, members: dict[str, bytes]
) -> tuple[ManifestRow, ...]:
    named = parsed.context.retrieval_manifest
    if named is None or store.files is None:
        return ()
    data = await read_manifest(store.files.root, parsed.snapshot_id, named.name)
    if data is None:
        return ()
    if not manifest_agrees(data, named):
        msg = "the snapshot's retrieval manifest does not match the lock"
        raise ManifestMismatchError(msg)
    try:
        rows = await to_thread.run_sync(lambda: parse_manifest(data, named))
    except IntegrityError as error:
        msg = f"the snapshot's retrieval manifest is invalid: {error}"
        raise ManifestMismatchError(msg) from error
    hex_digest = named.sha256.removeprefix(DIGEST_PREFIX)
    members[f"manifests/{hex_digest}.jsonl"] = data
    return rows


async def _collect_pinned_blobs(
    parsed: Lock, store: ReadStore, complete_sources: set[str]
) -> set[str]:
    files, blobs, catalog = store.files, store.blobs, store.catalog
    raw_digests: set[str] = set()
    for artifact in parsed.content.artifacts:
        if artifact.source not in complete_sources:
            continue
        if catalog is None or files is None or blobs is None:
            msg = (
                f"the store at {store.location} lacks the catalog needed to"
                f" bundle pinned artifact {artifact.name}"
            )
            raise VerifyAbsentError(msg)
        rows = await catalog.blobs_with_content(artifact.content_sha256)
        found_raw: str | None = None
        for row in rows:
            size = await to_thread.run_sync(lambda r=row.raw_sha256: files.blob_size(r))
            if size is not None:
                found_raw = row.raw_sha256
                break
        if found_raw is None:
            msg = f"the store at {store.location} lacks pinned artifact {artifact.name}"
            raise VerifyAbsentError(msg)
        raw_digests.add(found_raw)
    return raw_digests


async def _pack_blobs(
    parsed: Lock,
    store: ReadStore,
    record_sets: list[BundledRecordSet],
    manifest_rows: tuple[ManifestRow, ...],
    members: dict[str, bytes],
) -> tuple[str, ...]:
    by_source: dict[str, list[BundledRecordSet]] = {}
    for rs in record_sets:
        source_id = rs.name.partition(".")[0]
        by_source.setdefault(source_id, []).append(rs)
    complete_sources = {
        source_id
        for source_id, items in by_source.items()
        if all(item.complete for item in items)
    }
    if not complete_sources:
        return ()

    raw_digests = await _collect_pinned_blobs(parsed, store, complete_sources)
    files, blobs = store.files, store.blobs
    if files is not None and blobs is not None:
        for mrow in manifest_rows:
            if mrow.source not in complete_sources:
                continue
            size = await to_thread.run_sync(
                lambda r=mrow.raw_sha256: files.blob_size(r)
            )
            if size is not None:
                raw_digests.add(mrow.raw_sha256)

    if not raw_digests or blobs is None:
        return ()
    ordered = tuple(sorted(raw_digests))
    for raw_sha256 in ordered:
        blob_bytes = await _read_verified_blob(blobs, raw_sha256)
        hex_digest = raw_sha256.removeprefix(DIGEST_PREFIX)
        members[f"blobs/sha256/{hex_digest}"] = blob_bytes
    return ordered


async def _read_verified_blob(blobs: StoreBlobs, raw_sha256: str) -> bytes:
    async with aclosing(blobs.read_blob(raw_sha256)) as chunks:
        parts = [chunk async for chunk in chunks]
    return b"".join(parts)


def _write_zip_atomically(output: Path, members: Mapping[str, bytes]) -> None:
    parent = output.parent
    if not parent.exists():
        msg = f"the bundle output directory {str(parent)!r} does not exist"
        raise UsageError(msg)
    for name in members:
        check_member_name(name)
    token = f"{random.SystemRandom().getrandbits(_TEMP_BITS):016x}"
    temp_path = parent / f".provsnap-bundle-{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temp_path, flags, 0o644)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create temporary bundle file beside {str(output)!r} ({code})"
        raise UsageError(msg) from None
    try:
        with os.fdopen(fd, "wb") as stream:
            with zipfile.ZipFile(
                stream, mode="w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                for name in sorted(members):
                    info = zipfile.ZipInfo(filename=name, date_time=BUNDLE_TIMESTAMP)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = _REGULAR_FILE_ATTR
                    zf.writestr(info, members[name])
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(output)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise

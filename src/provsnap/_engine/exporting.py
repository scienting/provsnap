# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `export` run: write verified, license-gated tables plus Croissant 1.1 metadata.

Implements ADR 0030, ADR 0038, and ADR 0100:

1. Strictly validates arguments, destination directory, and the input lockfile.
2. Loads the shipped license registry and opens the local store read-only.
3. Reads and cryptographically verifies every record set's table via
   `ParquetTableStore.load_verified_with_schema` (never importing
   `pyarrow.parquet` outside `provsnap._store.tables`).
4. Applies `export_decision` to every row: unverified, conflict, forbidden, and
   unknown-redistribution rows are omitted and recorded in `omissions`;
   noncommercial rows travel only when `allow_noncommercial=True`.
5. Writes one file per record set (`<record_set>.parquet` via
   `write_table_bytes` or `<record_set>.csv` formatted deterministically as
   UTF-8 CSV), plus `snapshot.lock`, `ATTRIBUTION.md`, and `croissant.json`
   (when `croissant=True`, serialized as canonical JSON via
   `provsnap._core.croissant`).
"""

import csv
import datetime as dt
import errno
import io
import os
import random
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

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
    export_decision,
    render_attribution,
)
from provsnap._core.canonical import JsonValue, canonical_json, digest
from provsnap._core.croissant import (
    ExportedFile,
    build_croissant,
    croissant_to_bytes,
)
from provsnap._core.errors import (
    InternalError,
    InvalidRegistryError,
    Origin,
    UnsafeNameError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.licensing import Registry, read_registry
from provsnap._core.lock import Lock
from provsnap._core.merkle import record_set_digest
from provsnap._core.paper_kit import (
    PaperOmission,
    render_bibtex,
    render_data_availability,
)
from provsnap._core.reader import read_lock
from provsnap._engine.inputs import read_lock_file, read_tree_file, user_input
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.disk import Access
from provsnap._store.store import ReadStore, RunOptions, open_read
from provsnap._store.tables import ParquetTableStore, write_table_bytes

__all__ = [
    "ExportFormat",
    "ExportOmission",
    "ExportResult",
    "export_run",
]

type ExportFormat = Literal["parquet", "csv"]
"""Supported record-set file formats for `export`."""

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""

_PACKAGE: Final = Path(__file__).resolve().parent.parent
_LICENSES_DIR: Final = _PACKAGE / "licenses"
_REGISTRY_FILE: Final = "registry.toml"
_TEMP_BITS: Final = 64
_RCSB_FILE_EXTENSIONS: Final[Mapping[str, str]] = {
    "mmcif": "cif.gz",
    "bcif": "bcif.gz",
    "assembly_mmcif": "cif.gz",
    "sf_cif": "sf.cif.gz",
    "validation_cif": "validation.cif.gz",
    "validation_xml": "validation.xml.gz",
    "ccd_cif": "ccd.cif",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportOmission:
    """Count of rows omitted from one exported record set by the license gate.

    Attributes:
        record_set: Full record-set name.
        license: License ID of the omitted rows.
        count: Number of omitted rows, at least 1.
        reason: Export-gate omission reason.
    """

    record_set: str
    license: str
    count: int
    reason: OmissionReason


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportResult:
    """What `export` produced in `output_dir`.

    Attributes:
        snapshot_id: The exported lock's `snapshot_id`.
        licensing_id: The exported lock's `licensing_id`.
        output_dir: Directory where exported files were written.
        format: Distribution format (`"parquet"` or `"csv"`).
        files: Metadata for each written record-set file, sorted by record set.
        omissions: Sorted omissions recorded by the license export gate.
        croissant_path: Path to `croissant.json`, or `None` when disabled.
        references_path: Path to `references.bib`, or `None` when `paper_kit` is
            disabled.
        data_availability_path: Path to `data_availability.md`, or `None` when
            `paper_kit` is disabled.
        materialized_files: Sorted paths of verified raw files written under
            `files/` when `include_files=True`.
        notices: Notices emitted during the run.
    """

    snapshot_id: str
    licensing_id: str
    output_dir: Path
    format: ExportFormat
    files: tuple[ExportedFile, ...]
    omissions: tuple[ExportOmission, ...]
    croissant_path: Path | None
    references_path: Path | None = None
    data_availability_path: Path | None = None
    materialized_files: tuple[Path, ...] = ()
    notices: tuple[str, ...] = ()


async def export_run(  # noqa: PLR0913 - explicit export options
    lock: Path,
    output_dir: Path,
    *,
    fmt: ExportFormat = "parquet",
    allow_noncommercial: bool = False,
    croissant: bool = True,
    paper_kit: bool = False,
    include_files: bool = False,
    environ: Mapping[str, str],
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> ExportResult:
    """Export a verified snapshot into a directory of Parquet or CSV files.

    Args:
        lock: Path to the snapshot lockfile.
        output_dir: Destination directory (created if absent).
        fmt: Distribution file format, `"parquet"` or `"csv"`.
        allow_noncommercial: Whether noncommercial rows may be exported.
        croissant: Whether to emit canonical Croissant 1.1 `croissant.json`.
        paper_kit: Whether to emit publication files (`references.bib` and
            `data_availability.md`).
        include_files: Whether to materialize verified structure and artifact
            files (such as `.cif.gz` for `rcsb.files`) under `files/`.
        environ: Process environment supplying settings and store location.
        run_options: Optional store open overrides for tests.
        notice: Optional callback receiving store waiting notices.

    Returns:
        The `ExportResult` describing every exported file and omission.

    Raises:
        UsageError: If options are invalid or `output_dir` is unusable.
        InputFileRefusedError: If `lock` cannot be read safely.
        VerifyAbsentError: If the local store lacks any required table or blob.
        IntegrityError: If any stored table or blob fails verification.
        StoreError: If the store cannot be read.
    """
    _check_arguments(
        output_dir,
        fmt=fmt,
        allow_noncommercial=allow_noncommercial,
        croissant=croissant,
        paper_kit=paper_kit,
        include_files=include_files,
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
                f"no store lies at {store.location}, so the snapshot cannot be exported"
            )
            raise VerifyAbsentError(msg)
        (
            payloads,
            exported_files,
            omissions,
            manifest_sets,
            materialized_rel,
        ) = await _prepare_exports(
            parsed,
            store,
            registry,
            fmt=fmt,
            allow_noncommercial=allow_noncommercial,
            include_files=include_files,
        )

    summary_manifest = BundleManifest(
        bundle_version=BUNDLE_VERSION,
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        record_sets=tuple(manifest_sets),
        blobs=(),
    )
    payloads["snapshot.lock"] = lock_bytes
    payloads["ATTRIBUTION.md"] = render_attribution(
        parsed, summary_manifest, registry
    ).encode("utf-8")

    croissant_path: Path | None = None
    if croissant:
        doc = await to_thread.run_sync(
            lambda: build_croissant(parsed, exported_files, distribution_format=fmt)
        )
        payloads["croissant.json"] = await to_thread.run_sync(
            lambda: croissant_to_bytes(doc)
        )
        croissant_path = output_dir / "croissant.json"

    references_path: Path | None = None
    data_availability_path: Path | None = None
    if paper_kit:
        paper_omissions = tuple(
            PaperOmission(
                record_set=om.record_set,
                license=om.license,
                count=om.count,
                reason=om.reason,
            )
            for om in omissions
        )
        bib_text = await to_thread.run_sync(lambda: render_bibtex(parsed))
        das_text = await to_thread.run_sync(
            lambda: render_data_availability(
                parsed, omissions=paper_omissions, lock_filename="snapshot.lock"
            )
        )
        payloads["references.bib"] = bib_text.encode("utf-8")
        payloads["data_availability.md"] = das_text.encode("utf-8")
        references_path = output_dir / "references.bib"
        data_availability_path = output_dir / "data_availability.md"

    await to_thread.run_sync(lambda: _write_export_dir(output_dir, payloads))
    return ExportResult(
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        output_dir=output_dir,
        format=fmt,
        files=tuple(exported_files),
        omissions=tuple(omissions),
        croissant_path=croissant_path,
        references_path=references_path,
        data_availability_path=data_availability_path,
        materialized_files=tuple(output_dir / rel for rel in sorted(materialized_rel)),
        notices=tuple(notices),
    )


def _check_arguments(  # noqa: PLR0913 - explicit export flags
    output_dir: Path,
    *,
    fmt: str,
    allow_noncommercial: bool,
    croissant: bool,
    paper_kit: bool,
    include_files: bool,
) -> None:
    if fmt not in {"parquet", "csv"}:
        msg = f"unsupported export format {fmt!r}; expected 'parquet' or 'csv'"
        raise UsageError(msg)
    if type(allow_noncommercial) is not bool:
        msg = "allow_noncommercial must be a bool"
        raise UsageError(msg)
    if type(croissant) is not bool:
        msg = "croissant must be a bool"
        raise UsageError(msg)
    if type(paper_kit) is not bool:
        msg = "paper_kit must be a bool"
        raise UsageError(msg)
    if type(include_files) is not bool:
        msg = "include_files must be a bool"
        raise UsageError(msg)
    if not str(output_dir):
        msg = "export output directory must not be empty"
        raise UsageError(msg)
    if output_dir.exists() and not output_dir.is_dir():
        msg = f"the export output path {str(output_dir)!r} is not a directory"
        raise UsageError(msg)


async def _load_shipped_registry() -> Registry:
    data = await read_tree_file(_LICENSES_DIR, _REGISTRY_FILE)
    if data is None:  # pragma: no cover - shipped inside package
        msg = "the shipped license registry is missing"
        raise InvalidRegistryError(msg).attach_origin(Origin.DECLARATION)
    registry, _ = await to_thread.run_sync(lambda: read_registry(data))
    return registry


async def _prepare_exports(  # noqa: PLR0913 - explicit export parameters
    parsed: Lock,
    store: ReadStore,
    registry: Registry,
    *,
    fmt: ExportFormat,
    allow_noncommercial: bool,
    include_files: bool,
) -> tuple[
    dict[str, bytes],
    list[ExportedFile],
    list[ExportOmission],
    list[BundledRecordSet],
    list[str],
]:
    if store.files is None:  # pragma: no cover - checked by caller
        msg = "store files must be open to export record sets"
        raise InternalError(msg)
    tables = ParquetTableStore(store.files)
    payloads: dict[str, bytes] = {}
    exported_files: list[ExportedFile] = []
    all_omissions: list[ExportOmission] = []
    manifest_sets: list[BundledRecordSet] = []
    materialized_rel: list[str] = []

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
                " so the snapshot cannot be exported"
            )
            raise VerifyAbsentError(msg)
        description, table = loaded
        (
            exported_table,
            exported_rows,
            exported_licenses,
            rs_omissions,
        ) = _filter_exported_table(
            table,
            entry.records,
            registry,
            allow_noncommercial=allow_noncommercial,
        )
        total_rows = entry.records

        filename = f"{entry.name}.{fmt}"
        if fmt == "parquet":
            file_bytes = await to_thread.run_sync(
                lambda name=entry.name, desc=description, tbl=exported_table: (
                    write_table_bytes(name, desc, tbl)
                )
            )
        else:
            file_bytes = await to_thread.run_sync(
                lambda tbl=exported_table: _table_to_csv_bytes(tbl)
            )
        payloads[filename] = file_bytes
        if include_files and entry.name == "rcsb.files":
            materialized_rel.extend(
                await _materialize_rcsb_files(exported_table, store, payloads)
            )
        elif include_files and entry.name == "huggingface.files":
            materialized_rel.extend(
                await _materialize_huggingface_files(exported_table, store, payloads)
            )

        all_omissions.extend(
            ExportOmission(
                record_set=entry.name,
                license=om.license,
                count=om.count,
                reason=om.reason,
            )
            for om in rs_omissions
        )
        mode, complete = _bundle_mode(exported_rows, total_rows)

        manifest_sets.append(
            BundledRecordSet(
                name=entry.name,
                mode=mode,
                complete=complete,
                total_rows=total_rows,
                bundled_rows=exported_rows,
                record_set_digest=rs_digest,
                root_sha256=entry.root_sha256,
                license_root_sha256=licensed.license_root_sha256,
                omissions=rs_omissions,
            )
        )
        exported_files.append(
            ExportedFile(
                record_set=entry.name,
                filename=filename,
                sha256=digest(file_bytes),
                content_size=len(file_bytes),
                schema=description,
                rows=exported_rows,
                licenses=tuple(sorted(exported_licenses)),
            )
        )

    if include_files and parsed.content.artifacts:
        added_artifacts = await _materialize_pinned_artifacts(
            parsed, manifest_sets, store, payloads
        )
        materialized_rel.extend(added_artifacts)

    return payloads, exported_files, all_omissions, manifest_sets, materialized_rel


def _filter_exported_table(
    table: pa.Table,
    total_rows: int,
    registry: Registry,
    *,
    allow_noncommercial: bool,
) -> tuple[pa.Table, int, set[str], tuple[OmissionEntry, ...]]:
    licenses = [str(v) for v in table.column("_license").to_pylist()]
    keep_mask: list[bool] = []
    exported_licenses: set[str] = set()
    omission_counts: Counter[tuple[str, OmissionReason]] = Counter()
    for license_id in licenses:
        allowed, reason = export_decision(
            registry, license_id, allow_noncommercial=allow_noncommercial
        )
        keep_mask.append(allowed)
        if allowed:
            exported_licenses.add(license_id)
        elif reason is not None:
            omission_counts[license_id, reason] += 1
    exported_rows = sum(keep_mask)
    exported_table = (
        table
        if exported_rows == total_rows
        else table.filter(pa.array(keep_mask, type=pa.bool_()))
    )
    rs_omissions = tuple(
        OmissionEntry(license=lic, count=cnt, reason=reason)
        for (lic, reason), cnt in sorted(omission_counts.items())
    )
    return exported_table, exported_rows, exported_licenses, rs_omissions


def _bundle_mode(exported_rows: int, total_rows: int) -> tuple[BundleMode, bool]:
    if exported_rows == total_rows:
        return "complete", True
    if exported_rows > 0:
        return "rows_only", False
    return "by_reference", False


async def _read_verified_blob_bytes(store: ReadStore, raw_sha256: str) -> bytes:
    if store.blobs is None:
        msg = (
            f"the store at {store.location} has no open blob store, so raw files"
            " cannot be materialized"
        )
        raise VerifyAbsentError(msg)
    if not await store.blobs.has_blob(raw_sha256):
        msg = (
            f"the store at {store.location} lacks blob {raw_sha256}, so it"
            " cannot be materialized"
        )
        raise VerifyAbsentError(msg)
    chunks = [chunk async for chunk in store.blobs.read_blob(raw_sha256)]
    return b"".join(chunks)


async def _materialize_rcsb_files(
    exported_table: pa.Table, store: ReadStore, payloads: dict[str, bytes]
) -> list[str]:
    names = set(exported_table.schema.names)
    if not names >= {"pdb_id", "file_kind", "raw_sha256"}:
        return []
    has_qualifier = "file_qualifier" in names
    added: list[str] = []
    for row in exported_table.to_pylist():
        pdb_id = str(row["pdb_id"])
        file_kind = str(row["file_kind"])
        raw_sha256 = str(row["raw_sha256"])
        qualifier = row["file_qualifier"] if has_qualifier else None
        ext = _RCSB_FILE_EXTENSIONS.get(file_kind, file_kind)
        if file_kind == "ccd_cif" and isinstance(qualifier, str) and qualifier:
            rel = f"files/ccd/{qualifier}.cif"
        elif file_kind == "assembly_mmcif" and isinstance(qualifier, str) and qualifier:
            rel = f"files/{pdb_id}-assembly{qualifier}.{ext}"
        else:
            rel = f"files/{pdb_id}.{ext}"
        payloads[rel] = await _read_verified_blob_bytes(store, raw_sha256)
        added.append(rel)
    return added


def _safe_rel_segments(raw: str, *, what: str) -> tuple[str, ...]:
    if not raw or raw.startswith("/") or raw.endswith("/") or "\\" in raw:
        msg = f"unsafe {what} {raw!r} for file materialization"
        raise UnsafeNameError(msg)
    parts = raw.split("/")
    for part in parts:
        if not part or part in {".", ".."} or "\x00" in part:
            msg = f"unsafe {what} {raw!r} for file materialization"
            raise UnsafeNameError(msg)
    return tuple(parts)


async def _materialize_huggingface_files(
    exported_table: pa.Table, store: ReadStore, payloads: dict[str, bytes]
) -> list[str]:
    names = set(exported_table.schema.names)
    if not names >= {"repo_id", "path", "raw_sha256"}:
        return []
    added: list[str] = []
    for row in exported_table.to_pylist():
        repo_id = str(row["repo_id"])
        repo_kind, sep, owner_repo = repo_id.partition(":")
        if not sep or repo_kind not in {"dataset", "model"}:
            msg = f"unsafe Hugging Face repo_id {repo_id!r} for file materialization"
            raise UnsafeNameError(msg)
        repo_parts = _safe_rel_segments(owner_repo, what="Hugging Face repo_id")
        path_parts = _safe_rel_segments(str(row["path"]), what="Hugging Face file path")
        raw_sha256 = str(row["raw_sha256"])
        rel = "/".join(("files", "huggingface", repo_kind, *repo_parts, *path_parts))
        payloads[rel] = await _read_verified_blob_bytes(store, raw_sha256)
        added.append(rel)
    return added


async def _materialize_pinned_artifacts(
    parsed: Lock,
    manifest_sets: list[BundledRecordSet],
    store: ReadStore,
    payloads: dict[str, bytes],
) -> list[str]:
    complete_by_name = {rs.name: rs.complete for rs in manifest_sets}
    if store.blobs is None:
        msg = (
            f"the store at {store.location} has no open blob store, so artifacts"
            " cannot be materialized"
        )
        raise VerifyAbsentError(msg)
    added: list[str] = []
    for art in parsed.content.artifacts:
        consumers = [
            rs.name
            for rs in parsed.content.record_sets
            if any(
                ref.kind == "artifact" and ref.digest == art.content_sha256
                for ref in rs.derived_from
            )
        ]
        if not consumers or not all(complete_by_name.get(c, False) for c in consumers):
            continue
        blob = await store.blobs.find_blob(art.content_sha256)
        if blob is None:
            msg = (
                f"the store at {store.location} lacks artifact"
                f" {art.source}/{art.name} ({art.content_sha256})"
            )
            raise VerifyAbsentError(msg)
        rel = f"files/{art.source}/{art.name}"
        payloads[rel] = await _read_verified_blob_bytes(store, blob.raw_sha256)
        added.append(rel)
    return added


def _table_to_csv_bytes(table: pa.Table) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    columns = list(table.schema.names)
    writer.writerow(columns)
    for batch in table.to_batches():
        for row in batch.to_pylist():
            writer.writerow([_csv_cell(row[col]) for col in columns])
    return buf.getvalue().encode("utf-8")


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, list):
        converted: list[JsonValue] = [
            item.isoformat() if isinstance(item, dt.date) else item for item in value
        ]
        return canonical_json(converted).decode("utf-8")
    return str(value)


def _write_export_dir(output_dir: Path, payloads: Mapping[str, bytes]) -> None:
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create export directory {str(output_dir)!r} ({code})"
        raise UsageError(msg) from None
    rng = random.SystemRandom()
    for name in sorted(payloads):
        _write_file_atomically(output_dir / name, payloads[name], rng)


def _write_file_atomically(target: Path, data: bytes, rng: random.SystemRandom) -> None:
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create export directory {str(parent)!r} ({code})"
        raise UsageError(msg) from None
    token = f"{rng.getrandbits(_TEMP_BITS):016x}"
    temp_path = parent / f".provsnap-export-{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temp_path, flags, 0o644)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create temporary export file beside {str(target)!r} ({code})"
        raise UsageError(msg) from None
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(target)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise

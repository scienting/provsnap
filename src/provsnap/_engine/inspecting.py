# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `inspect` run: lineage, transformation deltas, audits, and record traces.

Implements ADR 0105 by opening the local store read-only (`open_read`),
walking `content.parents` back to root snapshots through
`read_snapshot_lock`, loading verified tables through
`ParquetTableStore.load_verified_with_schema`, optionally previewing raw
upstream HTTP blobs through `StoreBlobs.read_blob`, and assembling a pure
`InspectReport` with ASCII/Mermaid flow diagrams and Markdown report output.
"""

import errno
import os
import random
import sys
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pyarrow as pa
from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core.errors import UsageError, VerifyAbsentError
from provsnap._core.inspecting import (
    ArtifactSummary,
    BioaffinityAuditSummary,
    ColumnProfile,
    DiagramFormat,
    InspectReport,
    LineageNode,
    ParseAuditSummary,
    RecordSetSummary,
    RecordTrace,
    TransformDelta,
    audit_bioaffinity_rows,
    audit_parsed_annotation_rows,
    build_record_traces,
    compute_transform_delta,
    profile_columns,
    render_markdown_report,
)
from provsnap._core.inspecting_html import render_html_report
from provsnap._core.lock import Lock
from provsnap._core.manifest import read_manifest as parse_manifest
from provsnap._core.merkle import record_set_digest
from provsnap._core.model import Model, thaw_object
from provsnap._core.reader import read_lock
from provsnap._engine.code_refs import resolve_code_refs
from provsnap._engine.inputs import read_lock_file, user_input
from provsnap._engine.locking import _sync_directory
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.blobs import StoreBlobs
from provsnap._store.disk import Access
from provsnap._store.snapshots import read_manifest, read_snapshot_lock
from provsnap._store.store import ReadStore, RunOptions, open_read
from provsnap._store.tables import ParquetTableStore

if TYPE_CHECKING:
    from provsnap._core.canonical import JsonValue

__all__ = [
    "inspect_run",
]

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""

_GZIP_MAGIC: Final = b"\x1f\x8b"
_TEMP_BITS: Final = 64
_DEFAULT_PREVIEW_BYTES: Final = 400
_MAX_PREVIEW_READ_BYTES: Final = 64 * 1024


def _check_report_path(path: Path) -> None:
    if path.name in {"", ".", ".."}:
        msg = f"report path {str(path)!r} names no file"
        raise UsageError(msg)
    if path.exists() and path.is_dir():
        msg = f"report path {str(path)!r} is a directory"
        raise UsageError(msg)
    if not path.parent.exists():
        msg = f"report directory {str(path.parent)!r} does not exist"
        raise UsageError(msg)


def _check_inspect_options(
    *,
    sample: int,
    diagram: str,
    report_md: Path | None,
    report_html: Path | None,
    source_url: str | None,
) -> DiagramFormat:
    if type(sample) is not int or sample < 0:
        msg = "sample must be a non-negative integer"
        raise UsageError(msg)
    if diagram not in {"ascii", "mermaid", "none"}:
        msg = (
            f"unsupported diagram format {diagram!r}; expected ascii, mermaid, or none"
        )
        raise UsageError(msg)
    if report_md is not None:
        _check_report_path(report_md)
    if report_html is not None:
        _check_report_path(report_html)
    if source_url is not None and not source_url.startswith(("https://", "http://")):
        msg = f"source_url {source_url!r} must start with https:// or http://"
        raise UsageError(msg)
    if diagram == "ascii":
        return "ascii"
    if diagram == "mermaid":
        return "mermaid"
    return "none"


async def inspect_run(  # noqa: PLR0913 - explicit CLI/API inspection options
    lock: Path,
    *,
    record_set: str | None = None,
    sample: int = 5,
    all_rows: bool = False,
    cid: str | None = None,
    aid: str | None = None,
    heading: str | None = None,
    rule: str | None = None,
    raw_preview: bool = False,
    raw_preview_bytes: int = _DEFAULT_PREVIEW_BYTES,
    diagram: str = "ascii",
    report_md: Path | None = None,
    report_html: Path | None = None,
    source_url: str | None = None,
    environ: Mapping[str, str],
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> InspectReport:
    """Inspect a snapshot lockfile's lineage, transformations, audits, and traces.

    Args:
        lock: Path to the snapshot lockfile to inspect.
        record_set: Optional single record-set name to focus on.
        sample: Maximum number of matching rows to trace when `all_rows` is false.
        all_rows: Emit traces for every matching row instead of capping at `sample`.
        cid: Optional compound ID filter for record traces.
        aid: Optional BioAssay ID filter for record traces.
        heading: Optional annotation heading filter for record traces.
        rule: Optional `parser_rule` filter (such as `"unparsed"`).
        raw_preview: Include decoded previews of raw upstream HTTP blobs.
        raw_preview_bytes: Maximum decoded characters per raw blob preview.
        diagram: Flow diagram format (`"ascii"`, `"mermaid"`, or `"none"`).
        report_md: Optional destination path for a standalone Markdown audit report.
        report_html: Optional destination path for an offline interactive HTML report.
        source_url: Optional GitHub blob base URL for code links in HTML reports.
        environ: Process environment supplying settings and store location.
        run_options: Optional store open overrides for tests.
        notice: Optional callback receiving store waiting notices.

    Returns:
        The verified `InspectReport`.
    """
    _check_inspect_options(
        sample=sample,
        diagram=diagram,
        report_md=report_md,
        report_html=report_html,
        source_url=source_url,
    )
    with user_input():
        lock_bytes = await read_lock_file(lock)
        target_lock = await to_thread.run_sync(lambda: read_lock(lock_bytes))

    target_names = [rs.name for rs in target_lock.content.record_sets]
    if record_set is not None and record_set not in target_names:
        msg = f"lock has no record set named {record_set!r}"
        raise UsageError(msg)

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
                f"no store lies at {store.location},"
                " so the snapshot cannot be inspected"
            )
            raise VerifyAbsentError(msg)
        report = await _build_inspect_report(
            target_lock=target_lock,
            store=store,
            record_set=record_set,
            sample=sample,
            all_rows=all_rows,
            cid=cid,
            aid=aid,
            heading=heading,
            rule=rule,
            raw_preview=raw_preview,
            raw_preview_bytes=raw_preview_bytes,
            source_url=source_url,
            notices=tuple(notices),
        )

    if report_md is not None:
        md_bytes = render_markdown_report(report).encode("utf-8")
        rng = random.SystemRandom()
        await to_thread.run_sync(
            lambda: _write_text_atomically(report_md, md_bytes, rng)
        )
    if report_html is not None:
        html_bytes = render_html_report(report).encode("utf-8")
        rng = random.SystemRandom()
        await to_thread.run_sync(
            lambda: _write_text_atomically(report_html, html_bytes, rng)
        )
    return report


async def _walk_lineage(target_lock: Lock, store: ReadStore) -> list[Lock]:
    """Walk `content.parents` in the local store and return locks root-first."""
    ordered: list[Lock] = []
    visited: set[str] = set()

    async def visit(current: Lock) -> None:
        if current.snapshot_id in visited:
            return
        visited.add(current.snapshot_id)
        if store.files is not None:
            for parent_id in current.content.parents:
                raw = await read_snapshot_lock(store.files.root, parent_id)
                if raw is None:
                    continue
                parent_lock = await to_thread.run_sync(lambda b=raw: read_lock(b))
                await visit(parent_lock)
        ordered.append(current)

    await visit(target_lock)
    return ordered


async def _load_lock_tables(
    lock: Lock, tables: ParquetTableStore
) -> dict[str, pa.Table]:
    loaded_map: dict[str, pa.Table] = {}
    for rs, lic in zip(
        lock.content.record_sets, lock.licensing.record_sets, strict=True
    ):
        rs_digest = record_set_digest(
            rs.root_sha256, rs.schema_sha256, lic.license_root_sha256
        )
        expected = TableRecord(
            digest=rs_digest,
            name=rs.name,
            records=rs.records,
            schema_sha256=rs.schema_sha256,
            root_sha256=rs.root_sha256,
            license_root_sha256=lic.license_root_sha256,
        )
        loaded = await tables.load_verified_with_schema(rs_digest, expected=expected)
        if loaded is not None:
            loaded_map[rs.name] = loaded[1]
    return loaded_map


async def _collect_artifacts(
    lineage_locks: list[Lock],
    store: ReadStore,
    *,
    raw_preview: bool,
    raw_preview_bytes: int,
) -> tuple[list[ArtifactSummary], dict[str, str], dict[str, str]]:
    seen_sha: set[str] = set()
    artifacts: list[ArtifactSummary] = []
    url_by_sha: dict[str, str] = {}
    preview_by_sha: dict[str, str] = {}

    for lock in lineage_locks:
        named = lock.context.retrieval_manifest
        if named is None or store.files is None:
            continue
        raw_m = await read_manifest(store.files.root, lock.snapshot_id, named.name)
        if raw_m is None:
            continue
        rows = await to_thread.run_sync(lambda b=raw_m: parse_manifest(b))
        for mrow in rows:
            raw_sha = mrow.raw_sha256
            content_sha = mrow.content_sha256
            url_by_sha.setdefault(raw_sha, mrow.url)
            url_by_sha.setdefault(content_sha, mrow.url)
            if raw_sha in seen_sha:
                continue
            seen_sha.add(raw_sha)
            prev = (
                await _read_blob_preview(store.blobs, raw_sha, raw_preview_bytes)
                if raw_preview and store.blobs is not None
                else None
            )
            if prev is not None:
                preview_by_sha[raw_sha] = prev
                preview_by_sha[content_sha] = prev
            artifacts.append(
                ArtifactSummary(
                    url=mrow.url,
                    raw_sha256=raw_sha,
                    status=200,
                    size_bytes=mrow.size,
                    preview=prev,
                )
            )
    return artifacts, url_by_sha, preview_by_sha


async def _read_blob_preview(
    blobs: StoreBlobs, raw_sha256: str, max_chars: int
) -> str | None:
    if not await blobs.has_blob(raw_sha256):
        return None
    buf = bytearray()
    async for chunk in blobs.read_blob(raw_sha256):
        buf.extend(chunk)
        if len(buf) >= _MAX_PREVIEW_READ_BYTES:
            break
    raw = bytes(buf)
    if raw.startswith(_GZIP_MAGIC):
        try:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = decomp.decompress(raw, max_chars * 4)
        except zlib.error:
            return "<gzip binary payload>"
    text = raw.decode("utf-8", errors="replace").replace("\r", " ").replace("\n", " ")
    if len(text) > max_chars:
        return text[: max(max_chars - 3, 0)] + "..."
    return text


def _build_lineage_node(
    lock: Lock, loaded_tables: Mapping[str, pa.Table]
) -> LineageNode:
    rs_summaries: list[RecordSetSummary] = []
    for rs, lic in zip(
        lock.content.record_sets, lock.licensing.record_sets, strict=True
    ):
        tbl = loaded_tables.get(rs.name)
        cols = tuple(tbl.column_names) if tbl is not None else ()
        tx = rs.transform
        tx_params: dict[str, JsonValue] = {}
        if isinstance(tx.params, Model):
            dumped = tx.params.model_dump(mode="json")
            tx_params = {str(k): v for k, v in dumped.items()}
        else:
            tx_params = thaw_object(tx.params)
        rs_summaries.append(
            RecordSetSummary(
                name=rs.name,
                tier=rs.tier,
                records=rs.records,
                columns=cols,
                transform_id=tx.id,
                transform_version=tx.version,
                transform_params=tx_params,
                derived_from=tuple((ref.kind, ref.digest) for ref in rs.derived_from),
                licenses=tuple(sorted(lic.licenses.items())),
                excluded_imprecise=(
                    None if rs.excluded is None else rs.excluded.imprecise
                ),
                excluded_undated=(None if rs.excluded is None else rs.excluded.undated),
            )
        )
    ret_count = len(lock.context.retrievals)
    if lock.context.retrieval_manifest is not None:
        ret_count = max(ret_count, lock.context.retrieval_manifest.rows)
    return LineageNode(
        snapshot_id=lock.snapshot_id,
        name=lock.content.name,
        version=lock.content.version,
        parents=tuple(lock.content.parents),
        sources=tuple(src.id for src in lock.content.sources),
        record_sets=tuple(rs_summaries),
        verdict=lock.licensing.verdict.verdict.value,
        reason_codes=tuple(c.value for c in lock.licensing.verdict.reason_codes),
        retrieval_count=ret_count,
    )


def _parent_sets_for_derived(
    rs_sum: RecordSetSummary,
    parent_ids: set[str],
    default_parent: str,
    rs_by_root: Mapping[str, list[tuple[str, RecordSetSummary]]],
) -> tuple[str, list[RecordSetSummary]]:
    parent_sets: list[RecordSetSummary] = []
    parent_snap = default_parent
    for kind, dig in rs_sum.derived_from:
        if kind != "record_set":
            continue
        for snap_id, cand in rs_by_root.get(dig, ()):
            if snap_id in parent_ids:
                parent_snap = snap_id
                parent_sets.append(cand)
    return parent_snap, parent_sets


def _compute_lineage_deltas(
    lineage_locks: Sequence[Lock],
    nodes_by_id: Mapping[str, LineageNode],
) -> list[TransformDelta]:
    rs_by_root: dict[str, list[tuple[str, RecordSetSummary]]] = {}
    for lock in lineage_locks:
        node = nodes_by_id[lock.snapshot_id]
        for rs_model, rs_sum in zip(
            lock.content.record_sets, node.record_sets, strict=True
        ):
            rs_by_root.setdefault(rs_model.root_sha256, []).append(
                (lock.snapshot_id, rs_sum)
            )

    deltas: list[TransformDelta] = []
    for lock in lineage_locks:
        if not lock.content.parents:
            continue
        node = nodes_by_id[lock.snapshot_id]
        parent_ids = set(lock.content.parents)
        for rs_sum in node.record_sets:
            if rs_sum.transform_id is None:
                continue
            parent_snap, parent_sets = _parent_sets_for_derived(
                rs_sum, parent_ids, lock.content.parents[0], rs_by_root
            )
            delta = compute_transform_delta(
                child_snapshot_id=lock.snapshot_id,
                child_rs=rs_sum,
                parent_snapshot_id=parent_snap,
                parent_record_sets=parent_sets,
            )
            if delta is not None:
                deltas.append(delta)
    return deltas


async def _build_inspect_report(  # noqa: PLR0913 - internal report assembly
    *,
    target_lock: Lock,
    store: ReadStore,
    record_set: str | None,
    sample: int,
    all_rows: bool,
    cid: str | None,
    aid: str | None,
    heading: str | None,
    rule: str | None,
    raw_preview: bool,
    raw_preview_bytes: int,
    source_url: str | None,
    notices: tuple[str, ...],
) -> InspectReport:
    if store.files is None:  # pragma: no cover - checked by caller
        msg = "store has no files"
        raise VerifyAbsentError(msg)
    tables = ParquetTableStore(store.files)
    lineage_locks = await _walk_lineage(target_lock, store)

    tables_by_snap: dict[str, dict[str, pa.Table]] = {}
    nodes: list[LineageNode] = []
    parent_by_id: dict[str, Mapping[str, object]] = {}
    for lock in lineage_locks:
        loaded = await _load_lock_tables(lock, tables)
        tables_by_snap[lock.snapshot_id] = loaded
        nodes.append(_build_lineage_node(lock, loaded))
        if lock.snapshot_id != target_lock.snapshot_id:
            for tbl in loaded.values():
                for row in tbl.to_pylist():
                    parent_by_id[str(row["_id"])] = row

    nodes_by_id = {n.snapshot_id: n for n in nodes}
    deltas = _compute_lineage_deltas(lineage_locks, nodes_by_id)
    artifacts, url_by_sha, preview_by_sha = await _collect_artifacts(
        lineage_locks,
        store,
        raw_preview=raw_preview,
        raw_preview_bytes=raw_preview_bytes,
    )

    target_tables = tables_by_snap[target_lock.snapshot_id]
    selected_names = (
        [record_set]
        if record_set is not None
        else [rs.name for rs in target_lock.content.record_sets]
    )

    column_profiles: dict[str, tuple[ColumnProfile, ...]] = {}
    parse_audits: list[ParseAuditSummary] = []
    bio_audits: list[BioaffinityAuditSummary] = []
    all_traces: list[RecordTrace] = []
    total_matching = 0
    any_truncated = False

    for name in selected_names:
        tbl = target_tables.get(name)
        if tbl is None:
            msg = f"the store at {store.location} lacks the table of {name}"
            raise VerifyAbsentError(msg)
        rows = tbl.to_pylist()
        column_profiles[name] = profile_columns(rows, tbl.column_names)
        if name in {
            "derived.pubchem_parsed_annotations",
            "derived.pubchem_compound_annotations",
        }:
            parse_audits.append(audit_parsed_annotation_rows(name, rows))
        elif name == "derived.pubchem_bioaffinity":
            bio_audits.append(audit_bioaffinity_rows(name, rows))
        traces, matched, truncated = build_record_traces(
            name,
            rows,
            parent_by_id=parent_by_id,
            url_by_sha256=url_by_sha,
            preview_by_sha256=preview_by_sha,
            limit=sample,
            all_rows=all_rows,
            cid=cid,
            aid=aid,
            heading=heading,
            rule=rule,
        )
        all_traces.extend(traces)
        total_matching += matched
        any_truncated = any_truncated or truncated

    return InspectReport(
        snapshot_id=target_lock.snapshot_id,
        name=target_lock.content.name,
        verdict=target_lock.licensing.verdict.verdict.value,
        reason_codes=tuple(c.value for c in target_lock.licensing.verdict.reason_codes),
        lineage=tuple(nodes),
        deltas=tuple(deltas),
        column_profiles=column_profiles,
        parse_audits=tuple(parse_audits),
        bioaffinity_audits=tuple(bio_audits),
        traces=tuple(all_traces),
        total_matching_rows=total_matching,
        truncated=any_truncated,
        artifacts=tuple(artifacts),
        code_refs=resolve_code_refs(source_url=source_url),
        notices=notices,
    )


def _write_text_atomically(
    output: Path, data: bytes, source: random.SystemRandom
) -> None:
    parent = output.parent
    token = f"{source.getrandbits(_TEMP_BITS):016x}"
    temp_path = parent / f".provsnap-inspect-{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temp_path, flags, 0o644)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create temporary report file beside {str(output)!r} ({code})"
        raise UsageError(msg) from None
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(output)
        _sync_directory(parent)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise

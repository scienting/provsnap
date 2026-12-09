# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure lineage, transformation delta, audit, and diagram builders for `inspect`.

Builds transparent, verifiable reports showing how raw upstream data (such as
PubChem PUG-View JSON, PUG-REST CSV, and BioAssay tables) flows through each
derivation step into final Parquet record sets (ADR 0105).

This module lives in the pure core: it performs no disk or network I/O and
uses explicit ASCII string operations for cross-Python determinism.
"""

import math
import string
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from provsnap._core.canonical import JsonValue

__all__ = [
    "ArtifactSummary",
    "BioaffinityAuditSummary",
    "CodeRef",
    "ColumnProfile",
    "DiagramFormat",
    "HeadingAuditRow",
    "InspectReport",
    "LineageNode",
    "ParseAuditSummary",
    "RecordSetSummary",
    "RecordTrace",
    "TransformDelta",
    "audit_bioaffinity_rows",
    "audit_parsed_annotation_rows",
    "build_record_traces",
    "compute_transform_delta",
    "profile_columns",
    "render_ascii_flow",
    "render_markdown_report",
    "render_mermaid_flow",
    "report_to_json",
]

type DiagramFormat = Literal["ascii", "mermaid", "none"]
"""Supported diagram formats for `provsnap inspect`."""

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_ASCII_WS: Final = " \t\r\n"
_MAX_CELL_PREVIEW: Final = 120
_MAX_SAMPLE_VALUES: Final = 3

_RAW_ANNOTATION_KEYS: Final = (
    "anid",
    "heading",
    "source_name",
    "source_dsn",
    "is_pointer",
    "external_table_name",
    "value_text",
)
_TRANSFORMED_ANNOTATION_KEYS: Final = (
    "cid",
    "base_heading",
    "is_complete_variant",
    "has_complete_sibling",
    "endpoint",
    "parsed_value",
    "parsed_value_high",
    "parsed_unit",
    "parsed_relation",
    "temperature_c",
    "parsed_text",
    "item_count",
    "parser_rule",
    "smiles",
    "xlogp",
    "tpsa",
)
_RAW_BIOACTIVITY_KEYS: Final = (
    "aid",
    "version",
    "revision",
    "result_tag",
    "sid",
    "source_name",
    "assay_name",
    "assay_source_id",
    "activity_outcome",
    "result_values",
    "result_metadata",
)
_TRANSFORMED_BIOACTIVITY_KEYS: Final = (
    "record_origin",
    "cid",
    "activity_type",
    "activity_relation",
    "activity_value",
    "activity_unit",
    "activity_value_um",
    "p_activity",
    "target_accession",
    "target_name",
    "target_chembl_id",
    "target_resolution",
    "target_count",
    "pmid",
    "pdb_id",
    "is_chembl_duplicate",
    "smiles",
    "depositor_smiles",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetSummary:
    """Summary of one record set inside a snapshot."""

    name: str
    tier: str
    records: int
    columns: tuple[str, ...]
    transform_id: str | None
    transform_version: int | None
    transform_params: Mapping[str, JsonValue]
    derived_from: tuple[tuple[str, str], ...]
    licenses: tuple[tuple[str, int], ...]
    excluded_imprecise: int | None = None
    excluded_undated: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LineageNode:
    """One snapshot in the lineage DAG, ordered from root to target."""

    snapshot_id: str
    name: str
    version: str
    parents: tuple[str, ...]
    sources: tuple[str, ...]
    record_sets: tuple[RecordSetSummary, ...]
    verdict: str
    reason_codes: tuple[str, ...]
    retrieval_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class TransformDelta:
    """How one derivation step changed row counts and columns."""

    child_snapshot_id: str
    child_record_set: str
    parent_snapshot_id: str
    parent_record_sets: tuple[str, ...]
    transform_id: str
    transform_version: int
    transform_params: Mapping[str, JsonValue]
    input_rows: int
    output_rows: int
    row_delta: int
    columns_added: tuple[str, ...]
    columns_removed: tuple[str, ...]
    columns_kept: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ColumnProfile:
    """Completeness and sample values for one column of an inspected table."""

    name: str
    non_null: int
    null_count: int
    null_rate: float
    distinct_count: int
    sample_values: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class HeadingAuditRow:
    """Per-heading parsing hit rate for annotation audit tables."""

    heading: str
    total: int
    parsed: int
    unparsed: int
    parse_rate: float


@dataclass(frozen=True, slots=True, kw_only=True)
class ParseAuditSummary:
    """Parsing quality summary for `derived.pubchem_*annotations` tables."""

    record_set: str
    total_rows: int
    parsed_rows: int
    unparsed_rows: int
    pointer_rows: int
    parse_rate: float
    by_rule: tuple[tuple[str, int], ...]
    by_heading: tuple[HeadingAuditRow, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class BioaffinityAuditSummary:
    """Quantitative quality summary for `derived.pubchem_bioaffinity`."""

    record_set: str
    total_rows: int
    with_p_activity: int
    p_activity_min: float | None
    p_activity_median: float | None
    p_activity_max: float | None
    chembl_duplicates: int
    with_pmid: int
    with_pdb_id: int
    by_activity_type: tuple[tuple[str, int], ...]
    by_target_resolution: tuple[tuple[str, int], ...]
    by_source: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordTrace:
    """Side-by-side raw input vs transformed output for one record."""

    record_set: str
    record_id: str
    cid: str | None
    aid: str | None
    heading: str | None
    parser_rule: str | None
    license_id: str
    raw_artifact_sha256: str | None
    raw_url: str | None
    raw_fields: Mapping[str, JsonValue]
    transformed_fields: Mapping[str, JsonValue]
    raw_artifact_preview: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactSummary:
    """Summary of one upstream HTTP artifact recorded in the lineage."""

    url: str
    raw_sha256: str
    status: int | None
    size_bytes: int | None
    preview: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CodeRef:
    """Hyperlink to the exact Python source function and lines for a step."""

    label: str
    path: str
    start_line: int
    end_line: int
    url: str


@dataclass(frozen=True, slots=True, kw_only=True)
class InspectReport:
    """Complete lineage, transformation, audit, and trace report for a lock."""

    snapshot_id: str
    name: str
    verdict: str
    reason_codes: tuple[str, ...]
    lineage: tuple[LineageNode, ...]
    deltas: tuple[TransformDelta, ...]
    column_profiles: Mapping[str, tuple[ColumnProfile, ...]]
    parse_audits: tuple[ParseAuditSummary, ...]
    bioaffinity_audits: tuple[BioaffinityAuditSummary, ...]
    traces: tuple[RecordTrace, ...]
    total_matching_rows: int
    truncated: bool
    artifacts: tuple[ArtifactSummary, ...]
    code_refs: Mapping[str, CodeRef] = field(default_factory=dict)
    notices: tuple[str, ...] = ()


def _short_id(digest_str: str) -> str:
    if ":" in digest_str:
        prefix, rest = digest_str.split(":", 1)
        return f"{prefix}:{rest[:12]}"
    return digest_str[:12]


def _json_scalar(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list | tuple):
        return [_json_scalar(item) for item in value]
    return str(value)


def _preview_text(value: object, *, limit: int = _MAX_CELL_PREVIEW) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def profile_columns(
    rows: Sequence[Mapping[str, object]],
    column_names: Sequence[str],
) -> tuple[ColumnProfile, ...]:
    """Compute completeness, distinct count, and sample values per column.

    Args:
        rows: Materialized row dictionaries for one record set.
        column_names: Ordered column names to profile.

    Returns:
        Tuple of `ColumnProfile` entries in `column_names` order.
    """
    total = len(rows)
    profiles: list[ColumnProfile] = []
    for col in column_names:
        non_null = 0
        distinct: set[str] = set()
        samples: list[str] = []
        for row in rows:
            val = row.get(col)
            if val is None:
                continue
            non_null += 1
            full_key = str(val)
            if full_key not in distinct:
                distinct.add(full_key)
                if len(samples) < _MAX_SAMPLE_VALUES:
                    samples.append(_preview_text(val, limit=60))
        null_count = total - non_null
        null_rate = round(null_count / total, 4) if total > 0 else 0.0
        profiles.append(
            ColumnProfile(
                name=col,
                non_null=non_null,
                null_count=null_count,
                null_rate=null_rate,
                distinct_count=len(distinct),
                sample_values=tuple(samples),
            )
        )
    return tuple(profiles)


def compute_transform_delta(
    *,
    child_snapshot_id: str,
    child_rs: RecordSetSummary,
    parent_snapshot_id: str,
    parent_record_sets: Sequence[RecordSetSummary],
) -> TransformDelta | None:
    """Compute row-count and column deltas between parent and derived record sets."""
    if child_rs.transform_id is None or child_rs.transform_version is None:
        return None
    parent_cols: list[str] = []
    seen_parent_cols: set[str] = set()
    input_rows = 0
    parent_names: list[str] = []
    for prs in parent_record_sets:
        parent_names.append(prs.name)
        input_rows += prs.records
        for col in prs.columns:
            if col not in seen_parent_cols:
                seen_parent_cols.add(col)
                parent_cols.append(col)
    child_set = set(child_rs.columns)
    added = tuple(c for c in child_rs.columns if c not in seen_parent_cols)
    removed = tuple(c for c in parent_cols if c not in child_set)
    kept = tuple(c for c in child_rs.columns if c in seen_parent_cols)
    return TransformDelta(
        child_snapshot_id=child_snapshot_id,
        child_record_set=child_rs.name,
        parent_snapshot_id=parent_snapshot_id,
        parent_record_sets=tuple(parent_names),
        transform_id=child_rs.transform_id,
        transform_version=child_rs.transform_version,
        transform_params=child_rs.transform_params,
        input_rows=input_rows,
        output_rows=child_rs.records,
        row_delta=child_rs.records - input_rows,
        columns_added=added,
        columns_removed=removed,
        columns_kept=kept,
    )


def audit_parsed_annotation_rows(
    record_set: str, rows: Sequence[Mapping[str, object]]
) -> ParseAuditSummary:
    """Summarize parsing hit rates by rule and heading."""
    total = len(rows)
    rule_counts: Counter[str] = Counter()
    heading_totals: Counter[str] = Counter()
    heading_parsed: Counter[str] = Counter()
    unparsed = 0
    pointers = 0
    for row in rows:
        rule = str(row.get("parser_rule") or "unparsed")
        heading = str(row.get("heading") or "")
        rule_counts[rule] += 1
        heading_totals[heading] += 1
        if rule == "unparsed":
            unparsed += 1
        else:
            heading_parsed[heading] += 1
        if rule == "pointer.external_table":
            pointers += 1
    parsed = total - unparsed
    by_heading = tuple(
        HeadingAuditRow(
            heading=h,
            total=cnt,
            parsed=heading_parsed[h],
            unparsed=cnt - heading_parsed[h],
            parse_rate=round(heading_parsed[h] / cnt, 4) if cnt > 0 else 0.0,
        )
        for h, cnt in sorted(
            heading_totals.items(), key=lambda pair: (-pair[1], pair[0])
        )
    )
    return ParseAuditSummary(
        record_set=record_set,
        total_rows=total,
        parsed_rows=parsed,
        unparsed_rows=unparsed,
        pointer_rows=pointers,
        parse_rate=round(parsed / total, 4) if total > 0 else 0.0,
        by_rule=tuple(
            sorted(rule_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ),
        by_heading=by_heading,
    )


def audit_bioaffinity_rows(
    record_set: str, rows: Sequence[Mapping[str, object]]
) -> BioaffinityAuditSummary:
    """Summarize quantitative potency, target resolution, and source coverage."""
    total = len(rows)
    p_vals: list[float] = []
    chembl_dups = 0
    with_pmid = 0
    with_pdb = 0
    type_counts: Counter[str] = Counter()
    res_counts: Counter[str] = Counter()
    src_counts: Counter[str] = Counter()
    for row in rows:
        p_raw = row.get("p_activity")
        if isinstance(p_raw, int | float) and math.isfinite(float(p_raw)):
            p_vals.append(float(p_raw))
        if row.get("is_chembl_duplicate") is True:
            chembl_dups += 1
        if row.get("pmid") is not None:
            with_pmid += 1
        if row.get("pdb_id") is not None:
            with_pdb += 1
        type_counts[str(row.get("activity_type") or "unspecified")] += 1
        res_counts[str(row.get("target_resolution") or "unknown")] += 1
        src_counts[str(row.get("source_name") or "unknown")] += 1
    p_vals.sort()
    p_min = round(p_vals[0], 4) if p_vals else None
    p_max = round(p_vals[-1], 4) if p_vals else None
    p_med: float | None = None
    if p_vals:
        mid = len(p_vals) // 2
        if len(p_vals) % 2 == 1:
            p_med = round(p_vals[mid], 4)
        else:
            p_med = round((p_vals[mid - 1] + p_vals[mid]) / 2.0, 4)
    return BioaffinityAuditSummary(
        record_set=record_set,
        total_rows=total,
        with_p_activity=len(p_vals),
        p_activity_min=p_min,
        p_activity_median=p_med,
        p_activity_max=p_max,
        chembl_duplicates=chembl_dups,
        with_pmid=with_pmid,
        with_pdb_id=with_pdb,
        by_activity_type=tuple(
            sorted(type_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ),
        by_target_resolution=tuple(
            sorted(res_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ),
        by_source=tuple(
            sorted(src_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ),
    )


def _row_matches_filters(
    row: Mapping[str, object],
    *,
    cid: str | None,
    aid: str | None,
    heading: str | None,
    rule: str | None,
) -> bool:
    if cid is not None and str(row.get("cid") or "") != cid:
        return False
    if aid is not None and str(row.get("aid") or "") != aid:
        return False
    if heading is not None:
        row_h = str(row.get("heading") or "")
        base_h = str(row.get("base_heading") or "")
        if heading not in (row_h, base_h):
            return False
    return not (rule is not None and str(row.get("parser_rule") or "") != rule)


def _pick_fields(
    row: Mapping[str, object], keys: Sequence[str]
) -> dict[str, JsonValue]:
    return {k: _json_scalar(row[k]) for k in keys if k in row and row[k] is not None}


def _extract_raw_and_transformed(
    record_set: str,
    row: Mapping[str, object],
    parent_by_id: Mapping[str, Mapping[str, object]],
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], str | None]:
    if record_set in {
        "derived.pubchem_parsed_annotations",
        "derived.pubchem_compound_annotations",
    }:
        ann_id = str(row.get("annotation_id") or "")
        parent_row = parent_by_id.get(ann_id)
        raw_src = parent_row if parent_row is not None else row
        raw_fields = _pick_fields(raw_src, _RAW_ANNOTATION_KEYS)
        tx_fields = _pick_fields(row, _TRANSFORMED_ANNOTATION_KEYS)
        art = raw_src.get("_artifact")
        return raw_fields, tx_fields, None if art is None else str(art)

    if record_set in {"derived.pubchem_bioaffinity", "derived.chembl_pubchem_dedup"}:
        bio_id = str(row.get("bioactivity_id") or "")
        parent_row = parent_by_id.get(bio_id)
        raw_src = parent_row if parent_row is not None else row
        raw_fields = _pick_fields(raw_src, _RAW_BIOACTIVITY_KEYS)
        tx_fields = _pick_fields(row, _TRANSFORMED_BIOACTIVITY_KEYS)
        art = raw_src.get("_artifact")
        return raw_fields, tx_fields, None if art is None else str(art)

    raw_fields = {
        k: _json_scalar(v)
        for k, v in row.items()
        if not k.startswith("_") and v is not None
    }
    art = row.get("_artifact")
    return raw_fields, {}, None if art is None else str(art)


def build_record_traces(  # noqa: PLR0913 - explicit trace filters
    record_set: str,
    rows: Sequence[Mapping[str, object]],
    *,
    parent_by_id: Mapping[str, Mapping[str, object]],
    url_by_sha256: Mapping[str, str],
    preview_by_sha256: Mapping[str, str],
    limit: int = 5,
    all_rows: bool = False,
    cid: str | None = None,
    aid: str | None = None,
    heading: str | None = None,
    rule: str | None = None,
) -> tuple[tuple[RecordTrace, ...], int, bool]:
    """Build side-by-side raw-vs-transformed traces for matching rows."""
    matched = [
        row
        for row in rows
        if _row_matches_filters(row, cid=cid, aid=aid, heading=heading, rule=rule)
    ]
    total_matched = len(matched)
    selected = matched if all_rows else matched[: max(limit, 0)]
    truncated = len(selected) < total_matched
    traces: list[RecordTrace] = []
    for row in selected:
        raw_fields, tx_fields, art_sha = _extract_raw_and_transformed(
            record_set, row, parent_by_id
        )
        raw_url = None if art_sha is None else url_by_sha256.get(art_sha)
        raw_prev = None if art_sha is None else preview_by_sha256.get(art_sha)
        traces.append(
            RecordTrace(
                record_set=record_set,
                record_id=str(row.get("_id") or ""),
                cid=None if row.get("cid") is None else str(row["cid"]),
                aid=None if row.get("aid") is None else str(row["aid"]),
                heading=None if row.get("heading") is None else str(row["heading"]),
                parser_rule=(
                    None if row.get("parser_rule") is None else str(row["parser_rule"])
                ),
                license_id=str(row.get("_license") or ""),
                raw_artifact_sha256=art_sha,
                raw_url=raw_url,
                raw_fields=raw_fields,
                transformed_fields=tx_fields,
                raw_artifact_preview=raw_prev,
            )
        )
    return tuple(traces), total_matched, truncated


def render_ascii_flow(report: InspectReport) -> list[str]:
    """Render an ASCII data-flow diagram showing lineage and transformations."""
    lines: list[str] = ["DATA FLOW"]
    for idx, node in enumerate(report.lineage):
        prefix = "  " if idx == 0 else "  |-> "
        src_part = f" sources=[{', '.join(node.sources)}]" if node.sources else ""
        ret_part = (
            f" ({node.retrieval_count} HTTP retrievals)"
            if node.retrieval_count > 0
            else ""
        )
        lines.append(
            f"{prefix}[{_short_id(node.snapshot_id)}] {node.name} "
            f"(verdict={node.verdict}){src_part}{ret_part}"
        )
        for rs in node.record_sets:
            tx = (
                f" <-- {rs.transform_id} v{rs.transform_version}"
                if rs.transform_id is not None
                else " (raw)"
            )
            lines.append(
                f"      * {rs.name}: {rs.records} rows, {len(rs.columns)} cols"
                f" [{rs.tier}]{tx}"
            )
    if report.deltas:
        lines.append("TRANSFORMATION DELTAS")
        for delta in report.deltas:
            sign = "+" if delta.row_delta >= 0 else ""
            lines.append(
                f"  {', '.join(delta.parent_record_sets)} ({delta.input_rows} rows)"
                f" --[{delta.transform_id} v{delta.transform_version}]--> "
                f"{delta.child_record_set} ({delta.output_rows} rows,"
                f" {sign}{delta.row_delta}, +{len(delta.columns_added)} cols,"
                f" -{len(delta.columns_removed)} cols)"
            )
    return lines


def _mermaid_label(text: str) -> str:
    return text.replace('"', "'")


def render_mermaid_flow(report: InspectReport) -> str:
    """Render a Mermaid `flowchart LR` diagram of snapshot lineage and transforms."""
    lines = ["flowchart LR"]
    node_ids: dict[tuple[str, str], str] = {}
    counter = 0

    for node in report.lineage:
        if node.sources:
            counter += 1
            src_id = f"src_{counter}"
            label = _mermaid_label(
                f"Upstream: {', '.join(node.sources)} ({node.retrieval_count} blobs)"
            )
            lines.append(f'    {src_id}["{label}"]')
        else:
            src_id = ""
        for rs in node.record_sets:
            counter += 1
            rid = f"rs_{counter}"
            node_ids[(node.snapshot_id, rs.name)] = rid
            label = _mermaid_label(
                f"{rs.name} ({rs.records} rows, {len(rs.columns)} cols)"
            )
            lines.append(f'    {rid}["{label}"]')
            if src_id and not node.parents:
                lines.append(f"    {src_id} --> {rid}")

    for idx, delta in enumerate(report.deltas, start=1):
        tx_id = f"tx_{idx}"
        tx_label = _mermaid_label(f"{delta.transform_id} v{delta.transform_version}")
        lines.append(f'    {tx_id}["{tx_label}"]')
        for parent_rs in delta.parent_record_sets:
            pid = node_ids.get((delta.parent_snapshot_id, parent_rs))
            if pid is not None:
                lines.append(f"    {pid} --> {tx_id}")
        cid = node_ids.get((delta.child_snapshot_id, delta.child_record_set))
        if cid is not None:
            lines.append(f"    {tx_id} --> {cid}")
    return "\n".join(lines)


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _md_deltas_section(deltas: Sequence[TransformDelta]) -> list[str]:
    if not deltas:
        return []
    out = [
        "## Transformation Deltas",
        "",
        (
            "| Input Record Sets | Transform | Output Record Set |"
            " Rows (In -> Out) | Columns Added |"
        ),
        "| --- | --- | --- | --- | --- |",
    ]
    for d in deltas:
        added = ", ".join(d.columns_added[:8])
        if len(d.columns_added) > 8:  # noqa: PLR2004 - summary cap
            added += f", ... (+{len(d.columns_added) - 8})"
        out.append(
            f"| `{', '.join(d.parent_record_sets)}` |"
            f" `{d.transform_id}` v{d.transform_version} |"
            f" `{d.child_record_set}` | {d.input_rows} -> {d.output_rows} |"
            f" {_md_escape(added or 'none')} |"
        )
    out.append("")
    return out


def _md_audits_section(report: InspectReport) -> list[str]:
    out: list[str] = []
    for pa_audit in report.parse_audits:
        out.extend(
            [
                f"## Annotation Parsing Audit (`{pa_audit.record_set}`)",
                "",
                (
                    f"- Parsed: **{pa_audit.parsed_rows}/{pa_audit.total_rows}**"
                    f" ({pa_audit.parse_rate * 100:.1f}%), unparsed:"
                    f" {pa_audit.unparsed_rows}, pointers: {pa_audit.pointer_rows}"
                ),
                "",
                "| Heading | Total | Parsed | Unparsed | Hit Rate |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        out.extend(
            f"| {_md_escape(row.heading)} | {row.total} | {row.parsed} |"
            f" {row.unparsed} | {row.parse_rate * 100:.1f}% |"
            for row in pa_audit.by_heading
        )
        out.append("")
    for ba_audit in report.bioaffinity_audits:
        out.extend(
            [
                f"## Binding-Affinity Audit (`{ba_audit.record_set}`)",
                "",
                (
                    f"- Rows: **{ba_audit.total_rows}**, with `p_activity`:"
                    f" **{ba_audit.with_p_activity}**"
                    f" (min={ba_audit.p_activity_min},"
                    f" median={ba_audit.p_activity_median},"
                    f" max={ba_audit.p_activity_max})"
                ),
                (
                    f"- With `pmid`: {ba_audit.with_pmid}, with `pdb_id`:"
                    f" {ba_audit.with_pdb_id}, ChEMBL duplicates:"
                    f" {ba_audit.chembl_duplicates}"
                ),
                "",
                "| Target Resolution | Rows |",
                "| --- | ---: |",
            ]
        )
        out.extend(f"| `{res}` | {cnt} |" for res, cnt in ba_audit.by_target_resolution)
        out.append("")
    return out


def _md_traces_section(traces: Sequence[RecordTrace]) -> list[str]:
    if not traces:
        return []
    out = ["## Before-and-After Record Traces", ""]
    for trace in traces:
        out.append(f"### `{trace.record_id}` (`{trace.license_id}`)")
        out.append("")
        if trace.raw_url is not None:
            out.append(f"- **Upstream URL:** `{trace.raw_url}`")
        if trace.raw_artifact_sha256 is not None:
            out.append(f"- **Raw Artifact:** `{trace.raw_artifact_sha256}`")
        out.append(f"- **Raw fields:** `{trace.raw_fields}`")
        if trace.transformed_fields:
            out.append(f"- **Transformed fields:** `{trace.transformed_fields}`")
        if trace.raw_artifact_preview is not None:
            out.append(f"- **Raw payload preview:** `{trace.raw_artifact_preview}`")
        out.append("")
    return out


def _md_artifacts_section(artifacts: Sequence[ArtifactSummary]) -> list[str]:
    if not artifacts:
        return []
    out = [
        "## Upstream HTTP Artifacts",
        "",
        "| URL | SHA-256 | Status | Bytes |",
        "| --- | --- | ---: | ---: |",
    ]
    out.extend(
        f"| `{_md_escape(art.url)}` | `{_short_id(art.raw_sha256)}` |"
        f" {art.status if art.status is not None else '-'} |"
        f" {art.size_bytes if art.size_bytes is not None else '-'} |"
        for art in artifacts
    )
    out.append("")
    return out


def render_markdown_report(report: InspectReport) -> str:
    """Render a full Markdown audit report with Mermaid diagram and traces."""
    out: list[str] = [
        f"# Provsnap Inspection Report: `{report.name}`",
        "",
        f"- **Snapshot ID:** `{report.snapshot_id}`",
        f"- **Verdict:** `{report.verdict}`",
        f"- **Lineage depth:** {len(report.lineage)} snapshot(s)",
        (
            f"- **Matching rows inspected:** {len(report.traces)} of"
            f" {report.total_matching_rows}"
        ),
        "",
        "## Data Flow Diagram",
        "",
        "```mermaid",
        render_mermaid_flow(report),
        "```",
        "",
    ]
    out.extend(_md_deltas_section(report.deltas))
    out.extend(_md_audits_section(report))
    out.extend(_md_traces_section(report.traces))
    out.extend(_md_artifacts_section(report.artifacts))
    return "\n".join(out)


def report_to_json(report: InspectReport) -> JsonValue:
    """Serialize an `InspectReport` into a JSON-compatible dictionary."""
    return {
        "snapshot_id": report.snapshot_id,
        "name": report.name,
        "verdict": report.verdict,
        "reason_codes": list[JsonValue](report.reason_codes),
        "total_matching_rows": report.total_matching_rows,
        "truncated": report.truncated,
        "mermaid": render_mermaid_flow(report),
        "lineage": [
            {
                "snapshot_id": n.snapshot_id,
                "name": n.name,
                "version": n.version,
                "parents": list[JsonValue](n.parents),
                "sources": list[JsonValue](n.sources),
                "verdict": n.verdict,
                "reason_codes": list[JsonValue](n.reason_codes),
                "retrieval_count": n.retrieval_count,
                "record_sets": [
                    {
                        "name": rs.name,
                        "tier": rs.tier,
                        "records": rs.records,
                        "columns": list[JsonValue](rs.columns),
                        "transform_id": rs.transform_id,
                        "transform_version": rs.transform_version,
                        "transform_params": dict[str, JsonValue](rs.transform_params),
                        "licenses": dict[str, JsonValue](rs.licenses),
                    }
                    for rs in n.record_sets
                ],
            }
            for n in report.lineage
        ],
        "deltas": [
            {
                "child_snapshot_id": d.child_snapshot_id,
                "child_record_set": d.child_record_set,
                "parent_snapshot_id": d.parent_snapshot_id,
                "parent_record_sets": list[JsonValue](d.parent_record_sets),
                "transform_id": d.transform_id,
                "transform_version": d.transform_version,
                "transform_params": dict[str, JsonValue](d.transform_params),
                "input_rows": d.input_rows,
                "output_rows": d.output_rows,
                "row_delta": d.row_delta,
                "columns_added": list[JsonValue](d.columns_added),
                "columns_removed": list[JsonValue](d.columns_removed),
                "columns_kept": list[JsonValue](d.columns_kept),
            }
            for d in report.deltas
        ],
        "column_profiles": {
            rs_name: [
                {
                    "name": p.name,
                    "non_null": p.non_null,
                    "null_count": p.null_count,
                    "null_rate": p.null_rate,
                    "distinct_count": p.distinct_count,
                    "sample_values": list[JsonValue](p.sample_values),
                }
                for p in profs
            ]
            for rs_name, profs in sorted(report.column_profiles.items())
        },
        "parse_audits": [
            {
                "record_set": pa_a.record_set,
                "total_rows": pa_a.total_rows,
                "parsed_rows": pa_a.parsed_rows,
                "unparsed_rows": pa_a.unparsed_rows,
                "pointer_rows": pa_a.pointer_rows,
                "parse_rate": pa_a.parse_rate,
                "by_rule": dict[str, JsonValue](pa_a.by_rule),
                "by_heading": [
                    {
                        "heading": h.heading,
                        "total": h.total,
                        "parsed": h.parsed,
                        "unparsed": h.unparsed,
                        "parse_rate": h.parse_rate,
                    }
                    for h in pa_a.by_heading
                ],
            }
            for pa_a in report.parse_audits
        ],
        "bioaffinity_audits": [
            {
                "record_set": ba_a.record_set,
                "total_rows": ba_a.total_rows,
                "with_p_activity": ba_a.with_p_activity,
                "p_activity_min": ba_a.p_activity_min,
                "p_activity_median": ba_a.p_activity_median,
                "p_activity_max": ba_a.p_activity_max,
                "chembl_duplicates": ba_a.chembl_duplicates,
                "with_pmid": ba_a.with_pmid,
                "with_pdb_id": ba_a.with_pdb_id,
                "by_activity_type": dict[str, JsonValue](ba_a.by_activity_type),
                "by_target_resolution": dict[str, JsonValue](ba_a.by_target_resolution),
                "by_source": dict[str, JsonValue](ba_a.by_source),
            }
            for ba_a in report.bioaffinity_audits
        ],
        "traces": [
            {
                "record_set": t.record_set,
                "record_id": t.record_id,
                "cid": t.cid,
                "aid": t.aid,
                "heading": t.heading,
                "parser_rule": t.parser_rule,
                "license": t.license_id,
                "raw_artifact_sha256": t.raw_artifact_sha256,
                "raw_url": t.raw_url,
                "raw_fields": dict[str, JsonValue](t.raw_fields),
                "transformed_fields": dict[str, JsonValue](t.transformed_fields),
                "raw_artifact_preview": t.raw_artifact_preview,
            }
            for t in report.traces
        ],
        "artifacts": [
            {
                "url": a.url,
                "raw_sha256": a.raw_sha256,
                "status": a.status,
                "size_bytes": a.size_bytes,
                "preview": a.preview,
            }
            for a in report.artifacts
        ],
        "code_refs": {
            key: {
                "label": ref.label,
                "path": ref.path,
                "start_line": ref.start_line,
                "end_line": ref.end_line,
                "url": ref.url,
            }
            for key, ref in sorted(report.code_refs.items())
        },
    }

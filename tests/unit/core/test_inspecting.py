# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for pure snapshot inspection, audits, and flow diagram renderers."""

from provsnap._core.inspecting import (
    ArtifactSummary,
    CodeRef,
    InspectReport,
    LineageNode,
    RecordSetSummary,
    audit_bioaffinity_rows,
    audit_parsed_annotation_rows,
    build_record_traces,
    compute_transform_delta,
    profile_columns,
    render_ascii_flow,
    render_markdown_report,
    render_mermaid_flow,
    report_to_json,
)
from provsnap._core.inspecting_html import render_html_report, render_svg_flow


def test_profile_columns_and_transform_delta() -> None:
    """Column profiling and transform deltas report null rates and schema changes."""
    rows = [
        {"_id": "a", "val": 1.0, "note": "x" * 70 + "1"},
        {"_id": "b", "val": None, "note": "x" * 70 + "2"},
    ]
    profiles = profile_columns(rows, ("_id", "val", "note"))
    assert profiles[0].null_count == 0
    assert profiles[1].null_rate == 0.5
    assert profiles[2].distinct_count == 2
    assert profiles[2].sample_values[0].endswith("...")
    assert profile_columns([], ("_id",))[0].null_rate == 0.0

    parent_rs = RecordSetSummary(
        name="pubchem.annotations",
        tier="forward",
        records=10,
        columns=("_id", "anid", "heading", "value_text"),
        transform_id=None,
        transform_version=None,
        transform_params={},
        derived_from=(),
        licenses=(("CC-BY-4.0", 10),),
    )
    child_rs = RecordSetSummary(
        name="derived.pubchem_parsed_annotations",
        tier="forward",
        records=10,
        columns=(
            "_id",
            "anid",
            "heading",
            "value_text",
            "parsed_value",
            "parsed_unit",
            "c1",
            "c2",
            "c3",
            "c4",
            "c5",
            "c6",
            "c7",
            "c8",
        ),
        transform_id="provsnap.pubchem_parse_annotations",
        transform_version=2,
        transform_params={},
        derived_from=(("record_set", "sha256:aaa"),),
        licenses=(("CC-BY-4.0", 10),),
    )
    assert (
        compute_transform_delta(
            child_snapshot_id="sha256:111",
            child_rs=parent_rs,
            parent_snapshot_id="sha256:000",
            parent_record_sets=(),
        )
        is None
    )
    delta = compute_transform_delta(
        child_snapshot_id="sha256:222",
        child_rs=child_rs,
        parent_snapshot_id="sha256:111",
        parent_record_sets=[parent_rs],
    )
    assert delta is not None
    assert delta.row_delta == 0
    assert "parsed_value" in delta.columns_added
    assert delta.columns_removed == ()


def test_audits_traces_and_diagram_renderers() -> None:
    """Annotation/affinity audits, traces, ASCII, Mermaid, Markdown, and JSON work."""
    ann_rows = [
        {
            "_id": "derived.pubchem_compound_annotation:2244:10:Compound:LogP",
            "annotation_id": "pubchem.annotation:10:Compound:LogP",
            "cid": "2244",
            "heading": "LogP",
            "base_heading": "LogP",
            "parser_rule": "logp.numeric",
            "parsed_value": 1.19,
            "_license": "CC-BY-4.0",
        },
        {
            "_id": "derived.pubchem_compound_annotation:2244:11:Compound:Drugs",
            "annotation_id": "pubchem.annotation:11:Compound:Drugs",
            "cid": "2244",
            "heading": "Drugs",
            "base_heading": "Drugs",
            "parser_rule": "unparsed",
            "parsed_value": None,
            "_license": "CC-BY-4.0",
        },
        {
            "_id": "derived.pubchem_compound_annotation:2244:12:Compound:Ecotox",
            "annotation_id": "pubchem.annotation:12:Compound:Ecotox",
            "cid": "2244",
            "heading": "Ecotox",
            "base_heading": "Ecotox",
            "parser_rule": "pointer.external_table",
            "parsed_value": 5.0,
            "_license": "CC-BY-4.0",
        },
    ]
    pa_audit = audit_parsed_annotation_rows(
        "derived.pubchem_compound_annotations", ann_rows
    )
    assert pa_audit.parsed_rows == 2
    assert pa_audit.unparsed_rows == 1
    assert pa_audit.pointer_rows == 1

    bio_rows = [
        {
            "_id": "derived.pubchem_bioaffinity:csv:100:1.1:1:2244",
            "bioactivity_id": "pubchem.bioactivity:100:1.1:1",
            "aid": "100",
            "cid": "2244",
            "source_name": "BindingDB",
            "activity_type": "Ki",
            "p_activity": 8.0,
            "target_resolution": "row_override",
            "is_chembl_duplicate": False,
            "pmid": "12345",
            "pdb_id": "10GS",
            "_license": "CC-BY-3.0",
        },
        {
            "_id": "derived.pubchem_bioaffinity:csv:200:1.1:1:2244",
            "bioactivity_id": "pubchem.bioactivity:200:1.1:1",
            "aid": "200",
            "cid": "2244",
            "source_name": "ChEMBL",
            "activity_type": "IC50",
            "p_activity": 6.0,
            "target_resolution": "assay_single_target",
            "is_chembl_duplicate": True,
            "pmid": None,
            "pdb_id": None,
            "_license": "CC-BY-SA-3.0",
        },
    ]
    ba_audit = audit_bioaffinity_rows("derived.pubchem_bioaffinity", bio_rows)
    assert ba_audit.with_p_activity == 2
    assert ba_audit.p_activity_median == 7.0
    assert ba_audit.chembl_duplicates == 1
    assert ba_audit.with_pmid == 1
    assert ba_audit.with_pdb_id == 1

    # Odd count median check
    ba_odd = audit_bioaffinity_rows("derived.pubchem_bioaffinity", bio_rows[:1])
    assert ba_odd.p_activity_median == 8.0

    parent_by_id = {
        "pubchem.annotation:10:Compound:LogP": {
            "_id": "pubchem.annotation:10:Compound:LogP",
            "anid": 10,
            "heading": "LogP",
            "value_text": '[{"Number":[1.19]}]',
            "_artifact": "sha256:aaaa111122223333",
        },
        "pubchem.bioactivity:100:1.1:1": {
            "_id": "pubchem.bioactivity:100:1.1:1",
            "aid": "100",
            "result_values": '{"Ki":"10"}',
            "_artifact": "sha256:bbbb111122223333",
        },
    }
    ann_traces, matched, truncated = build_record_traces(
        "derived.pubchem_compound_annotations",
        ann_rows,
        parent_by_id=parent_by_id,
        url_by_sha256={"sha256:aaaa111122223333": "https://pubchem.example/logp"},
        preview_by_sha256={"sha256:aaaa111122223333": '{"Annotations": ...}'},
        limit=1,
        all_rows=False,
        cid="2244",
    )
    assert matched == 3
    assert truncated is True
    assert len(ann_traces) == 1
    assert ann_traces[0].raw_url == "https://pubchem.example/logp"
    assert ann_traces[0].raw_artifact_preview == '{"Annotations": ...}'

    # Filter by rule=unparsed and bioactivity trace + raw fallback trace
    unparsed_traces, u_matched, _ = build_record_traces(
        "derived.pubchem_compound_annotations",
        ann_rows,
        parent_by_id=parent_by_id,
        url_by_sha256={},
        preview_by_sha256={},
        rule="unparsed",
        heading="Drugs",
        all_rows=True,
    )
    assert u_matched == 1
    assert unparsed_traces[0].parser_rule == "unparsed"

    bio_traces, _, _ = build_record_traces(
        "derived.pubchem_bioaffinity",
        bio_rows,
        parent_by_id=parent_by_id,
        url_by_sha256={},
        preview_by_sha256={},
        aid="100",
    )
    assert len(bio_traces) == 1
    assert bio_traces[0].raw_fields["aid"] == "100"
    assert bio_traces[0].transformed_fields["p_activity"] == 8.0

    raw_traces, _, _ = build_record_traces(
        "pubchem.compounds",
        [{"_id": "pubchem.compound:2244", "cid": "2244", "x": float("nan"), "y": [1]}],
        parent_by_id={},
        url_by_sha256={},
        preview_by_sha256={},
    )
    assert raw_traces[0].raw_fields["y"] == [1]

    rs_raw = RecordSetSummary(
        name="pubchem.annotations",
        tier="forward",
        records=3,
        columns=("_id", "value_text"),
        transform_id=None,
        transform_version=None,
        transform_params={},
        derived_from=(),
        licenses=(("CC-BY-4.0", 3),),
    )
    rs_der = RecordSetSummary(
        name="derived.pubchem_compound_annotations",
        tier="forward",
        records=3,
        columns=("_id", "value_text", "parsed_value"),
        transform_id="provsnap.pubchem_compound_annotations",
        transform_version=1,
        transform_params={},
        derived_from=(("record_set", "sha256:abc"),),
        licenses=(("CC-BY-4.0", 3),),
    )
    delta = compute_transform_delta(
        child_snapshot_id="sha256:child000000000",
        child_rs=rs_der,
        parent_snapshot_id="sha256:root0000000000",
        parent_record_sets=[rs_raw],
    )
    assert delta is not None
    report = InspectReport(
        snapshot_id="sha256:child000000000",
        name="demo",
        verdict="ok",
        reason_codes=(),
        lineage=(
            LineageNode(
                snapshot_id="sha256:root0000000000",
                name="demo",
                version="1",
                parents=(),
                sources=("pubchem",),
                record_sets=(rs_raw,),
                verdict="ok",
                reason_codes=(),
                retrieval_count=2,
            ),
            LineageNode(
                snapshot_id="sha256:child000000000",
                name="demo",
                version="1",
                parents=("sha256:root0000000000",),
                sources=(),
                record_sets=(rs_der,),
                verdict="ok",
                reason_codes=(),
                retrieval_count=0,
            ),
        ),
        deltas=(delta,),
        column_profiles={
            "derived.pubchem_compound_annotations": profile_columns(
                ann_rows, ("_id", "heading")
            )
        },
        parse_audits=(pa_audit,),
        bioaffinity_audits=(ba_audit,),
        traces=ann_traces,
        total_matching_rows=3,
        truncated=True,
        artifacts=(
            ArtifactSummary(
                url="https://pubchem.example/logp",
                raw_sha256="sha256:aaaa111122223333",
                status=200,
                size_bytes=512,
                preview='{"Annotations": ...}',
            ),
        ),
        code_refs={
            "tx:provsnap.pubchem_compound_annotations": CodeRef(
                label="build_compound_annotation_rows",
                path="src/provsnap/_core/pubchem_analysis.py",
                start_line=834,
                end_line=958,
                url="https://github.com/scienting/provsnap/blob/main/src/provsnap/_core/pubchem_analysis.py#L834-L958",
            ),
            "rule:logp": CodeRef(
                label="_parse_logp",
                path="src/provsnap/_core/pubchem_parsers.py",
                start_line=803,
                end_line=830,
                url="https://github.com/scienting/provsnap/blob/main/src/provsnap/_core/pubchem_parsers.py#L803-L830",
            ),
            "rule:unparsed": CodeRef(
                label="parse_annotation_value",
                path="src/provsnap/_core/pubchem_parsers.py",
                start_line=714,
                end_line=763,
                url="https://github.com/scienting/provsnap/blob/main/src/provsnap/_core/pubchem_parsers.py#L714-L763",
            ),
        },
    )
    _assert_all_renderers(report)


def _assert_all_renderers(report: InspectReport) -> None:
    ascii_out = "\n".join(render_ascii_flow(report))
    assert "DATA FLOW" in ascii_out
    assert "TRANSFORMATION DELTAS" in ascii_out
    mermaid_out = render_mermaid_flow(report)
    assert mermaid_out.startswith("flowchart LR")
    assert "provsnap.pubchem_compound_annotations v1" in mermaid_out
    md_out = render_markdown_report(report)
    assert "```mermaid" in md_out
    assert "Annotation Parsing Audit" in md_out
    assert "Binding-Affinity Audit" in md_out
    assert "Before-and-After Record Traces" in md_out
    js = report_to_json(report)
    assert isinstance(js, dict)
    assert js["snapshot_id"] == "sha256:child000000000"

    svg_out = render_svg_flow(report)
    assert svg_out.startswith("<svg ")
    assert "pubchem.annotations" in svg_out
    assert "derived.pubchem_compound_annotations" in svg_out
    assert 'marker-end="url(#arr)"' in svg_out

    html_out = render_html_report(report)
    assert html_out.startswith("<!DOCTYPE html>")
    assert "<svg " in html_out
    assert "Annotation Parsing Audit" in html_out
    assert "Binding-Affinity Audit" in html_out
    assert "Upstream HTTP Artifacts" in html_out
    assert 'id="provsnap-report-data"' in html_out
    assert 'id="trace-search"' in html_out
    assert "#L834-L958" in html_out
    assert "#L803-L830" in html_out
    assert "#L714-L763" in html_out


def test_render_html_report_escapes_xss_and_handles_empty_sections() -> None:
    """HTML renderer escapes upstream markup and renders minimal/blocked reports."""
    long_rs = RecordSetSummary(
        name="very_long_record_set_name_exceeding_thirty_chars",
        tier="forward",
        records=1,
        columns=("_id",),
        transform_id=None,
        transform_version=None,
        transform_params={},
        derived_from=(),
        licenses=(("CC0-1.0", 1),),
    )
    traces, _, _ = build_record_traces(
        long_rs.name,
        [{"_id": "row:1", "text": "</script><img src=x onerror=alert(1)>"}],
        parent_by_id={},
        url_by_sha256={},
        preview_by_sha256={},
    )
    blocked = InspectReport(
        snapshot_id="sha256:blocked00000000",
        name="<script>alert(1)</script>",
        verdict="blocked",
        reason_codes=("RESTRICTED",),
        lineage=(
            LineageNode(
                snapshot_id="sha256:blocked00000000",
                name="blocked",
                version="1",
                parents=(),
                sources=("pubchem",),
                record_sets=(long_rs,),
                verdict="blocked",
                reason_codes=("RESTRICTED",),
                retrieval_count=1,
            ),
        ),
        deltas=(),
        column_profiles={},
        parse_audits=(),
        bioaffinity_audits=(),
        traces=traces,
        total_matching_rows=1,
        truncated=False,
        artifacts=(),
    )
    html_blocked = render_html_report(blocked)
    assert "<script>alert(1)</script>" not in html_blocked
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_blocked
    assert "</script><img" not in html_blocked
    assert "<\\/script><img" in html_blocked
    assert 'class="badge bad"' in html_blocked
    assert "Root snapshot (no derivations applied)." in html_blocked
    assert "No PubChem parsing or binding-affinity audit tables" in html_blocked
    assert "No HTTP artifacts recorded." in html_blocked
    assert "..." in html_blocked

    # Binding-affinity summary card, unused sibling in SVG, and byte/license formats.
    unused_rs = RecordSetSummary(
        name="pubchem.unused_sibling",
        tier="forward",
        records=2,
        columns=("_id",),
        transform_id=None,
        transform_version=None,
        transform_params={},
        derived_from=(),
        licenses=(("LicenseRef-provsnap-unverified", 2),),
    )
    used_rs = RecordSetSummary(
        name="pubchem.bioactivities",
        tier="exact",
        records=1,
        columns=("_id",),
        transform_id=None,
        transform_version=None,
        transform_params={},
        derived_from=(),
        licenses=(("LicenseRef-us-government-public-domain", 1),),
    )
    child_rs = RecordSetSummary(
        name="derived.pubchem_bioaffinity",
        tier="exact",
        records=1,
        columns=("_id", "p_activity"),
        transform_id="provsnap.pubchem_bioaffinity_table",
        transform_version=1,
        transform_params={},
        derived_from=(("record_set", "sha256:bio"),),
        licenses=(
            ("LicenseRef-us-government-public-domain", 1),
            ("LicenseRef-provsnap-unverified", 0),
        ),
    )
    bio_delta = compute_transform_delta(
        child_snapshot_id="sha256:childbio000000",
        child_rs=child_rs,
        parent_snapshot_id="sha256:rootbio0000000",
        parent_record_sets=[used_rs],
    )
    assert bio_delta is not None
    bio_audit = audit_bioaffinity_rows(
        "derived.pubchem_bioaffinity",
        [
            {
                "_id": "b:1",
                "p_activity": 7.5,
                "activity_type": "Ki",
                "target_resolution": "assay_single_target",
                "source_name": "NCGC",
                "is_chembl_duplicate": False,
            }
        ],
    )
    bio_report = InspectReport(
        snapshot_id="sha256:childbio000000",
        name="bio-demo",
        verdict="advisory",
        reason_codes=(),
        lineage=(
            LineageNode(
                snapshot_id="sha256:rootbio0000000",
                name="bio-demo",
                version="1",
                parents=(),
                sources=("pubchem",),
                record_sets=(used_rs, unused_rs),
                verdict="advisory",
                reason_codes=(),
                retrieval_count=3,
            ),
            LineageNode(
                snapshot_id="sha256:childbio000000",
                name="bio-demo",
                version="1",
                parents=("sha256:rootbio0000000",),
                sources=(),
                record_sets=(child_rs,),
                verdict="advisory",
                reason_codes=(),
                retrieval_count=0,
            ),
        ),
        deltas=(bio_delta,),
        column_profiles={
            "derived.pubchem_bioaffinity": profile_columns(
                [{"_id": "b:1", "p_activity": None}], ("_id", "p_activity")
            )
        },
        parse_audits=(),
        bioaffinity_audits=(bio_audit,),
        traces=(),
        total_matching_rows=1,
        truncated=False,
        artifacts=(
            ArtifactSummary(
                url="https://pubchem.example/small",
                raw_sha256="sha256:1111111111111111",
                status=200,
                size_bytes=None,
            ),
            ArtifactSummary(
                url="https://pubchem.example/kib?key=REDACTED",
                raw_sha256="sha256:2222222222222222",
                status=200,
                size_bytes=4096,
            ),
            ArtifactSummary(
                url="file:///local/mib",
                raw_sha256="sha256:3333333333333333",
                status=200,
                size_bytes=2 * 1024 * 1024,
            ),
        ),
    )
    html_bio = render_html_report(bio_report)
    assert 'class="badge warn"' in html_bio
    assert "Binding-Affinity Coverage" in html_bio
    assert "US Gov Public Domain" in html_bio
    assert "4.0 KiB" in html_bio
    assert "2.00 MiB" in html_bio
    assert 'opacity="0.58"' in html_bio
    assert 'class="url-link" href="https://pubchem.example/small"' in html_bio
    assert "redacted query" in html_bio
    assert 'data-copy="sha256:1111111111111111"' in html_bio
    assert 'id="toggle-full-sha"' in html_bio

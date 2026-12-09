# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""End-to-end engine and CLI tests for `provsnap inspect` (ADR 0105)."""

import dataclasses
import io
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from provsnap._core.errors import UsageError
from provsnap._core.inspecting import InspectReport
from provsnap._engine.deriving import derive_run
from provsnap._engine.inspecting import inspect_run
from provsnap._engine.locking import run_lock, system_parts
from provsnap._engine.settings import read_settings
from provsnap._net.urls import UrlOrigin
from provsnap._ports import ContentEncoding, Headers, Request, Response
from provsnap.cli.app import run as cli_run
from provsnap.cli.output import Printer
from provsnap.sources.pubchem.adapter import (
    COMPOUND_DATES_URL,
    COMPOUND_PROPERTY_URL,
    HEADINGS_LIST_URL,
    SOURCE_TABLE_URL,
    assay_csv_url,
    assay_summary_url,
    compound_batch_body,
    heading_page_url,
)


class _Chunks:
    def __init__(self, data: bytes) -> None:
        self._data = [data] if data else []

    def __aiter__(self) -> "_Chunks":
        return self

    async def __anext__(self) -> bytes:
        if not self._data:
            raise StopAsyncIteration
        return self._data.pop(0)


class _MapTransport:
    def __init__(self, answers: Mapping[str | tuple[str, bytes], bytes]) -> None:
        self._answers = answers

    @asynccontextmanager
    async def send(self, request: Request) -> AsyncGenerator[Response]:
        body: bytes | None = None
        if request.body is not None:
            body = self._answers.get((request.url, request.body))
        if body is None:
            body = self._answers.get(request.url)
        status, payload = (404, b"") if body is None else (200, body)
        yield Response(
            status=status,
            headers=Headers([("content-length", str(len(payload)))]),
            content_encoding=ContentEncoding.IDENTITY,
            body=_Chunks(payload),
            attempts_used=1,
            url=request.url,
        )


def _sample_answers() -> dict[str | tuple[str, bytes], bytes]:
    source_table = (
        b"Source Name,DSN\n"
        b"Hazardous Substances Data Bank (HSDB),11933\n"
        b"ChEMBL,ChEMBL\n"
        b"NCGC,NCGC\n"
    )
    headings_list = json.dumps(
        {
            "InformationList": {
                "Annotation": [
                    {"Heading": "Solubility", "Type": "Compound"},
                    {"Heading": "Solubility (Complete)", "Type": "Compound"},
                ]
            }
        }
    ).encode("utf-8")
    plain_page = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 10,
                        "SourceName": "Hazardous Substances Data Bank (HSDB)",
                        "SourceID": "hsdb-10",
                        "LinkedRecords": {"CID": [2244]},
                        "Data": [
                            {
                                "Value": {
                                    "StringWithMarkup": [
                                        {"String": "3.0 mg/mL at 25 C"}
                                    ]
                                }
                            }
                        ],
                    }
                ],
            }
        }
    ).encode("utf-8")
    complete_page = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 10,
                        "SourceName": "Hazardous Substances Data Bank (HSDB)",
                        "SourceID": "hsdb-10",
                        "LinkedRecords": {"CID": [2244]},
                        "Data": [
                            {
                                "Value": {
                                    "StringWithMarkup": [
                                        {"String": "3.3 mg/mL at 25 C (complete)"}
                                    ]
                                }
                            }
                        ],
                    }
                ],
            }
        }
    ).encode("utf-8")
    dates_json = json.dumps(
        {
            "InformationList": {
                "Information": [
                    {
                        "CID": 2244,
                        "CreationDate": {"Year": 2004, "Month": 9, "Day": 16},
                    }
                ]
            }
        }
    ).encode("utf-8")
    props_csv = (
        b"CID,MolecularFormula,MolecularWeight,SMILES,ConnectivitySMILES,InChI,"
        b"InChIKey,ExactMass,XLogP,TPSA,Complexity,Charge,HBondDonorCount,"
        b"HBondAcceptorCount,RotatableBondCount,HeavyAtomCount\n"
        b'2244,"C9H8O4","180.16","CC(=O)OC1=CC=CC=C1C(=O)O",'
        b'"CC(=O)OC1=CC=CC=C1C(=O)O","InChI=1S/C9H8O4","BSYNRYMUTXBXSQ-UHFFFAOYSA-N",'
        b'"180.042",1.2,63.6,212.5,0,1,4,3,13\n'
    )
    assay_summary = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1000,
                        "SourceName": "ChEMBL",
                        "SourceID": "CHEMBL1000",
                        "Name": "EGFR Ki assay",
                        "Method": "confirmatory",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 1,
                        "Target": [{"Accession": "P00533", "Name": "EGFR"}],
                        "LastDataChange": {"Year": 2024, "Month": 3, "Day": 15},
                    },
                    {
                        "AID": 2000,
                        "SourceName": "NCGC",
                        "Version": 1,
                        "Revision": 1,
                        "SIDCountAll": 1,
                        "LastDataChange": {"Year": 2024, "Month": 4, "Day": 1},
                    },
                ]
            }
        }
    ).encode("utf-8")
    assay_1000_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,PubChem Standard Value,"
        b"Standard Type,Standard Relation,Standard Value,Standard Units\n"
        b"RESULT_TYPE,,,,,,FLOAT,STRING,STRING,FLOAT,STRING\n"
        b"RESULT_UNIT,,,,,,MICROMOLAR,,,,\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION,,,,,,TRUE,,,,\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER,,,,,,,,TRUE,,\n"
        b"1,101,2244,Active,80,,0.5,IC50,=,500,nM\n"
    )
    assay_2000_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,Potency\n"
        b"RESULT_TYPE,,,,,,FLOAT\n"
        b"RESULT_UNIT,,,,,,MICROMOLAR\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION,,,,,,TRUE\n"
        b"1,202,2244,Inactive,0,,100\n"
    )
    return {
        SOURCE_TABLE_URL: source_table,
        HEADINGS_LIST_URL: headings_list,
        heading_page_url("Solubility", "Compound", 1): plain_page,
        heading_page_url("Solubility (Complete)", "Compound", 1): complete_page,
        (COMPOUND_DATES_URL, compound_batch_body(("2244",))): dates_json,
        (COMPOUND_PROPERTY_URL, compound_batch_body(("2244",))): props_csv,
        assay_summary_url(("1000", "2000")): assay_summary,
        assay_csv_url("1000", 2, 1): assay_1000_csv,
        assay_csv_url("2000", 1, 1): assay_2000_csv,
    }


async def _lock_pubchem_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], Path]:
    store = tmp_path / "store"
    store.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "XDG_STATE_HOME": str(home / "state"),
        "PROVSNAP_HOME": str(store),
    }
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    recipe = tmp_path / "pubchem.toml"
    recipe.write_text(
        """\
name = "pubchem-inspect"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = ["Solubility"]

[source.select.assays]
ids = ["1000", "2000"]
""",
        encoding="utf-8",
    )
    parent_lock = tmp_path / "parent.lock"
    settings = read_settings(env)
    parts = dataclasses.replace(
        system_parts(env, settings),
        local={
            UrlOrigin("pubchem.ncbi.nlm.nih.gov", 443): _MapTransport(_sample_answers())
        },
    )
    await run_lock(
        recipe, environ=env, settings=settings, parts=parts, output=parent_lock
    )
    return env, parent_lock


def _assert_ann_html_and_refs(ann_report: InspectReport, ann_html: Path) -> None:
    assert ann_html.exists()
    html_text = ann_html.read_text(encoding="utf-8")
    assert html_text.startswith("<!DOCTYPE html>")
    assert "<svg " in html_text
    assert "provsnap.pubchem_compound_annotations" in html_text
    assert "https://github.com/scienting/provsnap/blob/" in html_text
    assert "#L" in html_text
    assert "tx:provsnap.pubchem_compound_annotations" in ann_report.code_refs
    assert "rule:solubility" in ann_report.code_refs


@pytest.mark.anyio
async def test_inspect_run_lineage_traces_raw_preview_and_markdown_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`inspect_run` walks parent lineage, traces raw-to-derived rows, and writes MD."""
    env, parent_lock = await _lock_pubchem_parent(tmp_path, monkeypatch)

    ann_lock = tmp_path / "ann.lock"
    await derive_run(
        parent_lock,
        transform="pubchem_compound_annotations",
        output=ann_lock,
        environ=env,
    )
    bio_lock = tmp_path / "bio.lock"
    await derive_run(
        parent_lock,
        transform="pubchem_bioaffinity_table",
        output=bio_lock,
        environ=env,
    )

    ann_md = tmp_path / "ann-report.md"
    ann_html = tmp_path / "ann-report.html"
    ann_report = await inspect_run(
        ann_lock,
        sample=1,
        raw_preview=True,
        report_md=ann_md,
        report_html=ann_html,
        environ=env,
    )
    assert len(ann_report.lineage) == 2
    assert len(ann_report.deltas) == 1
    assert ann_report.deltas[0].transform_id == "provsnap.pubchem_compound_annotations"
    assert len(ann_report.parse_audits) == 1
    assert ann_report.parse_audits[0].parsed_rows == 2
    assert ann_report.total_matching_rows == 2
    assert ann_report.truncated is True
    assert len(ann_report.traces) == 1
    assert ann_report.traces[0].raw_url is not None
    assert ann_report.traces[0].raw_artifact_preview is not None
    assert "value_text" in ann_report.traces[0].raw_fields
    assert "parsed_value" in ann_report.traces[0].transformed_fields
    assert ann_md.exists()
    md_text = ann_md.read_text(encoding="utf-8")
    assert "```mermaid" in md_text
    assert "Before-and-After Record Traces" in md_text
    _assert_ann_html_and_refs(ann_report, ann_html)

    # Inspect all rows on the binding-affinity lock filtered to AID 1000
    bio_report = await inspect_run(
        bio_lock,
        all_rows=True,
        aid="1000",
        raw_preview=True,
        environ=env,
    )
    assert len(bio_report.lineage) == 2
    assert len(bio_report.bioaffinity_audits) == 1
    assert bio_report.bioaffinity_audits[0].with_p_activity == 2
    assert bio_report.total_matching_rows == 1
    assert bio_report.truncated is False
    assert bio_report.traces[0].aid == "1000"
    assert "result_values" in bio_report.traces[0].raw_fields
    assert bio_report.traces[0].transformed_fields["activity_type"] == "IC50"

    # Validation errors
    with pytest.raises(UsageError, match="no record set"):
        await inspect_run(ann_lock, record_set="nope", environ=env)
    with pytest.raises(UsageError, match="unsupported diagram"):
        await inspect_run(ann_lock, diagram="svg", environ=env)
    with pytest.raises(UsageError, match="non-negative"):
        await inspect_run(ann_lock, sample=-1, environ=env)
    with pytest.raises(UsageError, match="https://"):
        await inspect_run(ann_lock, source_url="javascript:alert(1)", environ=env)


@pytest.mark.anyio
async def test_cli_inspect_text_mermaid_and_json_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI `provsnap inspect` renders ASCII/Mermaid diagrams and valid JSON."""
    env, parent_lock = await _lock_pubchem_parent(tmp_path, monkeypatch)
    bio_lock = tmp_path / "bio.lock"
    await derive_run(
        parent_lock,
        transform="pubchem_bioaffinity_table",
        output=bio_lock,
        environ=env,
    )

    out_text = io.StringIO()
    err_text = io.StringIO()
    md_path = tmp_path / "cli-report.md"
    html_path = tmp_path / "cli-report.html"
    code = cli_run(
        [
            "inspect",
            str(bio_lock),
            "--diagram",
            "mermaid",
            "--all",
            "--report-md",
            str(md_path),
            "--report-html",
            str(html_path),
        ],
        printer=Printer(out_text, err_text),
        environ=env,
    )
    assert code == 0, err_text.getvalue()
    text = out_text.getvalue()
    assert "MERMAID" in text
    assert "flowchart LR" in text
    assert "bioaffinity_audit" in text
    assert f"report_html {html_path}" in text
    assert md_path.exists()
    assert html_path.exists()
    assert "<!DOCTYPE html>" in html_path.read_text(encoding="utf-8")

    out_json = io.StringIO()
    err_json = io.StringIO()
    json_html_path = tmp_path / "cli-json-report.html"
    code_json = cli_run(
        [
            "inspect",
            str(bio_lock),
            "--json",
            "--aid",
            "1000",
            "--report-html",
            str(json_html_path),
        ],
        printer=Printer(out_json, err_json),
        environ=env,
    )
    assert code_json == 0, err_json.getvalue()
    envelope = json.loads(out_json.getvalue())
    assert envelope["ok"] is True
    assert envelope["command"] == "inspect"
    payload = envelope["result"]
    assert payload["total_matching_rows"] == 1
    assert payload["lineage"][-1]["snapshot_id"] == payload["snapshot_id"]
    assert payload["mermaid"].startswith("flowchart LR")
    assert payload["report_html"] == str(json_html_path)
    assert json_html_path.exists()

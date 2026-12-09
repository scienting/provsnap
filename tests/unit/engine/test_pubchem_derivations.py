# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for PubChem parsing, merge, and ChEMBL dedup derivations."""

import dataclasses
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

import provsnap
from provsnap._core.errors import UsageError
from provsnap._core.licensing import CONFLICT
from provsnap._core.reader import read_lock
from provsnap._engine.deriving import derive_run
from provsnap._engine.exporting import export_run
from provsnap._engine.locking import run_lock, system_parts
from provsnap._engine.settings import read_settings
from provsnap._net.urls import UrlOrigin
from provsnap._ports import ContentEncoding, Headers, Request, Response
from provsnap.cli.commands import _derive_params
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


def _pubchem_answers() -> dict[str | tuple[str, bytes], bytes]:
    source_table = (
        b"Source Name,DSN\n"
        b"Hazardous Substances Data Bank (HSDB),11933\n"
        b"DrugBank,DrugBank\n"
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
                    },
                    {
                        "ANID": 20,
                        "SourceName": "DrugBank",
                        "SourceID": "DB00945",
                        "LinkedRecords": {"CID": [2244]},
                        "Data": [
                            {
                                "Value": {
                                    "StringWithMarkup": [
                                        {"String": "3.3 mg/mL at 25 °C"}
                                    ]
                                }
                            }
                        ],
                    },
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
                        "Name": "EGFR Ki biochemical assay",
                        "Method": "confirmatory",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 1,
                        "Description": ["Inhibition of human EGFR kinase."],
                        "Protocol": ["Incubate 30 min at 25 C."],
                        "Comment": [
                            "Target ChEMBL ID: CHEMBL203",
                            "ChEMBL Target Name: EGFR",
                            "ChEMBL Target Type: SINGLE PROTEIN",
                            "Confidence: Direct single protein target assigned",
                        ],
                        "Target": [{"Accession": "P00533", "Name": "EGFR"}],
                        "LastDataChange": {"Year": 2024, "Month": 3, "Day": 15},
                    },
                    {
                        "AID": 2000,
                        "SourceName": "NCGC",
                        "SourceID": "NCGC_2000",
                        "Name": "qHTS counterscreen",
                        "Method": "screening",
                        "Version": 1,
                        "Revision": 1,
                        "SIDCountAll": 1,
                        "Description": ["Cell-based counterscreen."],
                        "LastDataChange": {"Year": 2024, "Month": 4, "Day": 1},
                    },
                ]
            }
        }
    ).encode("utf-8")
    assay_1000_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_EXT_DATASOURCE_SMILES,"
        b"PUBCHEM_ACTIVITY_OUTCOME,PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ACTIVITY_URL,"
        b"PUBCHEM_ASSAYDATA_COMMENT,PubChem Standard Value,Standard Type,"
        b"Standard Relation,Standard Value,Standard Units\n"
        b"RESULT_TYPE,,,,,,,,FLOAT,STRING,STRING,FLOAT,STRING\n"
        b"RESULT_UNIT,,,,,,,,MICROMOLAR,,,,\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION,,,,,,,,1,,,,\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER,,,,,,,,,,1,,\n"
        b"1,101,2244,CC(=O)Oc1ccccc1C(=O)O,Active,80,https://example.org/a1,,"
        b"0.5,IC50,=,500,nM\n"
    )
    assay_2000_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,Potency\n"
        b"RESULT_TYPE,,,,,,FLOAT\n"
        b"RESULT_UNIT,,,,,,MICROMOLAR\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION,,,,,,1\n"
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
name = "pubchem-deriv"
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
            UrlOrigin("pubchem.ncbi.nlm.nih.gov", 443): _MapTransport(
                _pubchem_answers()
            )
        },
    )
    await run_lock(
        recipe, environ=env, settings=settings, parts=parts, output=parent_lock
    )
    return env, parent_lock


@pytest.mark.anyio
async def test_pubchem_parse_merge_and_dedup_derivations_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parse, merge, and ChEMBL dedup derivations yield valid `lock-v1` tables."""
    env, parent_lock = await _lock_pubchem_parent(tmp_path, monkeypatch)

    # 1. `pubchem_parse_annotations`
    parsed_lock = tmp_path / "parsed.lock"
    parsed_res = await derive_run(
        parent_lock,
        transform="pubchem_parse_annotations",
        output=parsed_lock,
        environ=env,
    )
    parsed_model = read_lock(parsed_lock.read_bytes())
    assert parsed_model.snapshot_id == parsed_res.snapshot_id
    assert (
        parsed_model.content.record_sets[0].name == "derived.pubchem_parsed_annotations"
    )
    assert parsed_model.content.record_sets[0].transform is not None
    assert parsed_model.content.record_sets[0].transform.version == 2
    assert provsnap.verify(parsed_lock).ok is True
    parsed_tbl = provsnap.read_table(parsed_lock, "derived.pubchem_parsed_annotations")
    assert parsed_tbl.num_rows == 3
    for col in ("parsed_value_high", "parsed_text", "endpoint", "item_count"):
        assert col in parsed_tbl.column_names
    assert all(
        r["parser_rule"] == "solubility.numeric_unit" and r["item_count"] == 1
        for r in parsed_tbl.to_pylist()
    )

    # 2. `pubchem_merge_compounds` (Complete HSDB preferred; HSDB+DrugBank -> CONFLICT)
    merged_lock = tmp_path / "merged.lock"
    merged_res = await derive_run(
        parent_lock,
        transform="pubchem_merge_compounds",
        output=merged_lock,
        environ=env,
    )
    assert merged_res.verdict == "blocked"
    assert provsnap.verify(merged_lock).ok is True
    merged_tbl = provsnap.read_table(merged_lock, "derived.pubchem_merged_compounds")
    assert merged_tbl.num_rows == 1
    row = merged_tbl.to_pylist()[0]
    assert row["cid"] == "2244"
    assert row["complete_preferred"] is True
    assert row["_license"] == CONFLICT

    # 3. `chembl_pubchem_dedup`
    dedup_lock = tmp_path / "dedup.lock"
    await derive_run(
        parent_lock,
        transform="chembl_pubchem_dedup",
        output=dedup_lock,
        params={"chembl_aids": ["2000"]},
        environ=env,
    )
    assert provsnap.verify(dedup_lock).ok is True
    dedup_tbl = provsnap.read_table(dedup_lock, "derived.chembl_pubchem_dedup")
    by_aid = {r["aid"]: r for r in dedup_tbl.to_pylist()}
    assert by_aid["1000"]["duplicate_reason"] == "chembl_depositor"
    assert by_aid["2000"]["duplicate_reason"] == "chembl_overlap_aid"

    # Parameter validation
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="pubchem_parse_annotations",
            output=tmp_path / "bad.lock",
            params={"extra": 1},
            environ=env,
        )
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="chembl_pubchem_dedup",
            output=tmp_path / "bad2.lock",
            params={"chembl_aids": ["not-an-aid"]},
            environ=env,
        )


@pytest.mark.anyio
async def test_pubchem_compound_annotations_parquet_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pubchem_compound_annotations` exports analysis-ready Parquet and Croissant."""
    env, parent_lock = await _lock_pubchem_parent(tmp_path, monkeypatch)

    comp_ann_lock = tmp_path / "comp-ann.lock"
    await derive_run(
        parent_lock,
        transform="pubchem_compound_annotations",
        output=comp_ann_lock,
        environ=env,
    )
    assert provsnap.verify(comp_ann_lock).ok is True
    comp_ann_tbl = provsnap.read_table(
        comp_ann_lock, "derived.pubchem_compound_annotations"
    )
    assert comp_ann_tbl.num_rows == 3
    ann_rows = comp_ann_tbl.to_pylist()
    assert all(r["smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O" for r in ann_rows)
    assert all(r["has_complete_sibling"] is True for r in ann_rows)
    assert any(r["is_complete_variant"] is True for r in ann_rows)

    ann_export_dir = tmp_path / "export-ann"
    ann_export = await export_run(
        comp_ann_lock,
        ann_export_dir,
        fmt="parquet",
        allow_noncommercial=True,
        croissant=True,
        environ=env,
    )
    assert len(ann_export.files) == 1
    assert ann_export.files[0].rows == 3
    pq_bytes = (ann_export_dir / ann_export.files[0].filename).read_bytes()
    assert pq_bytes.startswith(b"PAR1")
    assert ann_export.croissant_path is not None
    assert ann_export.croissant_path.exists()


@pytest.mark.anyio
async def test_pubchem_bioaffinity_parquet_and_cli_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pubchem_bioaffinity_table` exports affinity, target, and assay Parquet."""
    env, parent_lock = await _lock_pubchem_parent(tmp_path, monkeypatch)

    bio_lock = tmp_path / "bioaffinity.lock"
    await derive_run(
        parent_lock,
        transform="pubchem_bioaffinity_table",
        output=bio_lock,
        params={"chembl_aids": ["2000"]},
        environ=env,
    )
    assert provsnap.verify(bio_lock).ok is True
    bio_tbl = provsnap.read_table(bio_lock, "derived.pubchem_bioaffinity")
    assert bio_tbl.num_rows == 2
    bio_by_aid = {r["aid"]: r for r in bio_tbl.to_pylist()}
    c1000 = bio_by_aid["1000"]
    assert c1000["assay_name"] == "EGFR Ki biochemical assay"
    assert c1000["assay_source_id"] == "CHEMBL1000"
    assert c1000["assay_description"] == "Inhibition of human EGFR kinase."
    assert c1000["assay_protocol"] == "Incubate 30 min at 25 C."
    assert c1000["activity_type"] == "IC50"
    assert c1000["activity_relation"] == "="
    assert c1000["activity_value"] == pytest.approx(500.0)
    assert c1000["activity_unit"] == "nM"
    assert c1000["activity_value_um"] == pytest.approx(0.5)
    assert c1000["p_activity"] == pytest.approx(6.30103, rel=1e-4)
    assert c1000["target_accession"] == "P00533"
    assert c1000["target_chembl_id"] == "CHEMBL203"
    assert c1000["target_resolution"] == "assay_single_target"
    assert c1000["smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O"
    assert c1000["depositor_smiles"] == "CC(=O)Oc1ccccc1C(=O)O"
    assert c1000["is_chembl_duplicate"] is True

    c2000 = bio_by_aid["2000"]
    assert c2000["activity_type"] == "Potency"
    assert c2000["activity_value_um"] == pytest.approx(100.0)
    assert c2000["p_activity"] == pytest.approx(4.0)
    assert c2000["target_resolution"] == "assay_no_target"
    assert c2000["is_chembl_duplicate"] is True

    bio_export_dir = tmp_path / "export-bio"
    bio_export = await export_run(
        bio_lock,
        bio_export_dir,
        fmt="parquet",
        allow_noncommercial=True,
        croissant=True,
        paper_kit=True,
        environ=env,
    )
    assert len(bio_export.files) == 1
    assert bio_export.files[0].rows == 2
    assert (
        (bio_export_dir / bio_export.files[0].filename).read_bytes().startswith(b"PAR1")
    )
    assert bio_export.references_path is not None
    assert bio_export.references_path.exists()

    assert _derive_params(
        transform="pubchem_compound_annotations",
        since=None,
        before=None,
        allow_license=None,
        mode=None,
    ) == ("pubchem_compound_annotations", {})
    assert _derive_params(
        transform="pubchem_bioaffinity_table",
        since=None,
        before=None,
        allow_license=None,
        mode=None,
        chembl_aid=["1000"],
    ) == ("pubchem_bioaffinity_table", {"chembl_aids": ["1000"]})
    with pytest.raises(UsageError):
        _derive_params(
            transform="pubchem_compound_annotations",
            since=None,
            before=None,
            allow_license=None,
            mode=None,
            chembl_aid=["1000"],
        )

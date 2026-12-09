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
from provsnap._engine.locking import run_lock, system_parts
from provsnap._engine.settings import read_settings
from provsnap._net.urls import UrlOrigin
from provsnap._ports import ContentEncoding, Headers, Request, Response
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
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 1,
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
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,IC50\n"
        b"1,101,2244,Active,80,,0.5\n"
    )
    assay_2000_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,Potency\n"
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


@pytest.mark.anyio
async def test_pubchem_parse_merge_and_dedup_derivations_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All three PubChem derivations yield valid `lock-v1` locks and tables."""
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

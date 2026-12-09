# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the PubChem API parsers and adapter (ADR 0095, ADR 0096)."""

import datetime as dt
import json
from collections.abc import Mapping
from importlib.resources import files
from typing import override

import pytest

from provsnap._core.errors import (
    DuplicateRecordIdError,
    Origin,
    UpstreamError,
)
from provsnap._core.licensing import read_registry
from provsnap._core.pubchem import SourceRow
from provsnap._core.recipe import Listed, annotation_labels
from provsnap.sources import Pin, PlannedRequest, ResponseClass, Retrieved
from provsnap.sources.pubchem import PubchemAdapter
from provsnap.sources.pubchem.adapter import (
    ANNOTATIONS,
    BIOACTIVITIES,
    BIOACTIVITY_COMPOUND_LINKS,
    BIOACTIVITY_TARGET_LINKS,
    COMPOUND_DATES_URL,
    COMPOUND_PROPERTY_URL,
    COMPOUNDS,
    HEADINGS_LIST_URL,
    SOURCE_TABLE_URL,
    ListKeySlice,
    assay_csv_url,
    assay_listkey_url,
    assay_summary_url,
    compound_batch_body,
    compound_pugview_url,
    encode_id_part,
    heading_page_url,
)
from provsnap.sources.pubchem.responses import (
    decode_windows1252_repair,
    parse_assay_csv,
    parse_assay_summaries,
    parse_compound_dates,
    parse_compound_pugview,
    parse_compounds_csv,
    parse_heading_page,
    parse_headings_list,
    parse_listkey,
    parse_source_table,
)
from provsnap.testing import FakeContext, Scenario

SOURCE_TABLE_CSV = (
    b"Source Name,DSN,Category\n"
    b"HSDB,11933,Government\n"
    b"DrugBank,DrugBank,Curated\n"
    b"ChEMBL,ChEMBL,Curated\n"
    b"NCGC,NCGC,Government\n"
    b"Ambiguous,100,Other\n"
    b"Ambiguous,200,Other\n"
)

HEADINGS_JSON = json.dumps(
    {
        "InformationList": {
            "Annotation": [
                {"Heading": "LogP", "Type": "Compound"},
                {"Heading": "Caco2 Permeability", "Type": "Compound"},
                {"Heading": "Solubility", "Type": "Compound"},
                {"Heading": "Solubility (Complete)", "Type": "Compound"},
            ]
        }
    }
).encode("utf-8")

COMPOUNDS_CSV_SAMPLE = (
    b"CID,MolecularFormula,MolecularWeight,SMILES,ConnectivitySMILES,"
    b"InChI,InChIKey,ExactMass,XLogP,TPSA,Complexity,Charge,"
    b"HBondDonorCount,HBondAcceptorCount,RotatableBondCount,HeavyAtomCount\n"
    b'2244,C9H8O4,180.16,"CC(=O)OC1=CC=CC=C1C(=O)O","CC(=O)OC1=CC=CC=C1C(=O)O",'
    b'"InChI=1S/C9H8O4/c1-6(10)13-8-5-3-2-4-7(8)9(11)12/h2-5H,1H3,(H,11,12)",'
    b"BSYNRYMUTXBXSQ-UHFFFAOYSA-N,180.04225873,1.2,63.6,212.5,0,1,4,3,13\n"
    b"999999999,,,,,,,,,,,,,,,\n"
)


def test_decode_windows1252_repair_valid_and_invalid_bytes() -> None:
    """Valid UTF-8 is untouched; invalid bytes repair via `cp1252` or `U+FFFD`."""
    valid_text, valid_repaired = decode_windows1252_repair("café μM".encode())
    assert valid_text == "café μM"
    assert valid_repaired is False

    # Mix valid UTF-8 ("café "), Windows-1252 0x96 (en-dash), and undefined 0x81.
    mixed = "café ".encode() + b"\x96 \x81 ok"
    repaired_text, repaired_flag = decode_windows1252_repair(mixed)
    assert repaired_flag is True
    assert repaired_text == "café \u2013 \ufffd ok"


def test_parse_source_table_and_headings_list() -> None:
    """Source table and headings list parse into core models."""
    rows = parse_source_table(SOURCE_TABLE_CSV)
    assert SourceRow(dsn="11933", name="HSDB") in rows
    assert SourceRow(dsn="DrugBank", name="DrugBank") in rows

    with pytest.raises(UpstreamError):
        parse_source_table(b"BadCol1,BadCol2\na,b\n")

    headings = parse_headings_list(HEADINGS_JSON)
    assert len(headings) == 4
    assert headings[0].heading == "LogP"
    assert headings[0].heading_type == "Compound"


def test_parse_compounds_csv_preserves_fractional_complexity_and_skips_bare() -> None:
    """Fractional `Complexity` is preserved as `float64` and bare CIDs are dropped."""
    parsed = parse_compounds_csv(COMPOUNDS_CSV_SAMPLE)
    assert list(parsed.keys()) == ["2244"]
    aspirin = parsed["2244"]
    assert aspirin.complexity == 212.5
    assert aspirin.molecular_weight == "180.16"
    assert aspirin.exact_mass == "180.04225873"
    assert aspirin.xlogp == 1.2
    assert aspirin.heavy_atom_count == 13


def test_parse_compound_dates_handles_dated_and_bare_entries() -> None:
    """`CreationDate` maps to a date while bare CIDs map to `None`."""
    payload = json.dumps(
        {
            "InformationList": {
                "Information": [
                    {
                        "CID": 2244,
                        "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                    },
                    {"CID": 999999},
                ]
            }
        }
    ).encode("utf-8")
    dates = parse_compound_dates(payload)
    assert dates == {"2244": dt.date(2005, 3, 25), "999999": None}


def test_parse_heading_page_rejects_non_ascending_anids() -> None:
    """Non-ascending `ANID` values on a heading page raise `UpstreamError`."""
    payload = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {"ANID": 20, "SourceName": "HSDB", "Data": []},
                    {"ANID": 10, "SourceName": "HSDB", "Data": []},
                ],
            }
        }
    ).encode("utf-8")
    with pytest.raises(UpstreamError, match="ascending"):
        parse_heading_page(payload, heading="LogP", heading_type="Compound")


def test_parse_heading_page_and_compound_pugview_match_across_paths() -> None:
    """Per-heading and per-compound PUG-View produce identical annotation fields."""
    heading_payload = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 42,
                        "SourceName": "HSDB",
                        "SourceID": "50",
                        "Name": "Aspirin",
                        "URL": "https://pubchem.ncbi.nlm.nih.gov/source/hsdb/50",
                        "Data": [
                            {
                                "Value": {
                                    "StringWithMarkup": [{"String": "log Kow = 1.19"}]
                                }
                            }
                        ],
                        "LinkedRecords": {"CID": [2244]},
                    },
                    {
                        "ANID": 99,
                        "SourceName": "DrugBank",
                        "Data": [{"Value": {"ExternalTableName": "drugbank_ext"}}],
                        "LinkedRecords": {"CID": [2244]},
                    },
                ],
            }
        }
    ).encode("utf-8")

    compound_payload = json.dumps(
        {
            "Record": {
                "Reference": [
                    {
                        "ReferenceNumber": 1,
                        "ANID": 42,
                        "SourceName": "HSDB",
                        "SourceID": "50",
                        "Name": "Aspirin",
                        "URL": "https://pubchem.ncbi.nlm.nih.gov/source/hsdb/50",
                    },
                    {
                        "ReferenceNumber": 2,
                        "ANID": 99,
                        "SourceName": "DrugBank",
                    },
                ],
                "Section": [
                    {
                        "TOCHeading": "Chemical and Physical Properties",
                        "Section": [
                            {
                                "TOCHeading": "LogP",
                                "Information": [
                                    {
                                        "ReferenceNumber": 1,
                                        "Value": {
                                            "StringWithMarkup": [
                                                {"String": "log Kow = 1.19"}
                                            ]
                                        },
                                    },
                                    {
                                        "ReferenceNumber": 2,
                                        "Value": {"ExternalTableName": "drugbank_ext"},
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        }
    ).encode("utf-8")

    from_heading = parse_heading_page(
        heading_payload, heading="LogP", heading_type="Compound"
    ).annotations
    from_compound = parse_compound_pugview(compound_payload, cid="2244")

    assert from_heading == from_compound
    assert from_heading[0].is_pointer is False
    assert from_heading[1].is_pointer is True
    assert from_heading[1].external_table_name == "drugbank_ext"


def test_parse_assay_summaries_listkey_and_csv() -> None:
    """BioAssay summaries, `listkey` tokens, and full CSV rows parse verbatim."""
    summary_payload = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1000,
                        "SourceName": "NCGC",
                        "Name": "qHTS assay",
                        "Method": "Screening",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 15000,
                        "LastDataChange": {"Year": 2020, "Month": 6, "Day": 15},
                        "Target": [
                            {"Accession": "P00533", "Name": "EGFR"},
                            {"Accession": "P00533", "Name": "EGFR duplicate"},
                        ],
                    }
                ]
            }
        }
    ).encode("utf-8")
    summaries = parse_assay_summaries(summary_payload)
    assert "1000" in summaries
    assert summaries["1000"].version == 2
    assert summaries["1000"].revision == 1
    assert summaries["1000"].sid_count == 15000
    assert len(summaries["1000"].targets) == 1
    assert summaries["1000"].targets[0].accession == "P00533"

    lk = parse_listkey(json.dumps({"IdentifierList": {"ListKey": "abc123"}}).encode())
    assert lk == "abc123"

    csv_body = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ASSAYDATA_COMMENT,IC50_uM,Note\n"
        b"RESULT_TYPE,,,,,,FLOAT,STRING\n"
        b"RESULT_UNIT,,,,,,uM,\n"
        b"1,5001,2244,Active,85,potent,0.120,ok\n"
        b"2,5002,,Inactive,0,,,\n"
    )
    rows, links = parse_assay_csv(csv_body, aid="1000", version=2, revision=1)
    assert len(rows) == 2
    assert rows[0].result_tag == 1
    assert rows[0].activity_score == 85
    assert json.loads(rows[0].result_values) == {"IC50_uM": "0.120", "Note": "ok"}
    assert rows[1].result_values == "{}"
    assert len(links) == 1
    assert links[0].cid == "2244"


def test_url_helpers() -> None:
    """URL builders produce canonical PubChem endpoints."""
    assert encode_id_part("Caco2 Permeability") == "Caco2%20Permeability"
    assert (
        heading_page_url("Caco2 Permeability", "Compound", 2)
        == "https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/annotations/heading/JSON"
        "?heading=Caco2%20Permeability&heading_type=Compound&page=2"
    )
    assert (
        assay_csv_url("1000", 2, 1, paging=ListKeySlice(listkey="k1", start=10000))
        == "https://pubchem.ncbi.nlm.nih.gov/rest/pug/assay/aid/1000/CSV"
        "?version=2.1&listkey=k1&listkey_start=10000&listkey_count=10000"
    )


@pytest.mark.anyio
async def test_load_listed_caches_source_table_and_plans_bulk_summaries() -> None:
    """`load_listed` caches the source table; `bioactivity_summaries` plans FTP bulk."""
    summary_json = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1000,
                        "SourceName": "ChEMBL",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 1,
                    }
                ]
            }
        }
    ).encode("utf-8")
    ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            assay_summary_url(("1000",)): summary_json,
        },
    )
    adapter = PubchemAdapter()
    listed = await adapter.load_listed(ctx)
    assert listed.pubchem_sources is not None
    assert len(listed.pubchem_sources) == 6
    # A second lookup reads from the cache.
    listed_again = await adapter.load_listed(ctx)
    assert listed_again.pubchem_sources == listed.pubchem_sources

    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "bulk-check"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["bioactivity_summaries"]

[source.select.assays]
ids = ["1000"]
""",
    )
    plan = await adapter.plan(
        ctx, source, Pin(kind="rolling", as_of=None, release=None)
    )
    assert len(plan.requests) == 1
    assert plan.requests[0].url.endswith(
        "/pubchem/Bioassay/Extras/bioactivities.tsv.gz"
    )
    assert plan.requests[0].response_class is ResponseClass.FILE


@pytest.mark.anyio
async def test_total_pages_drift_and_conflicting_duplicate_anid() -> None:
    """`TotalPages` drift raises `UpstreamError`; conflicting copies attach UPSTREAM."""
    reg_data = files("provsnap").joinpath("licenses", "registry.toml").read_bytes()
    reg, ref = read_registry(reg_data)
    labels = annotation_labels(reg, ref)

    page1 = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 10,
                        "SourceName": "HSDB",
                        "Data": [
                            {"Value": {"StringWithMarkup": [{"String": "val A"}]}}
                        ],
                        "LinkedRecords": {"CID": [2244]},
                    }
                ],
            }
        }
    ).encode()
    page1_drifted = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 2,
                "Annotation": [],
            }
        }
    ).encode()

    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "drift"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = ["LogP"]
linked_compounds = false
""",
        labels=labels,
    )
    url = heading_page_url("LogP", "Compound", 1)
    ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            url: page1,
        },
    )
    adapter = PubchemAdapter()
    pin = Pin(kind="rolling", as_of=None, release=None)
    plan = await adapter.plan(ctx, source, pin)
    assert len(plan.requests) == 1

    # Inject a drifted response for normalize.
    drift_ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={url: page1_drifted},
    )
    drifted_item = await drift_ctx.read_api(plan.requests[0])
    with pytest.raises(UpstreamError, match="TotalPages drifted"):
        async for _ in adapter.normalize(drift_ctx, source, drifted_item):
            pass

    # Conflicting copies of `ANID` 10 across two compound PUG-View responses.
    source_conflict = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "conflict"
version = "1"

[[source]]
id = "pubchem"

[source.select.compounds]
ids = ["2244", "3672"]
all_headings = true
""",
        labels=labels,
    )
    dates_json = json.dumps(
        {
            "InformationList": {
                "Information": [
                    {
                        "CID": 2244,
                        "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                    },
                    {
                        "CID": 3672,
                        "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                    },
                ]
            }
        }
    ).encode()

    def _pv(text: str) -> bytes:
        return json.dumps(
            {
                "Record": {
                    "Reference": [
                        {"ReferenceNumber": 1, "ANID": 10, "SourceName": "HSDB"}
                    ],
                    "Section": [
                        {
                            "TOCHeading": "LogP",
                            "Information": [
                                {
                                    "ReferenceNumber": 1,
                                    "Value": {"StringWithMarkup": [{"String": text}]},
                                }
                            ],
                        }
                    ],
                }
            }
        ).encode()

    c_ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            (COMPOUND_DATES_URL, compound_batch_body(("2244", "3672"))): dates_json,
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244", "3672")),
            ): COMPOUNDS_CSV_SAMPLE,
            compound_pugview_url("2244"): _pv("copy A"),
            compound_pugview_url("3672"): _pv("copy B"),
        },
    )
    adapter2 = PubchemAdapter()
    plan2 = await adapter2.plan(c_ctx, source_conflict, pin)
    fetched2 = await adapter2.fetch(c_ctx, plan2)

    async def _drain_all() -> None:
        for item in fetched2:
            async for _ in adapter2.normalize(c_ctx, source_conflict, item):
                pass

    with pytest.raises(DuplicateRecordIdError) as exc_info:
        await _drain_all()
    assert exc_info.value.origin is Origin.UPSTREAM


@pytest.mark.anyio
async def test_bioassay_listkey_paging_and_summary_only_target_links() -> None:
    """Large assays page via `listkey`; target-links-only skips CSV downloads."""
    listed = Listed(pubchem_sources=parse_source_table(SOURCE_TABLE_CSV))
    source_paged = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "paged-assay"
version = "1"

[[source]]
id = "pubchem"

[source.select.assays]
ids = ["1000", "2000", "9999"]
sources = { include = ["NCGC"] }
""",
        listed=listed,
    )
    summary_json = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1000,
                        "SourceName": "NCGC",
                        "Method": "Screening",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 15000,
                        "LastDataChange": {"Year": 2021, "Month": 1, "Day": 10},
                        "Target": [{"Accession": "P00533", "Name": "EGFR"}],
                    },
                    {
                        "AID": 2000,
                        "SourceName": "ChEMBL",
                        "Method": "Confirmatory",
                        "Version": 1,
                        "Revision": 1,
                        "SIDCountAll": 50,
                    },
                ]
            }
        }
    ).encode()
    slice1_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,Potency\n"
        b"1,5001,2244,Active,0.5\n"
    )
    slice2_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,Potency\n"
        b"2,5002,3672,Inactive,10.0\n"
    )
    ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            assay_summary_url(("1000", "2000", "9999")): summary_json,
            assay_listkey_url("1000"): json.dumps(
                {"IdentifierList": {"ListKey": "LK1"}}
            ).encode(),
            assay_csv_url(
                "1000", 2, 1, paging=ListKeySlice(listkey="LK1", start=0)
            ): slice1_csv,
            assay_csv_url(
                "1000", 2, 1, paging=ListKeySlice(listkey="LK1", start=10000)
            ): slice2_csv,
        },
    )
    adapter = PubchemAdapter()
    pin = Pin(kind="rolling", as_of=None, release=None)
    plan = await adapter.plan(ctx, source_paged, pin)
    assert plan.parts is not None
    assert plan.parts.assays is not None
    assert [(e.aid, e.version, e.revision) for e in plan.parts.assays.entries] == [
        ("1000", 2, 1)
    ]
    assert [(m.id, m.reason) for m in plan.parts.assays.missing] == [
        ("2000", "excluded_source"),
        ("9999", "not_found"),
    ]
    assert len(plan.requests) == 2

    fetched = await adapter.fetch(ctx, plan)
    counts: dict[str, int] = {}
    for item in fetched:
        async for name, batch in adapter.normalize(ctx, source_paged, item):
            counts[name] = counts.get(name, 0) + batch.num_rows
    assert counts == {
        BIOACTIVITIES: 2,
        BIOACTIVITY_COMPOUND_LINKS: 2,
        BIOACTIVITY_TARGET_LINKS: 1,
    }

    # Target-links-only selection skips CSV downloads.
    source_targets = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "targets-only"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["bioactivity_target_links"]

[source.select.assays]
ids = ["1000"]
""",
    )
    ctx_t = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            assay_summary_url(("1000",)): summary_json,
        },
    )
    adapter_t = PubchemAdapter()
    plan_t = await adapter_t.plan(ctx_t, source_targets, pin)
    assert len(plan_t.requests) == 1
    assert plan_t.requests[0] == PlannedRequest(
        url=assay_summary_url(("1000",)),
        response_class=ResponseClass.API,
        normalized=True,
    )
    fetched_t = await adapter_t.fetch(ctx_t, plan_t)
    t_rows = 0
    for item in fetched_t:
        async for name, batch in adapter_t.normalize(ctx_t, source_targets, item):
            assert name == BIOACTIVITY_TARGET_LINKS
            t_rows += batch.num_rows
    assert t_rows == 1


def test_declared_record_sets_and_names() -> None:
    """Adapter declares all six M4a record sets with singular `_id` prefixes."""
    assert set(PubchemAdapter.record_sets) == {
        COMPOUNDS,
        ANNOTATIONS,
        "pubchem.annotation_compound_links",
        BIOACTIVITIES,
        BIOACTIVITY_COMPOUND_LINKS,
        "pubchem.bioactivity_summaries",
        BIOACTIVITY_TARGET_LINKS,
    }
    assert PubchemAdapter.record_sets[BIOACTIVITIES].tier == "exact"
    assert PubchemAdapter.record_sets[COMPOUNDS].selected_by == "cid"


def test_response_parser_error_paths() -> None:
    """Malformed JSON, dates, floats, headings, compounds, and assays raise errors."""
    with pytest.raises(UpstreamError):
        parse_headings_list(b"\xff\xfe")
    with pytest.raises(UpstreamError):
        parse_headings_list(b"{not json")
    with pytest.raises(UpstreamError):
        parse_headings_list(b"[]")
    with pytest.raises(UpstreamError):
        parse_headings_list(b'{"InformationList": {"Annotation": "bad"}}')
    with pytest.raises(UpstreamError):
        parse_headings_list(b'{"InformationList": {"Annotation": [{"Heading": ""}]}}')
    with pytest.raises(UpstreamError):
        parse_compound_dates(b'{"InformationList": {"Information": [{"CID": 0}]}}')
    with pytest.raises(UpstreamError):
        parse_compound_dates(
            json.dumps(
                {
                    "InformationList": {
                        "Information": [
                            {
                                "CID": 2244,
                                "CreationDate": {"Year": 2020, "Month": 2, "Day": 31},
                            }
                        ]
                    }
                }
            ).encode()
        )
    with pytest.raises(UpstreamError):
        parse_compound_dates(
            json.dumps(
                {
                    "InformationList": {
                        "Information": [
                            {
                                "CID": 2244,
                                "CreationDate": {"Year": "bad", "Month": 1, "Day": 1},
                            }
                        ]
                    }
                }
            ).encode()
        )
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"\xff\xfe")
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"OtherCol\n1\n")
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"CID,MolecularFormula\n0,CH4\n")
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"CID,MolecularFormula,XLogP\n1,CH4,nan\n")
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"CID,MolecularFormula,XLogP\n1,CH4,abc\n")
    with pytest.raises(UpstreamError):
        parse_compounds_csv(b"CID,MolecularFormula,Charge\n1,CH4,abc\n")
    with pytest.raises(UpstreamError):
        parse_heading_page(
            json.dumps(
                {"Annotations": {"Page": 2, "TotalPages": 1, "Annotation": []}}
            ).encode(),
            heading="LogP",
            heading_type="Compound",
        )
    with pytest.raises(UpstreamError):
        parse_heading_page(
            json.dumps(
                {
                    "Annotations": {
                        "Page": 1,
                        "TotalPages": 1,
                        "Annotation": [{"ANID": -1, "SourceName": "HSDB"}],
                    }
                }
            ).encode(),
            heading="LogP",
            heading_type="Compound",
        )
    with pytest.raises(UpstreamError):
        parse_heading_page(
            json.dumps(
                {
                    "Annotations": {
                        "Page": 1,
                        "TotalPages": 1,
                        "Annotation": [
                            {
                                "ANID": 1,
                                "SourceName": "HSDB",
                                "LinkedRecords": {"CID": [0]},
                            }
                        ],
                    }
                }
            ).encode(),
            heading="LogP",
            heading_type="Compound",
        )
    with pytest.raises(UpstreamError):
        parse_assay_summaries(
            json.dumps({"AssaySummaries": {"AssaySummary": [{"AID": 0}]}}).encode()
        )
    with pytest.raises(UpstreamError):
        parse_listkey(b"{}")
    assert parse_listkey(b'{"ListKey": "top-level"}') == "top-level"
    with pytest.raises(UpstreamError):
        parse_assay_csv(b"BadCol\n1\n", aid="1", version=1, revision=1)
    with pytest.raises(UpstreamError):
        parse_assay_csv(
            b"PUBCHEM_RESULT_TAG,PUBCHEM_SID\n0,10\n", aid="1", version=1, revision=1
        )
    with pytest.raises(UpstreamError):
        parse_assay_csv(
            b"PUBCHEM_RESULT_TAG,PUBCHEM_SID\n1,0\n", aid="1", version=1, revision=1
        )


@pytest.mark.anyio
async def test_cheaper_path_multipage_heading_and_undated_compound() -> None:
    """Named headings pick cheaper path; multipage headings and undated CIDs work."""
    # Two named compounds, one 2-page heading: 2 <= 2 chooses heading pages.
    source_heading_path = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "cheaper-heading"
version = "1"

[[source]]
id = "pubchem"

[source.select.public]
since = 2000-01-01

[source.select.compounds]
ids = ["2244", "3672"]
headings = ["LogP"]
""",
    )
    dates_undated = json.dumps(
        {
            "InformationList": {
                "Information": [
                    {
                        "CID": 2244,
                        "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                    },
                    {"CID": 3672},
                ]
            }
        }
    ).encode()
    csv_3672 = (
        b"CID,MolecularFormula,MolecularWeight,SMILES,ConnectivitySMILES,"
        b"InChI,InChIKey,ExactMass,XLogP,TPSA,Complexity,Charge,"
        b"HBondDonorCount,HBondAcceptorCount,RotatableBondCount,HeavyAtomCount\n"
        b'3672,C13H18O2,206.28,"CC(C)Cc1ccc(C(C)C(=O)O)cc1","CC(C)Cc1ccc(C(C)C(=O)O)cc1",'
        b'"InChI=1S/C13H18O2/c1-9(2)8-11-4-6-12(7-5-11)10(3)13(14)15/h4-7,9-10H,8H2,1-3H3,(H,14,15)",'
        b"HEFNNWSXXWATRW-UHFFFAOYSA-N,206.13067981,3.5,37.3,203.0,0,1,2,4,15\n"
    )
    page1_2 = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 2,
                "Annotation": [
                    {
                        "ANID": 1,
                        "SourceName": "HSDB",
                        "Data": [{"Value": {"StringWithMarkup": [{"String": "1.19"}]}}],
                        "LinkedRecords": {"CID": [2244]},
                    }
                ],
            }
        }
    ).encode()
    page2_2 = json.dumps(
        {"Annotations": {"Page": 2, "TotalPages": 2, "Annotation": []}}
    ).encode()
    ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            (COMPOUND_DATES_URL, compound_batch_body(("2244", "3672"))): dates_undated,
            (COMPOUND_PROPERTY_URL, compound_batch_body(("3672",))): csv_3672,
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244",)),
            ): COMPOUNDS_CSV_SAMPLE,
            heading_page_url("LogP", "Compound", 1): page1_2,
            heading_page_url("LogP", "Compound", 2): page2_2,
            compound_pugview_url("2244"): json.dumps(
                {"Record": {"Reference": [], "Section": []}}
            ).encode(),
        },
    )
    adapter = PubchemAdapter()
    pin = Pin(kind="rolling", as_of=None, release=None)
    plan = await adapter.plan(ctx, source_heading_path, pin)
    # CID 3672 is genuinely undated -> excluded as undated under window!
    assert plan.excluded is not None
    assert plan.excluded.undated == 1
    assert plan.missing == {"3672": "outside_window"}
    # Only 1 surviving named CID (2244) < 2 heading pages -> chooses per-CID PUG-View!
    assert any(req.url == compound_pugview_url("2244") for req in plan.requests)

    # Multipage whole heading with linked_compounds = true reads page 2 cleanly.
    source_whole_2p = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "whole-2page"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = ["LogP"]
""",
    )
    ctx2 = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            heading_page_url("LogP", "Compound", 1): page1_2,
            heading_page_url("LogP", "Compound", 2): page2_2,
            (COMPOUND_DATES_URL, compound_batch_body(("2244",))): json.dumps(
                {
                    "InformationList": {
                        "Information": [
                            {
                                "CID": 2244,
                                "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                            }
                        ]
                    }
                }
            ).encode(),
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244",)),
            ): COMPOUNDS_CSV_SAMPLE,
        },
    )
    adapter2 = PubchemAdapter()
    plan2 = await adapter2.plan(ctx2, source_whole_2p, pin)
    assert len(plan2.requests) == 3
    fetched2 = await adapter2.fetch(ctx2, plan2)
    rows_by_rs: dict[str, int] = {}
    for item in fetched2:
        async for rs, batch in adapter2.normalize(ctx2, source_whole_2p, item):
            rows_by_rs[rs] = rows_by_rs.get(rs, 0) + batch.num_rows
    assert rows_by_rs[COMPOUNDS] == 1
    assert rows_by_rs[ANNOTATIONS] == 1


@pytest.mark.anyio
async def test_pointer_with_num_rows_and_prefetch_reuse() -> None:
    """`ExternalTableNumRows` pointers classify true; heading pages fetch once."""
    assert PubchemAdapter.normalize_version == 3
    pointer_page = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 2,
                "Annotation": [
                    {
                        "ANID": 10,
                        "SourceName": "HSDB",
                        "Data": [
                            {
                                "Value": {
                                    "ExternalTableName": "epapest",
                                    "ExternalTableNumRows": 4,
                                }
                            }
                        ],
                        "LinkedRecords": {"CID": [2244]},
                    }
                ],
            }
        }
    ).encode()
    page2 = json.dumps(
        {"Annotations": {"Page": 2, "TotalPages": 2, "Annotation": []}}
    ).encode()

    parsed = parse_heading_page(pointer_page, heading="LogP", heading_type="Compound")
    assert parsed.annotations[0].is_pointer is True
    assert parsed.annotations[0].external_table_name == "epapest"

    class _CountingContext(FakeContext):
        def __init__(
            self,
            *,
            hosts: tuple[str, ...],
            answers: Mapping[str | tuple[str, bytes], bytes],
        ) -> None:
            super().__init__(hosts=hosts, answers=answers)
            self.api_urls: list[str] = []

        @override
        async def read_api(
            self,
            request: PlannedRequest | str,
            *,
            body: bytes | None = None,
            content_type: str | None = None,
        ) -> Retrieved:
            url = request.url if isinstance(request, PlannedRequest) else request
            self.api_urls.append(url)
            return await super().read_api(request, body=body, content_type=content_type)

    source_whole = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "prefetch-reuse"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = ["LogP"]
""",
    )
    ctx = _CountingContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            heading_page_url("LogP", "Compound", 1): pointer_page,
            heading_page_url("LogP", "Compound", 2): page2,
            (COMPOUND_DATES_URL, compound_batch_body(("2244",))): json.dumps(
                {
                    "InformationList": {
                        "Information": [
                            {
                                "CID": 2244,
                                "CreationDate": {"Year": 2005, "Month": 3, "Day": 25},
                            }
                        ]
                    }
                }
            ).encode(),
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244",)),
            ): COMPOUNDS_CSV_SAMPLE,
        },
    )
    adapter = PubchemAdapter()
    pin = Pin(kind="rolling", as_of=None, release=None)
    plan = await adapter.plan(ctx, source_whole, pin)
    fetched = await adapter.fetch(ctx, plan)
    assert len(fetched) == len(plan.requests)
    # Each heading page URL must be fetched once total across plan() + fetch().
    p1_url = heading_page_url("LogP", "Compound", 1)
    p2_url = heading_page_url("LogP", "Compound", 2)
    assert ctx.api_urls.count(p1_url) == 1
    assert ctx.api_urls.count(p2_url) == 1


def test_shipped_registry_covers_2026_12_09_pubchem_depositors() -> None:
    """Expanded `registry.toml` assigns verified licenses and leaves unlisted safe."""
    from provsnap._core.licensing import UNVERIFIED, assign_license  # noqa: PLC0415

    raw = files("provsnap").joinpath("licenses", "registry.toml").read_bytes()
    registry, _ = read_registry(raw)
    assert registry.version == "2026-12-09"
    expected = {
        "25955": "CC0-1.0",
        "12011": "CC0-1.0",
        "ChEBI": "CC-BY-4.0",
        "LipidMAPS": "CC-BY-4.0",
        "30850": "CC-BY-4.0",
        "15308": "CC-BY-SA-4.0",
        "26953": "CC-BY-NC-4.0",
        "28620": "CC-BY-NC-ND-4.0",
        "14181": "CC-BY-NC-SA-3.0-IGO",
        "24595": "CC-BY-NC-SA-3.0-IGO",
        "11943": "LicenseRef-us-government-public-domain",
        "11941": "LicenseRef-us-government-public-domain",
        "23224": "LicenseRef-us-government-public-domain",
        "26841": "LicenseRef-us-government-public-domain",
        "27179": "LicenseRef-us-government-public-domain",
        "NIST": UNVERIFIED,
        "11944": UNVERIFIED,
    }
    for dsn, lic in expected.items():
        for rs in (ANNOTATIONS, "pubchem.annotation_compound_links"):
            assigned = assign_license(registry, rs, [{"source_dsn": dsn}])
            assert assigned.license == lic, (rs, dsn)


def test_assay_summary_and_csv_preserve_experimental_and_result_metadata() -> None:
    """Assay summary and CSV parsers preserve experimental and TID metadata."""
    from provsnap.sources.pubchem.responses import (  # noqa: PLC0415
        parse_assay_csv,
        parse_assay_summaries,
    )

    summary_bytes = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1798641,
                        "SourceName": "BindingDB",
                        "SourceID": "BindingDB_2930_1",
                        "Name": "CA Inhibition Assay",
                        "Method": "confirmatory",
                        "Version": 3,
                        "Revision": 1,
                        "HasScore": False,
                        "NumberOfTIDs": 6,
                        "SIDCountAll": 11,
                        "CIDCountAll": 11,
                        "CIDCountActive": 10,
                        "Description": [
                            "Stopped-flow CO2 hydration.",
                            "Phenol red 557 nm.",
                        ],
                        "Protocol": ["1. Buffer pH 7.4", "2. Incubate 15 min"],
                        "Comment": ["Active threshold <= 10 uM."],
                        "LastDataChange": {"Year": 2024, "Month": 5, "Day": 1},
                        "Target": [{"Accession": "P00915", "Name": "CA1"}],
                    }
                ]
            }
        }
    ).encode("utf-8")
    summaries = parse_assay_summaries(summary_bytes)
    s = summaries["1798641"]
    assert s.source_id == "BindingDB_2930_1"
    assert s.description == "Stopped-flow CO2 hydration.\nPhenol red 557 nm."
    assert s.protocol == "1. Buffer pH 7.4\n2. Incubate 15 min"
    assert s.comment == "Active threshold <= 10 uM."
    assert s.has_score is False
    assert s.number_of_tids == 6
    assert s.cid_count == 11
    assert s.active_cid_count == 10

    csv_bytes = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_EXT_DATASOURCE_SMILES,"
        b"PUBCHEM_ACTIVITY_OUTCOME,PUBCHEM_ACTIVITY_SCORE,PUBCHEM_ACTIVITY_URL,"
        b"PUBCHEM_ASSAYDATA_COMMENT,Standard Type,PubChem Standard Value,Ki,"
        b"Target Accession(s)\n"
        b"RESULT_TYPE,,,,,,,,STRING,FLOAT,FLOAT,TARGET_NCBI_PROTEIN_ACCESSION\n"
        b"RESULT_DESCR,,,,,,,,Standardized type,uM value,Raw Ki,Target acc\n"
        b"RESULT_UNIT,,,,,,,,,MICROMOLAR,NANOMOLAR,\n"
        b"RESULT_IS_ACTIVE_CONCENTRATION,,,,,,,,,1,,\n"
        b"1,56464634,1983,CC(=O)Nc1ccc(O)cc1,Active,80,https://bindingdb.org/x,"
        b"ok,Ki,10.2,10200,P00915\n"
    )
    rows, links = parse_assay_csv(csv_bytes, aid="1798641", version=3, revision=1)
    assert len(rows) == 1
    assert len(links) == 1
    row = rows[0]
    assert row.depositor_smiles == "CC(=O)Nc1ccc(O)cc1"
    assert row.activity_url == "https://bindingdb.org/x"
    meta = json.loads(row.result_metadata)
    assert meta["PubChem Standard Value"]["unit"] == "MICROMOLAR"
    assert meta["PubChem Standard Value"]["is_active_concentration"] == "1"
    assert meta["Ki"]["unit"] == "NANOMOLAR"
    assert meta["Target Accession(s)"]["type"] == "TARGET_NCBI_PROTEIN_ACCESSION"


@pytest.mark.anyio
async def test_assay_direct_dsn_resolution() -> None:
    """BioAssays whose summary `SourceName` is already a listed DSN resolve to it."""
    source_table = (
        b"Source Name,DSN\n"
        b"National Center for Advancing Translational Sciences (NCATS),NCGC\n"
        b"EPA ToxCast,30476\n"
    )
    summary_json = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1727,
                        "Version": 1,
                        "Revision": 1,
                        "SourceName": "NCGC",
                        "Name": "EGFR confirmation",
                        "LastDataChange": {"Year": 2024, "Month": 5, "Day": 1},
                        "Target": [{"Accession": "P00533", "Name": "EGFR"}],
                    }
                ]
            }
        }
    ).encode("utf-8")
    assay_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,Potency\n"
        b"RESULT_TYPE,,,,,FLOAT\n"
        b"RESULT_UNIT,,,,,MICROMOLAR\n"
        b"1,100,2244,Active,80,1.5\n"
    )
    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "ncgc-direct-dsn"
version = "1"

[[source]]
id = "pubchem"

[source.select.assays]
ids = ["1727"]
""",
    )
    ctx = FakeContext(
        hosts=PubchemAdapter.hosts,
        answers={
            SOURCE_TABLE_URL: source_table,
            assay_summary_url(("1727",)): summary_json,
            assay_csv_url("1727", 1, 1): assay_csv,
        },
    )
    adapter = PubchemAdapter()
    pin = Pin(kind="rolling", as_of=None, release=None)
    plan = await adapter.plan(ctx, source, pin)
    fetched = await adapter.fetch(ctx, plan)
    seen_dsns: list[str | None] = []
    for item in fetched:
        async for rs, batch in adapter.normalize(ctx, source, item):
            if rs == BIOACTIVITIES:
                seen_dsns.extend(batch.column("source_dsn").to_pylist())
    assert seen_dsns == ["NCGC"]

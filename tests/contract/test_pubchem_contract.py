# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Contract suite tests for `PubchemAdapter` via `provsnap.testing.check_adapter`."""

import json
from importlib.resources import files

import pytest

from provsnap._core.licensing import read_registry
from provsnap._core.recipe import AnnotationLabels, Listed, annotation_labels
from provsnap.sources.pubchem import PubchemAdapter
from provsnap.sources.pubchem.adapter import (
    COMPOUND_DATES_URL,
    COMPOUND_PROPERTY_URL,
    HEADINGS_LIST_URL,
    SOURCE_TABLE_URL,
    assay_csv_url,
    assay_summary_url,
    compound_batch_body,
    compound_pugview_url,
    heading_page_url,
)
from provsnap.sources.pubchem.responses import parse_source_table
from provsnap.testing import Scenario, check_adapter

SOURCE_TABLE_CSV = (
    b"Source Name,DSN,Category\n"
    b"HSDB,11933,Government\n"
    b"DrugBank,DrugBank,Curated\n"
    b"ChEMBL,ChEMBL,Curated\n"
    b"NCGC,NCGC,Government\n"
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

COMPOUNDS_CSV_2244 = (
    b"CID,MolecularFormula,MolecularWeight,SMILES,ConnectivitySMILES,"
    b"InChI,InChIKey,ExactMass,XLogP,TPSA,Complexity,Charge,"
    b"HBondDonorCount,HBondAcceptorCount,RotatableBondCount,HeavyAtomCount\n"
    b'2244,C9H8O4,180.16,"CC(=O)OC1=CC=CC=C1C(=O)O","CC(=O)OC1=CC=CC=C1C(=O)O",'
    b'"InChI=1S/C9H8O4/c1-6(10)13-8-5-3-2-4-7(8)9(11)12/h2-5H,1H3,(H,11,12)",'
    b"BSYNRYMUTXBXSQ-UHFFFAOYSA-N,180.04225873,1.2,63.6,212.5,0,1,4,3,13\n"
)

DATES_2244 = json.dumps(
    {
        "InformationList": {
            "Information": [
                {"CID": 2244, "CreationDate": {"Year": 2005, "Month": 3, "Day": 25}}
            ]
        }
    }
).encode("utf-8")

DATES_2244_3672_MISSING = json.dumps(
    {
        "InformationList": {
            "Information": [
                {"CID": 2244, "CreationDate": {"Year": 2005, "Month": 3, "Day": 25}},
                {"CID": 3672, "CreationDate": {"Year": 2024, "Month": 7, "Day": 1}},
                {"CID": 999999999},
            ]
        }
    }
).encode("utf-8")


def _labels() -> AnnotationLabels:
    data = files("provsnap").joinpath("licenses", "registry.toml").read_bytes()
    registry, reference = read_registry(data)
    return annotation_labels(registry, reference)


@pytest.mark.anyio
async def test_contract_whole_headings_with_linked_compounds_and_labels() -> None:
    """Whole headings with license label filter, (Complete) variant, and linked CIDs."""
    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "pubchem-headings-contract"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = [
  { heading = "Caco2 Permeability", labels = ["CC-BY-NC-4.0"] },
  "Solubility",
]
""",
        labels=_labels(),
    )
    caco2_page = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 100,
                        "SourceName": "DrugBank",
                        "Data": [{"Value": {"StringWithMarkup": [{"String": "0.89"}]}}],
                        "LinkedRecords": {"CID": [2244]},
                    },
                    {
                        "ANID": 101,
                        "SourceName": "HSDB",
                        "Data": [
                            {"Value": {"StringWithMarkup": [{"String": "filtered"}]}}
                        ],
                        "LinkedRecords": {"CID": [999999999]},
                    },
                ],
            }
        }
    ).encode()
    sol_page = json.dumps(
        {
            "Annotations": {
                "Page": 1,
                "TotalPages": 1,
                "Annotation": [
                    {
                        "ANID": 200,
                        "SourceName": "HSDB",
                        "Data": [
                            {"Value": {"StringWithMarkup": [{"String": "3 mg/mL"}]}}
                        ],
                        "LinkedRecords": {"CID": [2244]},
                    }
                ],
            }
        }
    ).encode()
    sol_complete_page = json.dumps(
        {"Annotations": {"Page": 1, "TotalPages": 1, "Annotation": []}}
    ).encode()

    scenario = Scenario(
        source=source,
        releases=None,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            heading_page_url("Caco2 Permeability", "Compound", 1): caco2_page,
            heading_page_url("Solubility", "Compound", 1): sol_page,
            heading_page_url("Solubility (Complete)", "Compound", 1): sol_complete_page,
            (COMPOUND_DATES_URL, compound_batch_body(("2244",))): DATES_2244,
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244",)),
            ): COMPOUNDS_CSV_2244,
        },
    )
    assert await check_adapter(PubchemAdapter, scenario) == []


@pytest.mark.anyio
async def test_contract_named_compounds_with_window_and_all_headings() -> None:
    """Named compounds with date window, missing CID, and `all_headings = true`."""
    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "pubchem-named-window-contract"
version = "1"

[[source]]
id = "pubchem"

[source.select.public]
since = 2000-01-01
before = 2020-01-01

[source.select.compounds]
ids = ["2244", "3672", "999999999"]
all_headings = true
""",
    )
    pugview_2244 = json.dumps(
        {
            "Record": {
                "Reference": [{"ReferenceNumber": 1, "ANID": 55, "SourceName": "HSDB"}],
                "Section": [
                    {
                        "TOCHeading": "LogP",
                        "Information": [
                            {
                                "ReferenceNumber": 1,
                                "Value": {"StringWithMarkup": [{"String": "1.19"}]},
                            }
                        ],
                    }
                ],
            }
        }
    ).encode()

    scenario = Scenario(
        source=source,
        releases=None,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            HEADINGS_LIST_URL: HEADINGS_JSON,
            (
                COMPOUND_DATES_URL,
                compound_batch_body(("2244", "3672", "999999999")),
            ): DATES_2244_3672_MISSING,
            (
                COMPOUND_PROPERTY_URL,
                compound_batch_body(("2244",)),
            ): COMPOUNDS_CSV_2244,
            compound_pugview_url("2244"): pugview_2244,
        },
        omitted={"3672": "outside_window", "999999999": "not_found"},
    )
    assert await check_adapter(PubchemAdapter, scenario) == []


@pytest.mark.anyio
async def test_contract_bioassays_with_source_filter_and_version_pin() -> None:
    """Version-pinned BioAssays with depositor DSN filtering and targets."""
    listed = Listed(pubchem_sources=parse_source_table(SOURCE_TABLE_CSV))
    source = Scenario.source_from_recipe(
        PubchemAdapter,
        """\
name = "pubchem-assays-contract"
version = "1"

[[source]]
id = "pubchem"

[source.select.assays]
ids = ["1000", "2000", "999999"]
sources = { exclude = ["ChEMBL"] }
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
                        "Version": 3,
                        "Revision": 2,
                        "SIDCountAll": 10,
                        "LastDataChange": {"Year": 2022, "Month": 4, "Day": 20},
                        "Target": [{"Accession": "P00533", "Name": "EGFR"}],
                    },
                    {
                        "AID": 2000,
                        "SourceName": "ChEMBL",
                        "Method": "Confirmatory",
                        "Version": 1,
                        "Revision": 1,
                        "SIDCountAll": 5,
                    },
                ]
            }
        }
    ).encode()
    assay_csv = (
        b"PUBCHEM_RESULT_TAG,PUBCHEM_SID,PUBCHEM_CID,PUBCHEM_ACTIVITY_OUTCOME,"
        b"PUBCHEM_ACTIVITY_SCORE,Potency_uM\n"
        b"RESULT_TYPE,,,,,FLOAT\n"
        b"1,5001,2244,Active,90,0.45\n"
    )
    scenario = Scenario(
        source=source,
        releases=None,
        answers={
            SOURCE_TABLE_URL: SOURCE_TABLE_CSV,
            assay_summary_url(("1000", "2000", "999999")): summary_json,
            assay_csv_url("1000", 3, 2): assay_csv,
        },
    )
    assert await check_adapter(PubchemAdapter, scenario) == []

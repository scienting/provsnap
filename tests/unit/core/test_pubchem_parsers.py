# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `provsnap._core.pubchem_parsers` (ADR 0004, ADR 0027, ADR 0035)."""

import json

import pytest

from provsnap._core.licensing import CONFLICT
from provsnap._core.pubchem_parsers import (
    flag_chembl_duplicates,
    merge_annotations_by_compound,
    parse_annotation_value,
)


@pytest.mark.parametrize(
    ("heading", "text", "value", "unit", "relation", "temp", "rule"),
    [
        (
            "Solubility",
            "3.3 mg/mL at 25 °C",
            3.3,
            "mg/mL",
            "=",
            25.0,
            "solubility.numeric_unit",
        ),
        (
            "Solubility (Complete)",
            "< 100 mg/L at 20 deg C",
            100.0,
            "mg/L",
            "<",
            20.0,
            "solubility.numeric_unit",
        ),
        (
            "Solubility",
            "Practically insoluble in water",
            0.0,
            "qualitative",
            "=",
            None,
            "solubility.qualitative_insoluble",
        ),
        (
            "LogP",
            "log Kow = 1.19",
            1.19,
            "log10_partition_ratio",
            "=",
            None,
            "logp.numeric",
        ),
        ("LogP", "-0.45", -0.45, "log10_partition_ratio", "=", None, "logp.numeric"),
        (
            "Dissociation Constants",
            "pKa = 3.49 at 25 C",
            3.49,
            "pKa",
            "=",
            25.0,
            "pka.numeric",
        ),
        (
            "Caco2 Permeability",
            "1.5 x 10^-5 cm/s",
            1.5e-5,
            "cm/s",
            "=",
            None,
            "caco2.scientific",
        ),
        (
            "Caco2 Permeability",
            ">= 20.5 nm/s",
            20.5,
            "nm/s",
            ">=",
            None,
            "caco2.numeric_unit",
        ),
        (
            "Toxicity Summary",
            "LD50 Oral rat = 200 mg/kg",
            200.0,
            "mg/kg",
            "=",
            None,
            "toxicity.ld50",
        ),
        (
            "Acute Effects",
            "LC50 inhalation > 15 mg/L",
            15.0,
            "mg/L",
            ">",
            None,
            "toxicity.lc50",
        ),
        ("Solubility", "", None, None, None, None, "unparsed"),
        ("Solubility", "miscible with ethanol", None, None, None, None, "unparsed"),
        ("LogP", "no value reported", None, None, None, None, "unparsed"),
        ("Dissociation Constants", "weak acid", None, None, None, None, "unparsed"),
        ("Caco2 Permeability", "high permeability", None, None, None, None, "unparsed"),
        ("Toxicity", "irritant to eyes", None, None, None, None, "unparsed"),
        ("ATC Code", "N02BA01", None, None, None, None, "unparsed"),
    ],
)
def test_parse_annotation_value_covers_drug_design_headings(  # noqa: PLR0913 - parametrized table
    *,
    heading: str,
    text: str,
    value: float | None,
    unit: str | None,
    relation: str | None,
    temp: float | None,
    rule: str,
) -> None:
    """Each supported drug-design heading parses deterministically."""
    parsed = parse_annotation_value(heading, text)
    if value is None:
        assert parsed.value is None
    else:
        assert parsed.value == pytest.approx(value)
    assert parsed.unit == unit
    assert parsed.relation == relation
    assert parsed.temperature_c == temp
    assert parsed.parser_rule == rule


def test_merge_annotations_prefers_complete_hsdb_and_marks_license_conflicts() -> None:
    """`(Complete)` HSDB items replace plain ones; license collisions conflict."""
    annotations = [
        {
            "_id": "pubchem.annotation:10:Compound:Solubility",
            "anid": 10,
            "heading": "Solubility",
            "heading_type": "Compound",
            "source_dsn": "11933",
            "value_text": "truncated hsdb",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
        {
            "_id": "pubchem.annotation:10:Compound:Solubility%20%28Complete%29",
            "anid": 10,
            "heading": "Solubility (Complete)",
            "heading_type": "Compound",
            "source_dsn": "11933",
            "value_text": "full hsdb solubility data",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
        {
            "_id": "pubchem.annotation:20:Compound:Solubility",
            "anid": 20,
            "heading": "Solubility",
            "heading_type": "Compound",
            "source_dsn": "DrugBank",
            "value_text": "3.3 mg/mL",
            "_license": "CC-BY-NC-4.0",
            "_license_rule": ["pubchem.annotations.drugbank"],
        },
    ]
    links = [
        {
            "annotation_id": "pubchem.annotation:10:Compound:Solubility",
            "cid": "2244",
        },
        {
            "annotation_id": (
                "pubchem.annotation:10:Compound:Solubility%20%28Complete%29"
            ),
            "cid": "2244",
        },
        {
            "annotation_id": "pubchem.annotation:20:Compound:Solubility",
            "cid": "2244",
        },
        # Single-license compound (no conflict)
        {
            "annotation_id": (
                "pubchem.annotation:10:Compound:Solubility%20%28Complete%29"
            ),
            "cid": "3672",
        },
        # Orphan link (ignored)
        {
            "annotation_id": "pubchem.annotation:999:Compound:Solubility",
            "cid": "9999",
        },
    ]
    merged = merge_annotations_by_compound(annotations, links)
    by_cid = {row["cid"]: row for row in merged}
    assert set(by_cid) == {"2244", "3672"}

    # CID 2244 preferred Complete over plain HSDB, and HSDB + DrugBank -> CONFLICT.
    row_2244 = by_cid["2244"]
    assert row_2244["complete_preferred"] is True
    assert row_2244["annotation_count"] == 2
    assert json.loads(str(row_2244["value_texts_json"])) == [
        "full hsdb solubility data",
        "3.3 mg/mL",
    ]
    assert row_2244["_license"] == CONFLICT
    assert row_2244["_license_rule"] == [
        "derived.pubchem_merge_compounds.license_conflict"
    ]

    # CID 3672 had only HSDB -> preserves exact license & rule.
    row_3672 = by_cid["3672"]
    assert row_3672["complete_preferred"] is False
    assert row_3672["_license"] == "LicenseRef-us-government-public-domain"
    assert row_3672["_license_rule"] == ["pubchem.annotations.hsdb"]


def test_flag_chembl_duplicates_flags_depositor_and_overlap_aids() -> None:
    """ChEMBL rows and overlapping AIDs are flagged while preserving licenses."""
    rows = [
        {
            "_id": "pubchem.bioactivity:1000:2.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "1000",
            "sid": "101",
            "source_name": "ChEMBL",
            "source_dsn": "ChEMBL",
            "activity_outcome": "Active",
            "_license": "CC-BY-SA-3.0",
            "_license_rule": ["pubchem.bioactivities.chembl"],
        },
        {
            "_id": "pubchem.bioactivity:2000:1.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "2000",
            "sid": "202",
            "source_name": "NCGC",
            "source_dsn": "NCGC",
            "activity_outcome": "Active",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.bioactivities.ncgc"],
        },
        {
            "_id": "pubchem.bioactivity:3000:1.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "3000",
            "sid": "303",
            "source_name": "NCGC",
            "source_dsn": "NCGC",
            "activity_outcome": "Inactive",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.bioactivities.ncgc"],
        },
    ]
    flagged = flag_chembl_duplicates(rows, chembl_aids=frozenset({"2000"}))
    by_aid = {r["aid"]: r for r in flagged}
    assert by_aid["1000"]["is_chembl_duplicate"] is True
    assert by_aid["1000"]["duplicate_reason"] == "chembl_depositor"
    assert by_aid["1000"]["_license"] == "CC-BY-SA-3.0"
    assert by_aid["2000"]["is_chembl_duplicate"] is True
    assert by_aid["2000"]["duplicate_reason"] == "chembl_overlap_aid"
    assert by_aid["3000"]["is_chembl_duplicate"] is False
    assert by_aid["3000"]["duplicate_reason"] is None

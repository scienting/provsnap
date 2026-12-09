# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the license registry that provsnap ships, `licenses/registry.toml`.

The registry is read as the run reads it, through `read_registry`, and each
record set's license is assigned through `assign_license` (ADR 0030).
"""

import datetime as dt
import tomllib
from importlib.resources import files

import pytest

from provsnap._core.licensing import UNVERIFIED, assign_license, read_registry

REGISTRY = files("provsnap").joinpath("licenses", "registry.toml").read_bytes()
POLICY = "https://www.rcsb.org/pages/usage-policy"
FIXTURE_README = (
    "https://github.com/scienting/provsnap/blob/main/"
    "src/provsnap/sources/fixture/data/README.md"
)
PDB = ["rcsb.entries", "rcsb.files", "rcsb.ligands", "rcsb.polymer_entities"]
FIXTURE = ["fixture.items", "fixture.notes"]
PUBCHEM = [
    "pubchem.annotation_compound_links",
    "pubchem.annotations",
    "pubchem.bioactivities",
    "pubchem.bioactivity_compound_links",
    "pubchem.bioactivity_summaries",
    "pubchem.bioactivity_target_links",
    "pubchem.compounds",
]
HUGGINGFACE = [
    "huggingface.files",
    "huggingface.repositories",
]
CHEMBL = ["chembl.query"]


def test_the_registry_is_read_as_a_run_reads_it() -> None:
    """It loads, with its version and the digest of its bytes."""
    registry, reference = read_registry(REGISTRY)
    assert reference.version == "2026-12-09"
    assert reference.sha256.startswith("sha256:")
    assert sorted(registry.columns) == sorted(
        [*CHEMBL, *FIXTURE, *HUGGINGFACE, *PDB, *PUBCHEM]
    )


def test_cc0_has_its_four_facts() -> None:
    """Redistribution and commercial use allowed; no share-alike, no attribution."""
    document = tomllib.loads(REGISTRY.decode())
    assert document["licenses"]["CC0-1.0"] == {
        "redistribution": "allowed",
        "commercial_use": "allowed",
        "share_alike": "not_required",
        "attribution": "not_required",
    }
    assert document["share_alike_compatible"] == []


@pytest.mark.parametrize("record_set", [*PDB, *FIXTURE])
def test_each_shipped_record_set_is_cc0_by_one_rule(record_set: str) -> None:
    """A record set without a key column has one rule for all its records."""
    registry, _ = read_registry(REGISTRY)
    assignment = assign_license(registry, record_set, [{}])
    assert assignment.license == "CC0-1.0"
    assert assignment.rules == (f"{record_set}.cc0",)


def test_pubchem_record_sets_assign_dsn_keyed_licenses_and_unverified_fallback() -> (
    None
):
    """PubChem compounds are US public domain; annotations and assays key on DSN."""
    registry, _ = read_registry(REGISTRY)
    comp = assign_license(registry, "pubchem.compounds", [{}])
    assert comp.license == "LicenseRef-us-government-public-domain"

    wiki = assign_license(registry, "pubchem.annotations", [{"source_dsn": "23756"}])
    assert wiki.license == "CC0-1.0"
    drugbank = assign_license(
        registry, "pubchem.annotations", [{"source_dsn": "DrugBank"}]
    )
    assert drugbank.license == "CC-BY-NC-4.0"
    chembl_bio = assign_license(
        registry, "pubchem.bioactivities", [{"source_dsn": "ChEMBL"}]
    )
    assert chembl_bio.license == "CC-BY-SA-3.0"
    iuphar_bio = assign_license(
        registry, "pubchem.bioactivities", [{"source_dsn": "IUPHAR-DB"}]
    )
    assert iuphar_bio.license == "CC-BY-SA-4.0"
    pathbank = assign_license(
        registry, "pubchem.annotations", [{"source_dsn": "23574"}]
    )
    assert pathbank.license == "ODbL-1.0"
    string_db = assign_license(
        registry, "pubchem.annotations", [{"source_dsn": "26594"}]
    )
    assert string_db.license == "CC-BY-4.0"
    unknown_dsn = assign_license(
        registry, "pubchem.annotations", [{"source_dsn": "SRMLSC"}]
    )
    assert unknown_dsn.license == UNVERIFIED


def test_pubchem_companion_record_sets_mirror_parent_dsn_rules() -> None:
    """Link tables share every verified DSN rule with their parent record set."""
    rules = tomllib.loads(REGISTRY.decode())["rules"]

    def _dsn_map(record_set: str) -> dict[str, tuple[str, str, dt.date]]:
        return {
            rule["match"]["source_dsn"]: (
                rule["license"],
                rule["statement_url"],
                rule["checked_on"],
            )
            for rule in rules.values()
            if rule["record_set"] == record_set
        }

    ann = _dsn_map("pubchem.annotations")
    assert len(ann) >= 85
    assert _dsn_map("pubchem.annotation_compound_links") == ann

    bio = _dsn_map("pubchem.bioactivities")
    assert len(bio) >= 8
    assert _dsn_map("pubchem.bioactivity_compound_links") == bio
    assert _dsn_map("pubchem.bioactivity_summaries") == bio
    assert _dsn_map("pubchem.bioactivity_target_links") == bio


@pytest.mark.parametrize("record_set", HUGGINGFACE)
@pytest.mark.parametrize(
    "spdx_id",
    [
        "Apache-2.0",
        "BSD-3-Clause",
        "CC-BY-4.0",
        "CC-BY-NC-4.0",
        "CC-BY-NC-ND-4.0",
        "CC-BY-SA-4.0",
        "CC0-1.0",
        "MIT",
    ],
)
def test_huggingface_record_sets_assign_spdx_licenses_and_unverified_fallback(
    record_set: str, spdx_id: str
) -> None:
    """Hugging Face record sets key on normalized SPDX `license_key`."""
    registry, _ = read_registry(REGISTRY)
    assigned = assign_license(registry, record_set, [{"license_key": spdx_id}])
    assert assigned.license == spdx_id
    assert assign_license(registry, record_set, [{"license_key": None}]).license == (
        UNVERIFIED
    )
    assert (
        assign_license(registry, record_set, [{"license_key": "other"}]).license
        == UNVERIFIED
    )


@pytest.mark.parametrize("record_set", ["rcsb.chemical_components", "plugin.items"])
def test_a_record_set_without_a_rule_is_unverified(record_set: str) -> None:
    """The registry claims no license for a record set that it does not name."""
    registry, _ = read_registry(REGISTRY)
    assert assign_license(registry, record_set, [{}]).license == UNVERIFIED


def test_each_rule_cites_its_statement_and_the_day_it_was_read() -> None:
    """Every rule has an HTTPS statement URL and a valid review date."""
    rules = tomllib.loads(REGISTRY.decode())["rules"]
    for name in PDB:
        rule = rules[f"{name}.cc0"]
        assert rule["record_set"] == name
        assert rule["match"] == {}
        assert rule["statement_url"] == POLICY
        assert rule["checked_on"] == dt.date(2026, 11, 28)
    for name in FIXTURE:
        rule = rules[f"{name}.cc0"]
        assert rule["record_set"] == name
        assert rule["match"] == {}
        assert rule["statement_url"] == FIXTURE_README
        assert rule["checked_on"] == dt.date(2026, 12, 7)
    for rule_id, rule in rules.items():
        assert rule["statement_url"].startswith("https://"), rule_id
        assert isinstance(rule["checked_on"], dt.date), rule_id


def test_the_registry_records_the_policy_wording() -> None:
    """The comment quotes the policy as ADR 0030 records it."""
    text = " ".join(REGISTRY.decode().replace("#", " ").split())
    assert (
        "available under the CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"
        in text
    )

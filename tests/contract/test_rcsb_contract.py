# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Contract suite tests for `RcsbAdapter` via `provsnap.testing.check_adapter`."""

import gzip
import json

import pytest

from provsnap.sources.rcsb import RcsbAdapter
from provsnap.sources.rcsb.adapter import (
    GRAPHQL_URL,
    HOLDINGS_PROBE_URL,
    SEARCH_URL,
    bcif_url,
    graphql_body,
    holdings_status_url,
    plan_graphql_body,
    search_query_body,
    versioned_cif_url,
    weekly_releases,
)
from provsnap.testing import Scenario, check_adapter

UPDATE_ID = "2026_49"

HOLDINGS_4HHB = json.dumps(
    {
        "rcsb_id": "4HHB",
        "rcsb_repository_holdings_combined": {
            "status": "CURRENT",
            "status_code": "REL",
        },
        "rcsb_repository_holdings_combined_entry_container_identifiers": {
            "entry_id": "4HHB",
            "rcsb_id": "4HHB",
            "update_id": UPDATE_ID,
        },
    }
).encode("utf-8")

HOLDINGS_1HHB_REMOVED = json.dumps(
    {
        "rcsb_id": "1HHB",
        "rcsb_repository_holdings_combined": {
            "id_code_replaced_by_latest": "4HHB",
            "status": "REMOVED",
            "status_code": "OBS",
        },
        "rcsb_repository_holdings_combined_entry_container_identifiers": {
            "entry_id": "1HHB",
            "rcsb_id": "1HHB",
            "update_id": UPDATE_ID,
        },
    }
).encode("utf-8")

ENTRY_4HHB_PLAN = {
    "rcsb_id": "4HHB",
    "rcsb_accession_info": {
        "initial_release_date": "1984-07-17T00:00:00Z",
        "major_revision": 4,
        "minor_revision": 3,
    },
}

ENTRY_9ZPA_PLAN = {
    "rcsb_id": "9ZPA",
    "rcsb_accession_info": {
        "initial_release_date": "2026-06-03T00:00:00Z",
        "major_revision": 1,
        "minor_revision": 1,
    },
}

ENTRY_4HHB_FULL = {
    "rcsb_id": "4HHB",
    "struct": {"title": "THE CRYSTAL STRUCTURE OF HUMAN DEOXYHAEMOGLOBIN"},
    "exptl": [{"method": "X-RAY DIFFRACTION"}],
    "rcsb_entry_info": {"resolution_combined": [1.74]},
    "rcsb_accession_info": {
        "initial_release_date": "1984-07-17T00:00:00Z",
        "deposit_date": "1984-03-07T00:00:00Z",
        "revision_date": "2026-08-12T00:00:00Z",
        "major_revision": 4,
        "minor_revision": 3,
        "status_code": "REL",
    },
    "polymer_entities": [
        {
            "rcsb_polymer_entity_container_identifiers": {
                "entity_id": "1",
                "auth_asym_ids": ["A", "C"],
                "uniprot_ids": ["P69905"],
            },
            "rcsb_polymer_entity": {"pdbx_description": "Hemoglobin subunit alpha"},
            "entity_poly": {
                "pdbx_seq_one_letter_code_can": "VLSPADKTNVKAAWGKVGAH",
                "rcsb_entity_polymer_type": "Protein",
            },
            "rcsb_entity_source_organism": [{"ncbi_taxonomy_id": 9606}],
        }
    ],
    "nonpolymer_entities": [
        {
            "rcsb_nonpolymer_entity_container_identifiers": {"entity_id": "3"},
            "nonpolymer_comp": {
                "chem_comp": {
                    "id": "HEM",
                    "name": "PROTOPORPHYRIN IX CONTAINING FE",
                    "formula": "C34 H32 Fe N4 O4",
                },
                "rcsb_chem_comp_descriptor": {
                    "SMILES": "CC1=CC=CC=C1",
                    "SMILES_stereo": "CC1=CC=CC=C1",
                    "InChI": "InChI=1S/C7H8/c1-7-5-3-2-4-6-7/h2-6H,1H3",
                    "InChIKey": "YXFVVABEGXRONW-UHFFFAOYSA-N",
                },
            },
        }
    ],
}

ENTRY_9ZPA_FULL = {
    "rcsb_id": "9ZPA",
    "struct": {"title": "KRAS G12V Mutant in Complex with GDP and Compound 12."},
    "exptl": [{"method": "X-RAY DIFFRACTION"}],
    "rcsb_entry_info": {"resolution_combined": [1.68]},
    "rcsb_accession_info": {
        "initial_release_date": "2026-06-03T00:00:00Z",
        "deposit_date": "2025-12-16T00:00:00Z",
        "revision_date": "2026-06-17T00:00:00Z",
        "major_revision": 1,
        "minor_revision": 1,
        "status_code": "REL",
    },
    "polymer_entities": [
        {
            "rcsb_polymer_entity_container_identifiers": {
                "entity_id": "1",
                "auth_asym_ids": ["A", "B"],
                "uniprot_ids": ["P01116"],
            },
            "rcsb_polymer_entity": {"pdbx_description": "GTPase KRas"},
            "entity_poly": {
                "pdbx_seq_one_letter_code_can": "GPMTEYKLVVVGAVGVGKSAL",
                "rcsb_entity_polymer_type": "Protein",
            },
            "rcsb_entity_source_organism": [{"ncbi_taxonomy_id": 9606}],
        }
    ],
    "nonpolymer_entities": [
        {
            "rcsb_nonpolymer_entity_container_identifiers": {"entity_id": "3"},
            "nonpolymer_comp": {
                "chem_comp": {
                    "id": "A1C3N",
                    "name": "Macrocycle inhibitor",
                    "formula": "C35 H37 F3 N6 O4",
                },
                "rcsb_chem_comp_descriptor": {
                    "SMILES": "CCO",
                    "SMILES_stereo": "CCO",
                    "InChI": "InChI=1S/C2H6O/c1-2-3/h3H,2H2,1H3",
                    "InChIKey": "LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
                },
            },
        }
    ],
}

CIF_4HHB = gzip.compress(b"data_4HHB\n_entry.id 4HHB\n")
BCIF_4HHB = gzip.compress(b"bcif-4hhb-bytes")
CIF_9ZPA = gzip.compress(b"data_9ZPA\n_entry.id 9ZPA\n")
BCIF_9ZPA = gzip.compress(b"bcif-9zpa-bytes")


@pytest.mark.anyio
async def test_rcsb_adapter_passes_contract_suite_for_all_record_sets() -> None:
    """All four record sets with `mmcif` and `bcif` pass `check_adapter` cleanly."""
    recipe = """\
name = "rcsb-contract"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
ids = ["pdb_00004hhb", "pdb_00009zpa"]
record_sets = ["entries", "polymer_entities", "ligands", "files"]
files = ["mmcif", "bcif"]
"""
    source = Scenario.source_from_recipe(RcsbAdapter, recipe)
    assert source.ids == ("pdb_00004hhb", "pdb_00009zpa")
    answers: dict[str | tuple[str, bytes], bytes] = {
        HOLDINGS_PROBE_URL: HOLDINGS_4HHB,
        (GRAPHQL_URL, plan_graphql_body(source.ids)): json.dumps(
            {"data": {"entries": [ENTRY_4HHB_PLAN, ENTRY_9ZPA_PLAN]}}
        ).encode("utf-8"),
        (GRAPHQL_URL, graphql_body(source.ids)): json.dumps(
            {"data": {"entries": [ENTRY_4HHB_FULL, ENTRY_9ZPA_FULL]}}
        ).encode("utf-8"),
        versioned_cif_url("pdb_00004hhb", 4, 3): CIF_4HHB,
        bcif_url("pdb_00004hhb"): BCIF_4HHB,
        versioned_cif_url("pdb_00009zpa", 1, 1): CIF_9ZPA,
        bcif_url("pdb_00009zpa"): BCIF_9ZPA,
    }
    scenario = Scenario(
        source=source,
        releases=weekly_releases(UPDATE_ID),
        answers=answers,
    )
    violations = await check_adapter(RcsbAdapter, scenario)
    assert violations == []


@pytest.mark.anyio
async def test_rcsb_adapter_passes_contract_suite_with_missing_and_window() -> None:
    """Removed, not_found, after_pin, and outside_window IDs account cleanly."""
    recipe = """\
name = "rcsb-missing-window"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-06-10

[source.select]
ids = ["pdb_00001hhb", "pdb_00004hhb", "pdb_00009zpa", "pdb_00009zzz"]
record_sets = ["entries"]

[source.select.public]
since = 2026-01-01
before = 2026-06-11
"""
    source = Scenario.source_from_recipe(RcsbAdapter, recipe)
    assert source.ids is not None
    answers: dict[str | tuple[str, bytes], bytes] = {
        HOLDINGS_PROBE_URL: HOLDINGS_4HHB,
        (GRAPHQL_URL, plan_graphql_body(source.ids)): json.dumps(
            {"data": {"entries": [ENTRY_4HHB_PLAN, ENTRY_9ZPA_PLAN]}}
        ).encode("utf-8"),
        holdings_status_url("pdb_00001hhb"): HOLDINGS_1HHB_REMOVED,
        (GRAPHQL_URL, graphql_body(("pdb_00009zpa",))): json.dumps(
            {"data": {"entries": [ENTRY_9ZPA_FULL]}}
        ).encode("utf-8"),
    }
    scenario = Scenario(
        source=source,
        releases=weekly_releases(UPDATE_ID),
        answers=answers,
        omitted={
            "pdb_00001hhb": "removed",
            "pdb_00004hhb": "outside_window",
            "pdb_00009zzz": "not_found",
        },
    )
    violations = await check_adapter(RcsbAdapter, scenario)
    assert violations == []


@pytest.mark.anyio
async def test_rcsb_adapter_passes_contract_suite_for_window_discovery() -> None:
    """A window-only selection discovers IDs through the Search API."""
    recipe = """\
name = "rcsb-window-only"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries", "ligands"]

[source.select.public]
since = 2026-06-01
before = 2026-06-10
"""
    source = Scenario.source_from_recipe(RcsbAdapter, recipe)
    search_body = search_query_body(
        since="2026-06-01",
        before="2026-06-10",
        cutoff="2026-12-02",
        start=0,
    )
    answers: dict[str | tuple[str, bytes], bytes] = {
        HOLDINGS_PROBE_URL: HOLDINGS_4HHB,
        (SEARCH_URL, search_body): json.dumps(
            {
                "query_id": "q-1",
                "result_type": "entry",
                "total_count": 1,
                "result_set": ["9ZPA"],
            }
        ).encode("utf-8"),
        (GRAPHQL_URL, plan_graphql_body(("pdb_00009zpa",))): json.dumps(
            {"data": {"entries": [ENTRY_9ZPA_PLAN]}}
        ).encode("utf-8"),
        (GRAPHQL_URL, graphql_body(("pdb_00009zpa",))): json.dumps(
            {"data": {"entries": [ENTRY_9ZPA_FULL]}}
        ).encode("utf-8"),
    }
    scenario = Scenario(
        source=source,
        releases=weekly_releases(UPDATE_ID),
        answers=answers,
    )
    violations = await check_adapter(RcsbAdapter, scenario)
    assert violations == []

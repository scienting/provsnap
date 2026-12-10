# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for pure RCSB analysis builders (`provsnap._core.rcsb_analysis`)."""

import datetime as dt

import pytest

from provsnap._core.licensing import UNVERIFIED
from provsnap._core.rcsb_analysis import (
    build_complex_rows,
    build_protein_ml_rows,
    build_rcsb_pubchem_join_rows,
    classify_crystallization_artifact,
    combine_row_licenses,
)


def test_classify_crystallization_artifact_categories() -> None:
    """Common solvents, buffers, cryoprotectants, detergents, and ions are flagged."""
    assert classify_crystallization_artifact(None) == (False, None)
    assert classify_crystallization_artifact(" hoh ") == (True, "solvent")
    assert classify_crystallization_artifact("gol") == (True, "cryoprotectant")
    assert classify_crystallization_artifact("SO4") == (True, "precipitant")
    assert classify_crystallization_artifact("TRS") == (True, "buffer")
    assert classify_crystallization_artifact("BOG") == (True, "detergent")
    assert classify_crystallization_artifact("ZN") == (True, "ion")
    assert classify_crystallization_artifact("UNL") == (True, "unknown")
    assert classify_crystallization_artifact("STI") == (False, None)
    assert classify_crystallization_artifact("A1B2C") == (False, None)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("CC0-1.0", "CC0-1.0", "CC0-1.0"),
        ("CC-BY-4.0", "CC-BY-4.0", "CC-BY-4.0"),
        ("CC0-1.0", "CC-BY-4.0", "CC-BY-4.0"),
        ("CC-BY-4.0", "CC0-1.0", "CC-BY-4.0"),
        ("CC-BY-4.0", "CC-BY-SA-4.0", UNVERIFIED),
        ("CC0-1.0", UNVERIFIED, UNVERIFIED),
    ],
)
def test_combine_row_licenses_is_conservative(
    left: str, right: str, expected: str
) -> None:
    """Cross-source license combination never weakens attribution obligations."""
    assert combine_row_licenses(left, right) == expected


def test_build_complex_rows_full_and_minimal() -> None:
    """Builds SBDD complex rows with p_affinity, validation, and artifact flags."""
    pub = dt.date(2020, 1, 1)
    entries = [
        {
            "pdb_id": "pdb_00004hhb",
            "_public_on": pub,
            "_public_precision": "day",
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
            "provenance_source": "PDB",
            "experimental_methods": ["X-RAY DIFFRACTION"],
            "resolution_angstrom": 1.74,
            "r_free": 0.21,
        }
    ]
    ligands = [
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "3",
            "comp_id": "HEM",
            "name": "HEME",
            "formula": "C34 H32 Fe N4 O4",
            "formula_weight": 616.5,
            "is_ligand_of_interest": True,
            "smiles": "CC1=CC=CC=C1",
            "inchikey": "KABFMIBPWCXCRK-RGGAHWMASA-L",
            "drugbank_id": "DB001",
            "chembl_id": "CHEMBL1",
            "pubchem_cid": "4971",
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
        },
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "4",
            "comp_id": "SO4",
            "is_ligand_of_interest": "not-a-bool",
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
        },
        # Orphan ligand whose entry is absent is skipped cleanly.
        {
            "pdb_id": "pdb_00009zzz",
            "entity_id": "1",
            "comp_id": "ATP",
            "_license": "CC0-1.0",
        },
    ]
    instances = [
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "3",
            "comp_id": "HEM",
            "asym_id": "E",
            "auth_asym_id": "A",
            "rscc": 0.96,
            "rsr": 0.08,
            "lldf": 0.4,
            "occupancy": 1.0,
            "average_b_factor": 18.2,
            "mogul_bonds_rmsz": 0.6,
            "mogul_angles_rmsz": 0.8,
            "is_covalent": False,
        }
    ]
    affinities = [
        {
            "pdb_id": "pdb_00004hhb",
            "comp_id": "HEM",
            "affinity_type": "Kd",
            "value": 100.0,
            "unit": "nM",
            "symbol": "=",
            "provenance_code": "BindingDB",
        },
        {
            "pdb_id": "pdb_00004hhb",
            "comp_id": "HEM",
            "affinity_type": "Kd",
            "value": -5.0,
            "unit": "nM",
            "symbol": "=",
            "provenance_code": "BindingDB",
        },
        {
            "pdb_id": "pdb_00004hhb",
            "comp_id": "HEM",
            "affinity_type": "Kd",
            "value": True,
            "unit": None,
        },
    ]
    polymers = [
        {
            "pdb_id": "pdb_00004hhb",
            "uniprot_accessions": ["P69905", "P68871"],
            "taxon_ids": [9606],
        }
    ]

    rows = build_complex_rows(
        entries=entries,
        ligands=ligands,
        nonpolymer_instances=instances,
        binding_affinities=affinities,
        polymer_entities=polymers,
    )
    assert len(rows) == 4
    hem_row = rows[0]
    assert hem_row["comp_id"] == "HEM"
    assert hem_row["asym_id"] == "E"
    assert hem_row["is_crystallization_artifact"] is False
    assert hem_row["affinity_value_um"] == 0.1
    assert hem_row["p_affinity"] == 7.0
    assert hem_row["uniprot_accessions_json"] == '["P68871","P69905"]'
    assert hem_row["taxon_ids_json"] == "[9606]"

    # Negative value produces null molar/p_affinity
    assert rows[1]["affinity_value_um"] is None
    assert rows[1]["p_affinity"] is None

    # SO4 has no instance and no affinity; flagged as precipitant
    so4_row = rows[3]
    assert so4_row["comp_id"] == "SO4"
    assert so4_row["asym_id"] is None
    assert so4_row["is_crystallization_artifact"] is True
    assert so4_row["artifact_category"] == "precipitant"
    assert so4_row["is_ligand_of_interest"] is None

    # Minimal call without optional tables
    min_rows = build_complex_rows(entries=entries, ligands=ligands[:1])
    assert len(min_rows) == 1
    assert min_rows[0]["_id"] == "derived.rcsb_complex:pdb_00004hhb:e3:HEM:0"
    assert min_rows[0]["uniprot_accessions_json"] == "[]"


def test_build_protein_ml_rows_aggregates_chains_and_primary_assembly() -> None:
    """Emits one row per entity with aggregated validation and primary assembly."""
    pub = dt.date(2020, 1, 1)
    entries = [
        {
            "pdb_id": "pdb_00004hhb",
            "_public_on": pub,
            "_public_precision": "day",
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
            "provenance_source": "PDB",
            "experimental_methods": ["X-RAY DIFFRACTION"],
            "resolution_angstrom": 1.74,
            "r_work": 0.17,
            "r_free": 0.21,
            "global_plddt": None,
        }
    ]
    polymers = [
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "1",
            "sequence": "VLSPADKTNVKAAWGKVGAH",
            "sequence_raw": "VLSPADKTNVKAAWGKVGAH",
            "sequence_sha256": "sha256:abc",
            "length": 20,
            "molecule_type": "protein",
            "taxon_ids": [9606],
            "organism_names": ["Homo sapiens"],
            "uniprot_accessions": ["P69905"],
            "ec_numbers": ["1.1.1.1"],
            "asym_ids": ["A", "C"],
            "mutation_count": 0,
            "formula_weight_kda": 15.1,
            "cluster_id_30": 10,
            "cluster_id_50": 20,
            "cluster_id_70": 30,
            "cluster_id_90": 40,
            "cluster_id_95": 50,
            "cluster_id_100": 60,
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
        },
        # Orphan polymer skipped cleanly
        {
            "pdb_id": "pdb_00009zzz",
            "entity_id": "1",
            "sequence": "AAAA",
            "sequence_sha256": "sha256:def",
            "length": 4,
            "molecule_type": "protein",
        },
    ]
    instances = [
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "1",
            "clashscore": 2.0,
            "ramachandran_outliers_percent": 0.0,
            "rotamer_outliers_percent": 0.5,
            "rsrz_outliers_percent": 1.0,
            "modeled_residue_count": 18,
            "unmodeled_residue_count": 2,
        },
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "1",
            "clashscore": 4.0,
            "ramachandran_outliers_percent": 0.4,
            "rotamer_outliers_percent": 1.5,
            "rsrz_outliers_percent": 2.0,
            "modeled_residue_count": 19,
            "unmodeled_residue_count": 1,
        },
    ]
    assemblies = [
        {
            "pdb_id": "pdb_00004hhb",
            "assembly_id": "2",
            "oligomeric_count": 2,
            "oligomeric_details": "dimeric",
            "symmetry_symbol": "C1",
            "stoichiometry": ["A1", "B1"],
        },
        {
            "pdb_id": "pdb_00004hhb",
            "assembly_id": "1",
            "oligomeric_count": 4,
            "oligomeric_details": "tetrameric",
            "symmetry_symbol": "C2",
            "stoichiometry": ["A2", "B2"],
        },
    ]

    rows = build_protein_ml_rows(
        entries=entries,
        polymer_entities=polymers,
        polymer_instances=instances,
        assemblies=assemblies,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["_id"] == "derived.rcsb_protein_ml:pdb_00004hhb:1"
    assert row["chain_instance_count"] == 2
    assert row["mean_clashscore"] == 3.0
    assert row["max_ramachandran_outliers_percent"] == 0.4
    assert row["max_rotamer_outliers_percent"] == 1.5
    assert row["max_rsrz_outliers_percent"] == 2.0
    assert row["total_modeled_residues"] == 37
    assert row["total_unmodeled_residues"] == 3
    assert row["primary_oligomeric_count"] == 4
    assert row["primary_symmetry_symbol"] == "C2"
    assert row["primary_stoichiometry_json"] == '["A2","B2"]'

    # Minimal call without instances or assemblies and non-list fields
    min_rows = build_protein_ml_rows(
        entries=[{**entries[0], "experimental_methods": None}],
        polymer_entities=[{**polymers[0], "taxon_ids": None, "mutation_count": True}],
    )
    assert len(min_rows) == 1
    assert min_rows[0]["chain_instance_count"] == 0
    assert min_rows[0]["mean_clashscore"] is None
    assert min_rows[0]["primary_oligomeric_count"] is None
    assert min_rows[0]["mutation_count"] is None


def test_build_rcsb_pubchem_join_rows_inchikey_and_cid_fallback() -> None:
    """Joins by InChIKey first, then PubChem CID, with conservative licenses."""
    pub = dt.date(2020, 1, 1)
    entries = [{"pdb_id": "pdb_00004hhb", "resolution_angstrom": 1.74}]
    ligands = [
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "3",
            "comp_id": "HEM",
            "inchikey": "IK-MATCH",
            "smiles": "RCSB-SMILES",
            "provenance_source": "PDB",
            "_public_on": pub,
            "_public_precision": "day",
            "_license": "CC0-1.0",
            "_license_rule": ["rcsb-pdb"],
        },
        {
            "pdb_id": "AF_AFP00533F1",
            "entity_id": "2",
            "comp_id": "ATP",
            "inchikey": None,
            "pubchem_cid": "5957",
            "provenance_source": "AlphaFoldDB",
            "_public_on": pub,
            "_public_precision": "day",
            "_license": "CC-BY-4.0",
            "_license_rule": ["rcsb-af"],
        },
        {
            "pdb_id": "pdb_00004hhb",
            "entity_id": "9",
            "comp_id": "UNMATCHED",
            "inchikey": "NO-MATCH",
            "_license": "CC0-1.0",
        },
    ]
    compounds = [
        {
            "cid": "4971",
            "inchikey": "IK-MATCH",
            "smiles": "PUBCHEM-SMILES",
            "molecular_formula": "C34H32FeN4O4",
            "molecular_weight": "616.5",
            "xlogp": 3.2,
            "tpsa": 102.4,
            "h_bond_donor_count": 2,
            "h_bond_acceptor_count": 4,
            "rotatable_bond_count": 8,
            "_license": "CC0-1.0",
        },
        {
            "cid": "5957",
            "inchikey": "IK-ATP",
            "smiles": "ATP-SMILES",
            "molecular_formula": "C10H16N5O13P3",
            "molecular_weight": "507.2",
            "xlogp": -5.5,
            "tpsa": 279.0,
            "h_bond_donor_count": 7,
            "h_bond_acceptor_count": 15,
            "rotatable_bond_count": 8,
            "_license": "CC0-1.0",
        },
    ]

    rows = build_rcsb_pubchem_join_rows(
        ligands=ligands, compounds=compounds, entries=entries
    )
    assert len(rows) == 2
    af_row, pdb_row = rows
    assert af_row["join_key"] == "pubchem_cid"
    assert af_row["cid"] == "5957"
    assert af_row["_license"] == "CC-BY-4.0"
    assert af_row["resolution_angstrom"] is None

    assert pdb_row["join_key"] == "inchikey"
    assert pdb_row["cid"] == "4971"
    assert pdb_row["_license"] == "CC0-1.0"
    assert pdb_row["resolution_angstrom"] == 1.74
    assert pdb_row["xlogp"] == 3.2

    # Without entries
    no_entry_rows = build_rcsb_pubchem_join_rows(
        ligands=ligands[:1], compounds=compounds
    )
    assert no_entry_rows[0]["resolution_angstrom"] is None

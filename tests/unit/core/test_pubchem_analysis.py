# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for pure PubChem binding-affinity and compound-annotation builders."""

import datetime as dt
import json

import pytest

from provsnap._core.pubchem_analysis import (
    build_bioaffinity_rows,
    build_compound_annotation_rows,
    compute_p_activity,
    extract_bioaffinity_from_assay_row,
    normalize_molar_unit,
)


def test_normalize_molar_unit_and_p_activity() -> None:
    """Molar units normalize cleanly and convert to exact `-log10(M)` p_activity."""
    assert normalize_molar_unit(None) == (None, None)
    assert normalize_molar_unit("   ") == (None, None)
    assert normalize_molar_unit("NANOMOLAR") == ("nM", 1e-3)
    assert normalize_molar_unit("µM") == ("uM", 1.0)
    assert normalize_molar_unit("μM") == ("uM", 1.0)
    assert normalize_molar_unit("pM") == ("pM", 1e-6)
    assert normalize_molar_unit("fM") == ("fM", 1e-9)
    assert normalize_molar_unit("mM") == ("mM", 1e3)
    assert normalize_molar_unit("M") == ("M", 1e6)
    assert normalize_molar_unit("PERCENT") == ("%", None)
    assert normalize_molar_unit("none") == (None, None)
    assert normalize_molar_unit("arbitrary_units") == ("arbitrary_units", None)

    assert compute_p_activity(None) is None
    assert compute_p_activity(0.0) is None
    assert compute_p_activity(-1.0) is None
    assert compute_p_activity(float("nan")) is None
    assert compute_p_activity(1.0) == pytest.approx(6.0)
    assert compute_p_activity(0.01) == pytest.approx(8.0)  # 10 `nM` -> pActivity 8
    assert compute_p_activity(0.0001) == pytest.approx(10.0)  # 0.1 `nM` -> pActivity 10


def test_extract_bioaffinity_chembl_and_bindingdb() -> None:
    """Extraction handles ChEMBL and BindingDB CSV formats and comments."""
    # 1. ChEMBL format (Standard Value + Standard Units + PubChem Standard Value)
    chembl_values = json.dumps(
        {
            "PubChem Standard Value": "0.012",
            "Standard Type": "Ki",
            "Standard Relation": "'='",
            "Standard Value": "12",
            "Standard Units": "nM",
            "Data Validity Comment": "Outside typical range",
        }
    )
    chembl_meta = json.dumps(
        {
            "PubChem Standard Value": {
                "type": "FLOAT",
                "unit": "MICROMOLAR",
                "is_active_concentration": "1",
            },
            "Standard Relation": {
                "type": "STRING",
                "is_active_concentration_qualifier": "1",
            },
        }
    )
    chembl_comment = (
        "Target ChEMBL ID: CHEMBL203\n"
        "ChEMBL Target Name: Epidermal growth factor receptor erbB1\n"
        "ChEMBL Target Type: SINGLE PROTEIN\n"
        "Confidence: Direct single protein target assigned\n"
    )
    ext = extract_bioaffinity_from_assay_row(
        chembl_values, chembl_meta, assay_comment=chembl_comment
    )
    assert ext.activity_type == "Ki"
    assert ext.activity_relation == "="
    assert ext.activity_value == pytest.approx(12.0)
    assert ext.activity_unit == "nM"
    assert ext.activity_value_um == pytest.approx(0.012)
    assert ext.p_activity == pytest.approx(7.920819, rel=1e-5)
    assert ext.data_validity_comment == "Outside typical range"
    assert ext.target_chembl_id == "CHEMBL203"
    assert ext.comment_target_name == "Epidermal growth factor receptor erbB1"
    assert ext.target_type == "SINGLE PROTEIN"
    assert ext.target_confidence == "Direct single protein target assigned"

    # ChEMBL without `PubChem Standard Value` computes `uM` from `Standard Value`
    ext_no_std_um = extract_bioaffinity_from_assay_row(
        json.dumps(
            {
                "Standard Type": "IC50",
                "Standard Value": "500",
                "Standard Units": "nM",
                "Standard Relation": "<=",
            }
        )
    )
    assert ext_no_std_um.activity_value_um == pytest.approx(0.5)
    assert ext_no_std_um.activity_relation == "<="

    # 2. BindingDB multi-isoform format (row-level target override + `Ki` in `nM`)
    bdb_values = json.dumps(
        {
            "Standard Type": "Ki",
            "PubChem Standard Value": "0.097",
            "Ki": "97",
            "Target Accession(s)": "P05023,P05026",
            "Target": "Sodium/potassium-transporting ATPase",
            "Ligand": "BDBM50286739",
        }
    )
    bdb_meta = json.dumps(
        {
            "PubChem Standard Value": {
                "type": "FLOAT",
                "unit": "MICROMOLAR",
                "is_active_concentration": "TRUE",
            },
            "Ki": {"type": "FLOAT", "unit": "NANOMOLAR"},
            "Target Accession(s)": {"type": "TARGET_NCBI_PROTEIN_ACCESSION"},
        }
    )
    bdb = extract_bioaffinity_from_assay_row(bdb_values, bdb_meta)
    assert bdb.activity_type == "Ki"
    assert bdb.activity_value == pytest.approx(97.0)
    assert bdb.activity_unit == "nM"
    assert bdb.activity_value_um == pytest.approx(0.097)
    assert bdb.row_target_accession == "P05023,P05026"
    assert bdb.row_target_name == "Sodium/potassium-transporting ATPase"

    # BindingDB/PubChem Standard Value without matching named endpoint column
    only_std = extract_bioaffinity_from_assay_row(
        json.dumps({"Standard Type": "EC50", "PubChem Standard Value": "2.5"}),
        json.dumps(
            {
                "PubChem Standard Value": {
                    "unit": "MICROMOLAR",
                    "is_active_concentration": "1",
                }
            }
        ),
    )
    assert only_std.activity_type == "EC50"
    assert only_std.activity_value == pytest.approx(2.5)
    assert only_std.activity_value_um == pytest.approx(2.5)


def test_extract_bioaffinity_toxcast_pdbbind_and_fallbacks() -> None:
    """Extraction handles EPA ToxCast, PDBbind, and fallback/malformed rows."""
    # 3. EPA ToxCast format (AC50 flagged as active concentration)
    tox_values = json.dumps({"AC50": "0.0848", "HITC": "0.9"})
    tox_meta = json.dumps(
        {
            "AC50": {
                "type": "FLOAT",
                "unit": "MICROMOLAR",
                "is_active_concentration": "1",
            }
        }
    )
    tox = extract_bioaffinity_from_assay_row(tox_values, tox_meta)
    assert tox.activity_type == "AC50"
    assert tox.activity_value == pytest.approx(0.0848)
    assert tox.activity_unit == "uM"
    assert tox.activity_value_um == pytest.approx(0.0848)
    assert tox.p_activity is not None

    # 4. PDBbind format (Ki, qualifier, Protein Target, Protein Name, PDB, PubMed)
    pdbbind_values = json.dumps(
        {
            "Ki": "0.4",
            "Affinity_Quilifier": "=",
            "PubMed": "9398518",
            "Protein Target": "10GS_A,10GS_B",
            "Protein Name": "glutathione s-transferase",
            "PDB": "10gs",
        }
    )
    pdbbind_meta = json.dumps(
        {
            "Ki": {
                "type": "FLOAT",
                "unit": "MICROMOLAR",
                "is_active_concentration": "1",
            },
            "Affinity_Quilifier": {"is_active_concentration_qualifier": "1"},
            "PubMed": {"type": "PUBCHEM_NCBI_PUBMED_ID"},
            "Protein Target": {"type": "TARGET_NCBI_PROTEIN_ACCESSION"},
            "Protein Name": {"type": "TARGET_NAME"},
        }
    )
    pdbb = extract_bioaffinity_from_assay_row(pdbbind_values, pdbbind_meta)
    assert pdbb.activity_type == "Ki"
    assert pdbb.activity_relation == "="
    assert pdbb.activity_value_um == pytest.approx(0.4)
    assert pdbb.pmid == "9398518"
    assert pdbb.pdb_id == "10GS"
    assert pdbb.row_target_accession == "10GS_A,10GS_B"
    assert pdbb.row_target_name == "glutathione s-transferase"

    # 5. Fallback paths: PubChem Standard Value and direct columns without metadata,
    # PDB chain inference from Protein Target, non-JSON / non-dict / invalid numbers.
    fb_std = extract_bioaffinity_from_assay_row(
        json.dumps(
            {"PubChem Standard Value": 5, "PubMed": "12345", "Protein Target": "1a5g_H"}
        )
    )
    assert fb_std.activity_value_um == pytest.approx(5.0)
    assert fb_std.pmid == "12345"
    assert fb_std.pdb_id == "1A5G"

    fb_direct = extract_bioaffinity_from_assay_row(
        json.dumps({"IC50": "20", "Affinity_Quilifier": "invalid", "Other": "x"}),
        json.dumps({"IC50": {"unit": "MICROMOLAR"}}),
    )
    assert fb_direct.activity_type == "IC50"
    assert fb_direct.activity_value_um == pytest.approx(20.0)
    assert fb_direct.activity_relation is None

    fb_empty = extract_bioaffinity_from_assay_row("{not-json", "[1,2,3]")
    assert fb_empty.activity_value is None
    assert fb_empty.p_activity is None

    fb_bad_vals = extract_bioaffinity_from_assay_row(
        json.dumps(
            {"IC50": "not-a-num", "Ki": True, "Kd": "", "EC50": None, "PMID": "abc"}
        )
    )
    assert fb_bad_vals.activity_value is None
    assert fb_bad_vals.pmid is None


def test_build_bioaffinity_rows_resolution_modes_and_bulk() -> None:
    """`build_bioaffinity_rows` handles all target resolution modes and bulk rows."""
    pub_date = dt.date(2025, 1, 10)
    compounds = [
        {
            "cid": "2244",
            "smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
            "connectivity_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
            "inchikey": "BSYNRYMUTXBXSQ-UHFFFAOYSA-N",
            "molecular_formula": "C9H8O4",
            "molecular_weight": "180.16",
            "xlogp": 1.2,
            "tpsa": 63.6,
        }
    ]
    bioactivities = [
        # Row 1: row_override target (BindingDB multi-isoform)
        {
            "_id": "pubchem.bioactivity:100:1.1:1",
            "_public_on": pub_date,
            "_public_precision": "day",
            "aid": "100",
            "version": 1,
            "revision": 1,
            "result_tag": 1,
            "sid": "501",
            "source_name": "BindingDB",
            "source_dsn": "BindingDB",
            "assay_name": "CA panel",
            "assay_source_id": "BDB_1",
            "assay_method": "confirmatory",
            "assay_description": "Stopped-flow",
            "assay_protocol": "pH 7.4",
            "assay_comment": None,
            "activity_outcome": "Active",
            "activity_score": 80,
            "comment": None,
            "result_values": json.dumps(
                {
                    "Standard Type": "Ki",
                    "PubChem Standard Value": "0.1",
                    "Target Accession(s)": "P00915",
                    "Target": "CA1",
                }
            ),
            "result_metadata": json.dumps(
                {
                    "PubChem Standard Value": {
                        "unit": "MICROMOLAR",
                        "is_active_concentration": "1",
                    },
                    "Target Accession(s)": {"type": "TARGET_NCBI_PROTEIN_ACCESSION"},
                }
            ),
            "depositor_smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "activity_url": "https://bindingdb.org/1",
            "_license": "CC-BY-3.0",
            "_license_rule": ["pubchem.bioactivities.bindingdb"],
        },
        # Row 2: assay_single_target (ChEMBL)
        {
            "_id": "pubchem.bioactivity:200:2.1:1",
            "_public_on": pub_date,
            "_public_precision": "day",
            "aid": "200",
            "version": 2,
            "revision": 1,
            "result_tag": 1,
            "sid": "502",
            "source_name": "ChEMBL",
            "source_dsn": "ChEMBL",
            "assay_name": "EGFR Ki",
            "assay_source_id": "CHEMBL1",
            "assay_method": "confirmatory",
            "assay_description": None,
            "assay_protocol": None,
            "assay_comment": "Target ChEMBL ID: CHEMBL203\n",
            "activity_outcome": "Active",
            "activity_score": None,
            "comment": None,
            "result_values": json.dumps(
                {"Standard Type": "Ki", "Standard Value": "10", "Standard Units": "nM"}
            ),
            "result_metadata": "{}",
            "depositor_smiles": None,
            "activity_url": None,
            "_license": "CC-BY-SA-3.0",
            "_license_rule": ["pubchem.bioactivities.chembl"],
        },
        # Row 3: assay_multi_target without row override (1 row, no Cartesian)
        {
            "_id": "pubchem.bioactivity:300:1.1:1",
            "_public_on": pub_date,
            "_public_precision": "day",
            "aid": "300",
            "version": 1,
            "revision": 1,
            "result_tag": 1,
            "sid": "503",
            "source_name": "NCGC",
            "source_dsn": "NCGC",
            "assay_name": "Dual target",
            "assay_source_id": None,
            "assay_method": "screening",
            "assay_description": None,
            "assay_protocol": None,
            "assay_comment": None,
            "activity_outcome": "Inactive",
            "activity_score": 0,
            "comment": None,
            "result_values": json.dumps({"AC50": "50"}),
            "result_metadata": json.dumps(
                {"AC50": {"unit": "MICROMOLAR", "is_active_concentration": "1"}}
            ),
            "depositor_smiles": None,
            "activity_url": None,
            "_license": "LicenseRef-NCBI-public-domain",
            "_license_rule": ["pubchem.bioactivities.ncgc"],
        },
        # Row 4: `assay_no_target` + no compound link (`cid=None`) + ChEMBL AID match
        {
            "_id": "pubchem.bioactivity:400:1.1:1",
            "_public_on": pub_date,
            "_public_precision": "day",
            "aid": "400",
            "version": 1,
            "revision": 1,
            "result_tag": 1,
            "sid": "504",
            "source_name": "Other",
            "source_dsn": None,
            "assay_name": "Organism assay",
            "assay_source_id": None,
            "assay_method": "confirmatory",
            "assay_description": None,
            "assay_protocol": None,
            "assay_comment": "ChEMBL Target Name: SARS-CoV-2\n",
            "activity_outcome": "Unspecified",
            "activity_score": None,
            "comment": None,
            "result_values": "{}",
            "result_metadata": "{}",
            "depositor_smiles": None,
            "activity_url": None,
            "_license": "LicenseRef-provsnap-unverified",
            "_license_rule": [],
        },
    ]
    comp_links = [
        {"bioactivity_id": "pubchem.bioactivity:100:1.1:1", "cid": "2244"},
        {"bioactivity_id": "pubchem.bioactivity:200:2.1:1", "cid": "2244"},
        {"bioactivity_id": "pubchem.bioactivity:300:1.1:1", "cid": "2244"},
    ]
    target_links = [
        {
            "aid": "100",
            "version": 1,
            "revision": 1,
            "target_accession": "P00915",
            "target_name": "CA1",
        },
        {
            "aid": "100",
            "version": 1,
            "revision": 1,
            "target_accession": "P00918",
            "target_name": "CA2",
        },
        {
            "aid": "200",
            "version": 2,
            "revision": 1,
            "target_accession": "P00533",
            "target_name": "EGFR",
        },
        {
            "aid": "300",
            "version": 1,
            "revision": 1,
            "target_accession": "Q1",
            "target_name": "Target 1",
        },
        {
            "aid": "300",
            "version": 1,
            "revision": 1,
            "target_accession": "Q2",
            "target_name": "Target 2",
        },
    ]
    bulk_summaries = [
        {
            "_id": "pubchem.bioactivity_summary:977610:46391397:1",
            "_public_on": pub_date,
            "_public_precision": "day",
            "aid": "977610",
            "sid": "46391397",
            "cid": "2244",
            "row_index": 1,
            "source_name": "SIOC",
            "source_dsn": "SIOC",
            "activity_outcome": "Active",
            "activity_name": "Ki",
            "activity_qualifier": "=",
            "activity_value_um": 0.001,
            "target_accession": "1A5G_H",
            "target_gene_id": "1234",
            "tax_id": "9606",
            "activity_unit": None,
            "pmid": "10212123",
            "assay_name": "PDBbind-Ki",
            "assay_source_id": "PDBbind",
            "assay_method": "other",
            "assay_description": "PDB complexes",
            "assay_protocol": None,
            "assay_comment": None,
            "_license": "LicenseRef-provsnap-unverified",
            "_license_rule": [],
        }
    ]

    rows = build_bioaffinity_rows(
        bioactivities=bioactivities,
        compound_links=comp_links,
        target_links=target_links,
        bioactivity_summaries=bulk_summaries,
        compounds=compounds,
        chembl_aids=frozenset({"400"}),
    )
    assert len(rows) == 5
    by_id = {str(r["_id"]): r for r in rows}

    r100 = by_id["derived.pubchem_bioaffinity:csv:100:1.1:1:2244"]
    assert r100["target_resolution"] == "row_override"
    assert r100["target_accession"] == "P00915"
    assert r100["target_count"] == 1
    assert r100["smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O"
    assert r100["is_chembl_duplicate"] is False

    r200 = by_id["derived.pubchem_bioaffinity:csv:200:2.1:1:2244"]
    assert r200["target_resolution"] == "assay_single_target"
    assert r200["target_accession"] == "P00533"
    assert r200["target_chembl_id"] == "CHEMBL203"
    assert r200["p_activity"] == pytest.approx(8.0)
    assert r200["is_chembl_duplicate"] is True

    r300 = by_id["derived.pubchem_bioaffinity:csv:300:1.1:1:2244"]
    assert r300["target_resolution"] == "assay_multi_target"
    assert r300["target_accession"] == "Q1; Q2"
    assert r300["target_count"] == 2

    r400 = by_id["derived.pubchem_bioaffinity:csv:400:1.1:1:none"]
    assert r400["cid"] is None
    assert r400["target_resolution"] == "assay_no_target"
    assert r400["target_name"] == "SARS-CoV-2"
    assert r400["smiles"] is None
    assert r400["is_chembl_duplicate"] is True

    r_bulk = by_id["derived.pubchem_bioaffinity:bulk:977610:46391397:1"]
    assert r_bulk["record_origin"] == "bulk_summary"
    assert r_bulk["target_resolution"] == "bulk_row"
    assert r_bulk["activity_unit"] == "uM"
    assert r_bulk["p_activity"] == pytest.approx(9.0)
    assert r_bulk["pdb_id"] == "1A5G"
    assert r_bulk["pmid"] == "10212123"
    assert r_bulk["target_gene_id"] == "1234"
    assert r_bulk["target_tax_id"] == "9606"


def test_build_compound_annotation_rows_with_complete_flag_and_compounds() -> None:
    """`build_compound_annotation_rows` joins, parses, and flags complete siblings."""
    annotations = [
        {
            "_id": "pubchem.annotation:10:Compound:Solubility",
            "_public_on": None,
            "_public_precision": "unknown",
            "anid": 10,
            "heading": "Solubility",
            "heading_type": "Compound",
            "source_name": "HSDB",
            "source_dsn": "11933",
            "source_id": "hsdb-10",
            "name": "Aspirin",
            "url": "https://example.org/10",
            "value_text": json.dumps(
                [{"StringWithMarkup": [{"String": "3.0 mg/mL at 25 C"}]}]
            ),
            "external_table_name": None,
            "is_pointer": False,
            "_license": "LicenseRef-NLM-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
        {
            "_id": "pubchem.annotation:10:Compound:Solubility%20%28Complete%29",
            "_public_on": None,
            "_public_precision": "unknown",
            "anid": 10,
            "heading": "Solubility (Complete)",
            "heading_type": "Compound",
            "source_name": "HSDB",
            "source_dsn": "11933",
            "source_id": "hsdb-10",
            "name": "Aspirin",
            "url": "https://example.org/10",
            "value_text": json.dumps(
                [{"StringWithMarkup": [{"String": "3.3 mg/mL at 25 C"}]}]
            ),
            "external_table_name": None,
            "is_pointer": False,
            "_license": "LicenseRef-NLM-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
    ]
    complete_id = "pubchem.annotation:10:Compound:Solubility%20%28Complete%29"
    links = [
        {"annotation_id": "pubchem.annotation:10:Compound:Solubility", "cid": "2244"},
        {"annotation_id": complete_id, "cid": "2244"},
        {"annotation_id": "pubchem.annotation:999:Compound:Missing", "cid": "2244"},
    ]
    compounds = [
        {
            "cid": "2244",
            "smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
            "connectivity_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
            "inchikey": "BSYNRYMUTXBXSQ-UHFFFAOYSA-N",
            "molecular_formula": "C9H8O4",
            "molecular_weight": "180.16",
            "exact_mass": "180.042",
            "xlogp": 1.2,
            "tpsa": 63.6,
            "complexity": 212.5,
            "charge": 0,
            "h_bond_donor_count": 1,
            "h_bond_acceptor_count": 4,
            "rotatable_bond_count": 3,
            "heavy_atom_count": 13,
            "covalent_unit_count": 1,
        }
    ]
    rows = build_compound_annotation_rows(annotations, links, compounds=compounds)
    assert len(rows) == 2
    plain = next(r for r in rows if not r["is_complete_variant"])
    complete = next(r for r in rows if r["is_complete_variant"])
    assert plain["base_heading"] == "Solubility"
    assert plain["has_complete_sibling"] is True
    assert plain["parsed_value"] == pytest.approx(3.0)
    assert plain["smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O"
    assert complete["base_heading"] == "Solubility"
    assert complete["has_complete_sibling"] is True
    assert complete["parsed_value"] == pytest.approx(3.3)
    assert complete["covalent_unit_count"] == 1

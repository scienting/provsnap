# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""RCSB-specific deterministic derivation transforms for `derive_run`.

Implements the three RCSB analysis-ready Parquet derivation transforms
(ADR 0027, ADR 0108):

- `rcsb_complex_table` (`provsnap.rcsb_complex_table`, version 1)
- `rcsb_protein_ml_table` (`provsnap.rcsb_protein_ml_table`, version 1)
- `rcsb_pubchem_join` (`provsnap.rcsb_pubchem_join`, version 1)
"""

from typing import Final

import pyarrow as pa

from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import JsonValue
from provsnap._core.lock import Lock
from provsnap._core.rcsb_analysis import (
    RCSB_COMPLEX_TABLE_TRANSFORM,
    RCSB_PROTEIN_ML_TABLE_TRANSFORM,
    RCSB_PUBCHEM_JOIN_TRANSFORM,
    build_complex_rows,
    build_protein_ml_rows,
    build_rcsb_pubchem_join_rows,
)
from provsnap._engine.pubchem_derivations import (
    _derived_description,
    _load_optional_parent_table,
    _load_parent_table,
    _write_derived_rows,
)
from provsnap._store.store import RunStore
from provsnap._store.tables import ParquetTableStore

__all__ = [
    "RCSB_TRANSFORMS",
    "derive_rcsb_transform",
]

RCSB_TRANSFORMS: Final = frozenset(
    {
        "rcsb_complex_table",
        "rcsb_protein_ml_table",
        "rcsb_pubchem_join",
    }
)

_DERIVED_COMPLEXES_NAME: Final = "derived.rcsb_complexes"
_DERIVED_PROTEIN_ML_NAME: Final = "derived.rcsb_protein_ml"
_DERIVED_PUBCHEM_JOIN_NAME: Final = "derived.rcsb_pubchem_join"

_COMPLEXES_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("pdb_id", pa.string(), nullable=False),
        pa.field("provenance_source", pa.string(), nullable=False),
        pa.field("experimental_methods_json", pa.string(), nullable=False),
        pa.field("resolution_angstrom", pa.float64(), nullable=True),
        pa.field("r_free", pa.float64(), nullable=True),
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("ligand_name", pa.string(), nullable=True),
        pa.field("formula", pa.string(), nullable=True),
        pa.field("formula_weight", pa.float64(), nullable=True),
        pa.field("is_ligand_of_interest", pa.bool_(), nullable=True),
        pa.field("is_crystallization_artifact", pa.bool_(), nullable=False),
        pa.field("artifact_category", pa.string(), nullable=True),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("drugbank_id", pa.string(), nullable=True),
        pa.field("chembl_id", pa.string(), nullable=True),
        pa.field("pubchem_cid", pa.string(), nullable=True),
        pa.field("asym_id", pa.string(), nullable=True),
        pa.field("auth_asym_id", pa.string(), nullable=True),
        pa.field("rscc", pa.float64(), nullable=True),
        pa.field("rsr", pa.float64(), nullable=True),
        pa.field("lldf", pa.float64(), nullable=True),
        pa.field("occupancy", pa.float64(), nullable=True),
        pa.field("average_b_factor", pa.float64(), nullable=True),
        pa.field("mogul_bonds_rmsz", pa.float64(), nullable=True),
        pa.field("mogul_angles_rmsz", pa.float64(), nullable=True),
        pa.field("is_covalent", pa.bool_(), nullable=True),
        pa.field("affinity_type", pa.string(), nullable=True),
        pa.field("affinity_value", pa.float64(), nullable=True),
        pa.field("affinity_unit", pa.string(), nullable=True),
        pa.field("affinity_symbol", pa.string(), nullable=True),
        pa.field("affinity_value_um", pa.float64(), nullable=True),
        pa.field("p_affinity", pa.float64(), nullable=True),
        pa.field("affinity_provenance", pa.string(), nullable=True),
        pa.field("uniprot_accessions_json", pa.string(), nullable=False),
        pa.field("taxon_ids_json", pa.string(), nullable=False),
    ]
)

_PROTEIN_ML_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("pdb_id", pa.string(), nullable=False),
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("provenance_source", pa.string(), nullable=False),
        pa.field("experimental_methods_json", pa.string(), nullable=False),
        pa.field("resolution_angstrom", pa.float64(), nullable=True),
        pa.field("r_work", pa.float64(), nullable=True),
        pa.field("r_free", pa.float64(), nullable=True),
        pa.field("global_plddt", pa.float64(), nullable=True),
        pa.field("sequence", pa.string(), nullable=False),
        pa.field("sequence_raw", pa.string(), nullable=True),
        pa.field("sequence_sha256", pa.string(), nullable=False),
        pa.field("length", pa.int64(), nullable=False),
        pa.field("molecule_type", pa.string(), nullable=False),
        pa.field("taxon_ids", pa.list_(pa.int64()), nullable=True),
        pa.field("organism_names_json", pa.string(), nullable=False),
        pa.field("uniprot_accessions_json", pa.string(), nullable=False),
        pa.field("ec_numbers_json", pa.string(), nullable=False),
        pa.field("asym_ids_json", pa.string(), nullable=False),
        pa.field("mutation_count", pa.int64(), nullable=True),
        pa.field("formula_weight_kda", pa.float64(), nullable=True),
        pa.field("cluster_id_30", pa.int64(), nullable=True),
        pa.field("cluster_id_50", pa.int64(), nullable=True),
        pa.field("cluster_id_70", pa.int64(), nullable=True),
        pa.field("cluster_id_90", pa.int64(), nullable=True),
        pa.field("cluster_id_95", pa.int64(), nullable=True),
        pa.field("cluster_id_100", pa.int64(), nullable=True),
        pa.field("chain_instance_count", pa.int64(), nullable=False),
        pa.field("mean_clashscore", pa.float64(), nullable=True),
        pa.field("max_ramachandran_outliers_percent", pa.float64(), nullable=True),
        pa.field("max_rotamer_outliers_percent", pa.float64(), nullable=True),
        pa.field("max_rsrz_outliers_percent", pa.float64(), nullable=True),
        pa.field("total_modeled_residues", pa.int64(), nullable=True),
        pa.field("total_unmodeled_residues", pa.int64(), nullable=True),
        pa.field("primary_oligomeric_count", pa.int64(), nullable=True),
        pa.field("primary_oligomeric_details", pa.string(), nullable=True),
        pa.field("primary_symmetry_symbol", pa.string(), nullable=True),
        pa.field("primary_stoichiometry_json", pa.string(), nullable=False),
    ]
)

_PUBCHEM_JOIN_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("pdb_id", pa.string(), nullable=False),
        pa.field("provenance_source", pa.string(), nullable=False),
        pa.field("resolution_angstrom", pa.float64(), nullable=True),
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("join_key", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=False),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("rcsb_smiles", pa.string(), nullable=True),
        pa.field("pubchem_smiles", pa.string(), nullable=True),
        pa.field("molecular_formula", pa.string(), nullable=True),
        pa.field("molecular_weight", pa.string(), nullable=True),
        pa.field("xlogp", pa.float64(), nullable=True),
        pa.field("tpsa", pa.float64(), nullable=True),
        pa.field("h_bond_donor_count", pa.int64(), nullable=True),
        pa.field("h_bond_acceptor_count", pa.int64(), nullable=True),
        pa.field("rotatable_bond_count", pa.int64(), nullable=True),
    ]
)


async def derive_rcsb_transform(
    *,
    transform: str,
    parent: Lock,
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    """Run one of the three built-in RCSB derivation transforms.

    Args:
        transform: Transform name in `RCSB_TRANSFORMS`.
        parent: Parsed parent lockfile.
        store: Open writable `RunStore`.
        tables: `ParquetTableStore` bound to `store`.

    Returns:
        `(content_entry, licensing_entry, remaining_licenses)` for lock assembly.
    """
    if transform == "rcsb_complex_table":
        return await _derive_complex_table(parent, store=store, tables=tables)
    if transform == "rcsb_protein_ml_table":
        return await _derive_protein_ml_table(parent, store=store, tables=tables)
    return await _derive_pubchem_join(parent, store=store, tables=tables)


async def _derive_complex_table(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    entries_loaded = await _load_parent_table(
        parent, "rcsb.entries", store=store, tables=tables
    )
    ligands_loaded = await _load_parent_table(
        parent, "rcsb.ligands", store=store, tables=tables
    )
    np_inst_loaded = await _load_optional_parent_table(
        parent, "rcsb.nonpolymer_instances", store=store, tables=tables
    )
    aff_loaded = await _load_optional_parent_table(
        parent, "rcsb.binding_affinities", store=store, tables=tables
    )
    poly_loaded = await _load_optional_parent_table(
        parent, "rcsb.polymer_entities", store=store, tables=tables
    )

    tiers: list[str] = []
    derived_from: list[dict[str, str]] = []
    for loaded in (
        entries_loaded,
        ligands_loaded,
        np_inst_loaded,
        aff_loaded,
        poly_loaded,
    ):
        if loaded is not None:
            entry, _, _ = loaded
            tiers.append(entry.tier)
            derived_from.append({"kind": "record_set", "digest": entry.root_sha256})

    rows = build_complex_rows(
        entries=entries_loaded[2].to_pylist(),
        ligands=ligands_loaded[2].to_pylist(),
        nonpolymer_instances=(
            None if np_inst_loaded is None else np_inst_loaded[2].to_pylist()
        ),
        binding_affinities=(
            None if aff_loaded is None else aff_loaded[2].to_pylist()
        ),
        polymer_entities=(
            None if poly_loaded is None else poly_loaded[2].to_pylist()
        ),
    )
    desc = _derived_description(
        _COMPLEXES_SCHEMA,
        "initial_release_date",
        extra_roles={
            "resolution_angstrom": {
                "role": "property",
                "unit": "angstrom",
                "method": "reported",
            },
            "smiles": {"role": "molecule.smiles"},
            "inchikey": {"role": "molecule.inchikey"},
            "affinity_value_um": {
                "role": "property",
                "unit": "micromolar",
                "method": "RCSB_Binding_Affinity",
            },
            "p_affinity": {
                "role": "property",
                "unit": "negative_log10_molar",
                "method": "minus_log10_molar",
            },
        },
    )
    return await _write_derived_rows(
        name=_DERIVED_COMPLEXES_NAME,
        schema=_COMPLEXES_SCHEMA,
        description=desc,
        rows=rows,
        tiers=tiers,
        derived_from=derived_from,
        transform_obj={
            "id": RCSB_COMPLEX_TABLE_TRANSFORM,
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )


async def _derive_protein_ml_table(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    entries_loaded = await _load_parent_table(
        parent, "rcsb.entries", store=store, tables=tables
    )
    poly_loaded = await _load_parent_table(
        parent, "rcsb.polymer_entities", store=store, tables=tables
    )
    p_inst_loaded = await _load_optional_parent_table(
        parent, "rcsb.polymer_instances", store=store, tables=tables
    )
    asm_loaded = await _load_optional_parent_table(
        parent, "rcsb.assemblies", store=store, tables=tables
    )

    tiers: list[str] = []
    derived_from: list[dict[str, str]] = []
    for loaded in (entries_loaded, poly_loaded, p_inst_loaded, asm_loaded):
        if loaded is not None:
            entry, _, _ = loaded
            tiers.append(entry.tier)
            derived_from.append({"kind": "record_set", "digest": entry.root_sha256})

    rows = build_protein_ml_rows(
        entries=entries_loaded[2].to_pylist(),
        polymer_entities=poly_loaded[2].to_pylist(),
        polymer_instances=(
            None if p_inst_loaded is None else p_inst_loaded[2].to_pylist()
        ),
        assemblies=None if asm_loaded is None else asm_loaded[2].to_pylist(),
    )
    desc = describe_schema(
        _PROTEIN_ML_SCHEMA,
        {
            "_id": {"role": "key"},
            "_public_on": {
                "role": "date.public",
                "basis": "initial_release_date",
                "bound": "lower_bound",
                "accession": False,
            },
            "resolution_angstrom": {
                "role": "property",
                "unit": "angstrom",
                "method": "reported",
            },
            "sequence": {"role": "sequence.polymer"},
            "sequence_sha256": {
                "role": "sequence.digest",
                "digest_of": "sequence",
                "molecule_type_column": "molecule_type",
            },
            "taxon_ids": {"role": "taxon"},
        },
        frozenset(_PROTEIN_ML_SCHEMA.names) - {"length"},
    )
    return await _write_derived_rows(
        name=_DERIVED_PROTEIN_ML_NAME,
        schema=_PROTEIN_ML_SCHEMA,
        description=desc,
        rows=rows,
        tiers=tiers,
        derived_from=derived_from,
        transform_obj={
            "id": RCSB_PROTEIN_ML_TABLE_TRANSFORM,
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )


async def _derive_pubchem_join(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    ligands_loaded = await _load_parent_table(
        parent, "rcsb.ligands", store=store, tables=tables
    )
    compounds_loaded = await _load_parent_table(
        parent, "pubchem.compounds", store=store, tables=tables
    )
    entries_loaded = await _load_optional_parent_table(
        parent, "rcsb.entries", store=store, tables=tables
    )

    tiers: list[str] = []
    derived_from: list[dict[str, str]] = []
    for loaded in (ligands_loaded, compounds_loaded, entries_loaded):
        if loaded is not None:
            entry, _, _ = loaded
            tiers.append(entry.tier)
            derived_from.append({"kind": "record_set", "digest": entry.root_sha256})

    rows = build_rcsb_pubchem_join_rows(
        ligands=ligands_loaded[2].to_pylist(),
        compounds=compounds_loaded[2].to_pylist(),
        entries=None if entries_loaded is None else entries_loaded[2].to_pylist(),
    )
    desc = _derived_description(
        _PUBCHEM_JOIN_SCHEMA,
        "initial_release_date",
        extra_roles={
            "resolution_angstrom": {
                "role": "property",
                "unit": "angstrom",
                "method": "reported",
            },
            "inchikey": {"role": "molecule.inchikey"},
            "rcsb_smiles": {"role": "molecule.smiles"},
            "pubchem_smiles": {"role": "molecule.smiles"},
            "xlogp": {
                "role": "property",
                "unit": "log10_partition_ratio",
                "method": "XLogP3",
            },
            "tpsa": {
                "role": "property",
                "unit": "square_angstrom",
                "method": "Cactvs",
            },
        },
    )
    return await _write_derived_rows(
        name=_DERIVED_PUBCHEM_JOIN_NAME,
        schema=_PUBCHEM_JOIN_SCHEMA,
        description=desc,
        rows=rows,
        tiers=tiers,
        derived_from=derived_from,
        transform_obj={
            "id": RCSB_PUBCHEM_JOIN_TRANSFORM,
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )

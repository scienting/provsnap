# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Arrow schemas, declarations, and batch builders for `rcsb` v2 (ADR 0107)."""

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final

import pyarrow as pa

from provsnap._core.sequences import canonical_sequence, sequence_sha256
from provsnap._core.values import date_of
from provsnap.sources import ColumnRole, RecordSetDeclaration, Retrieved
from provsnap.sources.rcsb.responses import RcsbEntry

ENTRIES: Final = "rcsb.entries"
POLYMER_ENTITIES: Final = "rcsb.polymer_entities"
LIGANDS: Final = "rcsb.ligands"
FILES: Final = "rcsb.files"
ASSEMBLIES: Final = "rcsb.assemblies"
BINDING_AFFINITIES: Final = "rcsb.binding_affinities"
NONPOLYMER_INSTANCES: Final = "rcsb.nonpolymer_instances"
POLYMER_INSTANCES: Final = "rcsb.polymer_instances"
CITATIONS: Final = "rcsb.citations"

_PUBLIC_ON = ColumnRole(
    role="date.public",
    basis="initial_release_date",
    bound="exact",
    accession=True,
)
_RESERVED = (
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32(), nullable=True),
    pa.field("_public_precision", pa.string(), nullable=False),
)
_PDB_ID_FIELD = pa.field("pdb_id", pa.string(), nullable=False)
_ENTRY_ID_FIELD = pa.field("entry_id", pa.string(), nullable=False)
_PROVENANCE_SOURCE_FIELD = pa.field("provenance_source", pa.string(), nullable=False)

_POLYMER_TYPE_MAP: Final[Mapping[str, str]] = {
    "Protein": "protein",
    "DNA": "dna",
    "RNA": "rna",
    "NA-hybrid": "na_hybrid",
}

ENTRIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("title", pa.string(), nullable=True),
        pa.field("experimental_methods", pa.list_(pa.string()), nullable=False),
        pa.field("resolution_angstrom", pa.float64(), nullable=True),
        pa.field("r_work", pa.float64(), nullable=True),
        pa.field("r_free", pa.float64(), nullable=True),
        pa.field("space_group", pa.string(), nullable=True),
        pa.field("refinement_software", pa.list_(pa.string()), nullable=False),
        pa.field("polymer_entity_count", pa.int64(), nullable=True),
        pa.field("nonpolymer_entity_count", pa.int64(), nullable=True),
        pa.field("water_count", pa.int64(), nullable=True),
        pa.field("assembly_count", pa.int64(), nullable=True),
        pa.field("molecular_weight_kda", pa.float64(), nullable=True),
        pa.field("keywords", pa.list_(pa.string()), nullable=False),
        pa.field("global_plddt", pa.float64(), nullable=True),
        pa.field("deposit_date", pa.date32(), nullable=True),
        pa.field("revision_date", pa.date32(), nullable=True),
        pa.field("major_revision", pa.int64(), nullable=False),
        pa.field("minor_revision", pa.int64(), nullable=False),
    ]
)

POLYMER_ENTITIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("sequence", pa.string(), nullable=False),
        pa.field("sequence_raw", pa.string(), nullable=True),
        pa.field("sequence_sha256", pa.string(), nullable=False),
        pa.field("length", pa.int64(), nullable=False),
        pa.field("molecule_type", pa.string(), nullable=False),
        pa.field("taxon_ids", pa.list_(pa.int64()), nullable=True),
        pa.field("organism_names", pa.list_(pa.string()), nullable=False),
        pa.field("expression_hosts", pa.list_(pa.string()), nullable=False),
        pa.field("uniprot_accessions", pa.list_(pa.string()), nullable=False),
        pa.field("gene_names", pa.list_(pa.string()), nullable=False),
        pa.field("ec_numbers", pa.list_(pa.string()), nullable=False),
        pa.field("asym_ids", pa.list_(pa.string()), nullable=False),
        pa.field("auth_asym_ids", pa.list_(pa.string()), nullable=False),
        pa.field("mutation_count", pa.int64(), nullable=True),
        pa.field("formula_weight_kda", pa.float64(), nullable=True),
        pa.field("description", pa.string(), nullable=True),
        pa.field("cluster_id_30", pa.int64(), nullable=True),
        pa.field("cluster_id_50", pa.int64(), nullable=True),
        pa.field("cluster_id_70", pa.int64(), nullable=True),
        pa.field("cluster_id_90", pa.int64(), nullable=True),
        pa.field("cluster_id_95", pa.int64(), nullable=True),
        pa.field("cluster_id_100", pa.int64(), nullable=True),
    ]
)

LIGANDS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("name", pa.string(), nullable=True),
        pa.field("formula", pa.string(), nullable=True),
        pa.field("formula_weight", pa.float64(), nullable=True),
        pa.field("comp_type", pa.string(), nullable=True),
        pa.field("is_ligand_of_interest", pa.bool_(), nullable=True),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("inchi", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("drugbank_id", pa.string(), nullable=True),
        pa.field("chembl_id", pa.string(), nullable=True),
        pa.field("pubchem_cid", pa.string(), nullable=True),
    ]
)

FILES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("file_kind", pa.string(), nullable=False),
        pa.field("file_qualifier", pa.string(), nullable=True),
        pa.field("major_revision", pa.int64(), nullable=False),
        pa.field("minor_revision", pa.int64(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("raw_sha256", pa.string(), nullable=False),
        pa.field("raw_size", pa.int64(), nullable=False),
    ]
)

ASSEMBLIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("assembly_id", pa.string(), nullable=False),
        pa.field("oligomeric_count", pa.int64(), nullable=True),
        pa.field("oligomeric_details", pa.string(), nullable=True),
        pa.field("polymer_entity_instance_count", pa.int64(), nullable=True),
        pa.field("nonpolymer_entity_instance_count", pa.int64(), nullable=True),
        pa.field("symmetry_symbol", pa.string(), nullable=True),
        pa.field("symmetry_type", pa.string(), nullable=True),
        pa.field("stoichiometry", pa.list_(pa.string()), nullable=False),
        pa.field("polymer_composition", pa.string(), nullable=True),
    ]
)

BINDING_AFFINITIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("affinity_type", pa.string(), nullable=False),
        pa.field("value", pa.float64(), nullable=True),
        pa.field("unit", pa.string(), nullable=True),
        pa.field("symbol", pa.string(), nullable=True),
        pa.field("provenance_code", pa.string(), nullable=True),
        pa.field("link", pa.string(), nullable=True),
        pa.field("reference_sequence_identity", pa.int64(), nullable=True),
    ]
)

NONPOLYMER_INSTANCES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("asym_id", pa.string(), nullable=False),
        pa.field("auth_asym_id", pa.string(), nullable=True),
        pa.field("auth_seq_id", pa.string(), nullable=True),
        pa.field("rscc", pa.float64(), nullable=True),
        pa.field("rsr", pa.float64(), nullable=True),
        pa.field("lldf", pa.float64(), nullable=True),
        pa.field("occupancy", pa.float64(), nullable=True),
        pa.field("average_b_factor", pa.float64(), nullable=True),
        pa.field("mogul_bonds_rmsz", pa.float64(), nullable=True),
        pa.field("mogul_angles_rmsz", pa.float64(), nullable=True),
        pa.field("is_covalent", pa.bool_(), nullable=False),
    ]
)

POLYMER_INSTANCES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("asym_id", pa.string(), nullable=False),
        pa.field("auth_asym_id", pa.string(), nullable=True),
        pa.field("clashscore", pa.float64(), nullable=True),
        pa.field("ramachandran_outliers_percent", pa.float64(), nullable=True),
        pa.field("rotamer_outliers_percent", pa.float64(), nullable=True),
        pa.field("rsrz_outliers_percent", pa.float64(), nullable=True),
        pa.field("unmodeled_residue_count", pa.int64(), nullable=True),
        pa.field("modeled_residue_count", pa.int64(), nullable=True),
    ]
)

CITATIONS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        _PROVENANCE_SOURCE_FIELD,
        pa.field("citation_id", pa.string(), nullable=False),
        pa.field("is_primary", pa.bool_(), nullable=False),
        pa.field("title", pa.string(), nullable=True),
        pa.field("journal", pa.string(), nullable=True),
        pa.field("year", pa.int64(), nullable=True),
        pa.field("pmid", pa.int64(), nullable=True),
        pa.field("doi", pa.string(), nullable=True),
    ]
)

_UNIT_1 = ColumnRole(role="property", unit="1", method="reported")

RECORD_SET_DECLARATIONS: Final[Mapping[str, RecordSetDeclaration]] = MappingProxyType(
    {
        ENTRIES: RecordSetDeclaration(
            schema=ENTRIES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "resolution_angstrom": ColumnRole(
                    role="property", unit="angstrom", method="reported"
                ),
                "r_work": _UNIT_1,
                "r_free": _UNIT_1,
                "molecular_weight_kda": ColumnRole(
                    role="property", unit="kDa", method="reported"
                ),
                "global_plddt": _UNIT_1,
                "deposit_date": ColumnRole(
                    role="date.deposited", basis="deposit_date", bound="exact"
                ),
                "revision_date": ColumnRole(
                    role="date.modified", basis="revision_date", bound="exact"
                ),
            },
            hashed=frozenset(ENTRIES_SCHEMA.names),
            id_prefix="pdb",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        POLYMER_ENTITIES: RecordSetDeclaration(
            schema=POLYMER_ENTITIES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "sequence": ColumnRole(role="sequence.polymer"),
                "sequence_sha256": ColumnRole(
                    role="sequence.digest",
                    digest_of="sequence",
                    molecule_type_column="molecule_type",
                ),
                "taxon_ids": ColumnRole(role="taxon"),
                "formula_weight_kda": ColumnRole(
                    role="property", unit="kDa", method="reported"
                ),
            },
            hashed=frozenset(POLYMER_ENTITIES_SCHEMA.names) - {"length"},
            id_prefix="pdb.entity",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        LIGANDS: RecordSetDeclaration(
            schema=LIGANDS_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "formula_weight": ColumnRole(
                    role="property", unit="Da", method="reported"
                ),
                "smiles": ColumnRole(role="molecule.smiles"),
                "inchi": ColumnRole(role="molecule.inchi"),
                "inchikey": ColumnRole(role="molecule.inchikey"),
            },
            hashed=frozenset(LIGANDS_SCHEMA.names),
            id_prefix="pdb.ligand",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        FILES: RecordSetDeclaration(
            schema=FILES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "content_sha256": ColumnRole(role="structure.file"),
            },
            hashed=frozenset(FILES_SCHEMA.names) - {"raw_sha256", "raw_size"},
            id_prefix="pdb.file",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        ASSEMBLIES: RecordSetDeclaration(
            schema=ASSEMBLIES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
            },
            hashed=frozenset(ASSEMBLIES_SCHEMA.names),
            id_prefix="pdb.assembly",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        BINDING_AFFINITIES: RecordSetDeclaration(
            schema=BINDING_AFFINITIES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "value": _UNIT_1,
            },
            hashed=frozenset(BINDING_AFFINITIES_SCHEMA.names),
            id_prefix="pdb.affinity",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        NONPOLYMER_INSTANCES: RecordSetDeclaration(
            schema=NONPOLYMER_INSTANCES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "rscc": _UNIT_1,
                "rsr": _UNIT_1,
                "lldf": _UNIT_1,
                "occupancy": _UNIT_1,
                "average_b_factor": ColumnRole(
                    role="property", unit="angstrom^2", method="reported"
                ),
                "mogul_bonds_rmsz": _UNIT_1,
                "mogul_angles_rmsz": _UNIT_1,
            },
            hashed=frozenset(NONPOLYMER_INSTANCES_SCHEMA.names),
            id_prefix="pdb.nonpolymer_instance",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        POLYMER_INSTANCES: RecordSetDeclaration(
            schema=POLYMER_INSTANCES_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
                "clashscore": _UNIT_1,
                "ramachandran_outliers_percent": ColumnRole(
                    role="property", unit="%", method="reported"
                ),
                "rotamer_outliers_percent": ColumnRole(
                    role="property", unit="%", method="reported"
                ),
                "rsrz_outliers_percent": ColumnRole(
                    role="property", unit="%", method="reported"
                ),
            },
            hashed=frozenset(POLYMER_INSTANCES_SCHEMA.names),
            id_prefix="pdb.polymer_instance",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
        CITATIONS: RecordSetDeclaration(
            schema=CITATIONS_SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": _PUBLIC_ON,
                "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
            },
            hashed=frozenset(CITATIONS_SCHEMA.names),
            id_prefix="pdb.citation",
            tier="membership",
            inputs="observed",
            selected_by="pdb_id",
        ),
    }
)


def _batch_from_rows(
    rows: list[dict[str, object]], schema: pa.Schema
) -> pa.RecordBatch:
    if not rows:
        return pa.RecordBatch.from_pydict(
            {name: [] for name in schema.names}, schema=schema
        )
    return pa.RecordBatch.from_pylist(rows, schema=schema)


def entries_batch(entries: Sequence[RcsbEntry]) -> pa.RecordBatch:
    """Build an `rcsb.entries` record batch."""
    rows: list[dict[str, object]] = [
        {
            "_id": f"pdb:{e.pdb_id}",
            "_public_on": date_of(e.public_day),
            "_public_precision": "day",
            "pdb_id": e.pdb_id,
            "provenance_source": e.provenance_source,
            "title": e.title,
            "experimental_methods": list(e.experimental_methods),
            "resolution_angstrom": e.resolution_angstrom,
            "r_work": e.r_work,
            "r_free": e.r_free,
            "space_group": e.space_group,
            "refinement_software": list(e.refinement_software),
            "polymer_entity_count": e.polymer_entity_count,
            "nonpolymer_entity_count": e.nonpolymer_entity_count,
            "water_count": e.water_count,
            "assembly_count": e.assembly_count,
            "molecular_weight_kda": e.molecular_weight_kda,
            "keywords": list(e.keywords),
            "global_plddt": e.global_plddt,
            "deposit_date": e.deposit_date,
            "revision_date": e.revision_date,
            "major_revision": e.major_revision,
            "minor_revision": e.minor_revision,
        }
        for e in entries
    ]
    return _batch_from_rows(rows, ENTRIES_SCHEMA)


def polymer_batch(
    entries: Sequence[RcsbEntry],
    *,
    matched_entities: frozenset[tuple[str, str]] | None = None,
) -> pa.RecordBatch:
    """Build an `rcsb.polymer_entities` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for p in e.polymer_entities:
            if (
                matched_entities is not None
                and (e.pdb_id, p.entity_id) not in matched_entities
            ):
                continue
            mol_type = _POLYMER_TYPE_MAP.get(p.polymer_type or "", "other")
            canon_seq = canonical_sequence(p.sequence)
            rows.append(
                {
                    "_id": f"pdb.entity:{e.pdb_id}_{p.entity_id}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "entity_id": p.entity_id,
                    "sequence": p.sequence,
                    "sequence_raw": p.sequence_raw,
                    "sequence_sha256": sequence_sha256(p.sequence),
                    "length": len(canon_seq),
                    "molecule_type": mol_type,
                    "taxon_ids": None if p.taxon_ids is None else list(p.taxon_ids),
                    "organism_names": list(p.organism_names),
                    "expression_hosts": list(p.expression_hosts),
                    "uniprot_accessions": list(p.uniprot_accessions),
                    "gene_names": list(p.gene_names),
                    "ec_numbers": list(p.ec_numbers),
                    "asym_ids": list(p.asym_ids),
                    "auth_asym_ids": list(p.auth_asym_ids),
                    "mutation_count": p.mutation_count,
                    "formula_weight_kda": p.formula_weight_kda,
                    "description": p.description,
                    "cluster_id_30": p.cluster_id_30,
                    "cluster_id_50": p.cluster_id_50,
                    "cluster_id_70": p.cluster_id_70,
                    "cluster_id_90": p.cluster_id_90,
                    "cluster_id_95": p.cluster_id_95,
                    "cluster_id_100": p.cluster_id_100,
                }
            )
    return _batch_from_rows(rows, POLYMER_ENTITIES_SCHEMA)


def ligands_batch(
    entries: Sequence[RcsbEntry],
    *,
    matched_entities: frozenset[tuple[str, str]] | None = None,
) -> pa.RecordBatch:
    """Build an `rcsb.ligands` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for lig in e.ligands:
            if (
                matched_entities is not None
                and (e.pdb_id, lig.entity_id) not in matched_entities
            ):
                continue
            rows.append(
                {
                    "_id": f"pdb.ligand:{e.pdb_id}_{lig.entity_id}_{lig.comp_id}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "entity_id": lig.entity_id,
                    "comp_id": lig.comp_id,
                    "name": lig.name,
                    "formula": lig.formula,
                    "formula_weight": lig.formula_weight,
                    "comp_type": lig.comp_type,
                    "is_ligand_of_interest": lig.is_ligand_of_interest,
                    "smiles": lig.smiles,
                    "inchi": lig.inchi,
                    "inchikey": lig.inchikey,
                    "drugbank_id": lig.drugbank_id,
                    "chembl_id": lig.chembl_id,
                    "pubchem_cid": lig.pubchem_cid,
                }
            )
    return _batch_from_rows(rows, LIGANDS_SCHEMA)


def assemblies_batch(
    entries: Sequence[RcsbEntry],
    *,
    matched_assemblies: frozenset[tuple[str, str]] | None = None,
) -> pa.RecordBatch:
    """Build an `rcsb.assemblies` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for asm in e.assemblies:
            if (
                matched_assemblies is not None
                and (e.pdb_id, asm.assembly_id) not in matched_assemblies
            ):
                continue
            rows.append(
                {
                    "_id": f"pdb.assembly:{e.pdb_id}_{asm.assembly_id}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "assembly_id": asm.assembly_id,
                    "oligomeric_count": asm.oligomeric_count,
                    "oligomeric_details": asm.oligomeric_details,
                    "polymer_entity_instance_count": asm.polymer_entity_instance_count,
                    "nonpolymer_entity_instance_count": (
                        asm.nonpolymer_entity_instance_count
                    ),
                    "symmetry_symbol": asm.symmetry_symbol,
                    "symmetry_type": asm.symmetry_type,
                    "stoichiometry": list(asm.stoichiometry),
                    "polymer_composition": asm.polymer_composition,
                }
            )
    return _batch_from_rows(rows, ASSEMBLIES_SCHEMA)


def binding_affinities_batch(entries: Sequence[RcsbEntry]) -> pa.RecordBatch:
    """Build an `rcsb.binding_affinities` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for idx, aff in enumerate(e.binding_affinities):
            rows.append(
                {
                    "_id": f"pdb.affinity:{e.pdb_id}_{idx}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "comp_id": aff.comp_id,
                    "affinity_type": aff.affinity_type,
                    "value": aff.value,
                    "unit": aff.unit,
                    "symbol": aff.symbol,
                    "provenance_code": aff.provenance_code,
                    "link": aff.link,
                    "reference_sequence_identity": aff.reference_sequence_identity,
                }
            )
    return _batch_from_rows(rows, BINDING_AFFINITIES_SCHEMA)


def nonpolymer_instances_batch(
    entries: Sequence[RcsbEntry],
    *,
    matched_entities: frozenset[tuple[str, str]] | None = None,
) -> pa.RecordBatch:
    """Build an `rcsb.nonpolymer_instances` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for inst in e.nonpolymer_instances:
            if (
                matched_entities is not None
                and (e.pdb_id, inst.entity_id) not in matched_entities
            ):
                continue
            rows.append(
                {
                    "_id": f"pdb.nonpolymer_instance:{e.pdb_id}_{inst.asym_id}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "entity_id": inst.entity_id,
                    "comp_id": inst.comp_id,
                    "asym_id": inst.asym_id,
                    "auth_asym_id": inst.auth_asym_id,
                    "auth_seq_id": inst.auth_seq_id,
                    "rscc": inst.rscc,
                    "rsr": inst.rsr,
                    "lldf": inst.lldf,
                    "occupancy": inst.occupancy,
                    "average_b_factor": inst.average_b_factor,
                    "mogul_bonds_rmsz": inst.mogul_bonds_rmsz,
                    "mogul_angles_rmsz": inst.mogul_angles_rmsz,
                    "is_covalent": inst.is_covalent,
                }
            )
    return _batch_from_rows(rows, NONPOLYMER_INSTANCES_SCHEMA)


def polymer_instances_batch(
    entries: Sequence[RcsbEntry],
    *,
    matched_entities: frozenset[tuple[str, str]] | None = None,
) -> pa.RecordBatch:
    """Build an `rcsb.polymer_instances` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        for inst in e.polymer_instances:
            if (
                matched_entities is not None
                and (e.pdb_id, inst.entity_id) not in matched_entities
            ):
                continue
            rows.append(
                {
                    "_id": f"pdb.polymer_instance:{e.pdb_id}_{inst.asym_id}",
                    "_public_on": pub,
                    "_public_precision": "day",
                    "pdb_id": e.pdb_id,
                    "entry_id": eid,
                    "provenance_source": e.provenance_source,
                    "entity_id": inst.entity_id,
                    "asym_id": inst.asym_id,
                    "auth_asym_id": inst.auth_asym_id,
                    "clashscore": inst.clashscore,
                    "ramachandran_outliers_percent": (
                        inst.ramachandran_outliers_percent
                    ),
                    "rotamer_outliers_percent": inst.rotamer_outliers_percent,
                    "rsrz_outliers_percent": inst.rsrz_outliers_percent,
                    "unmodeled_residue_count": inst.unmodeled_residue_count,
                    "modeled_residue_count": inst.modeled_residue_count,
                }
            )
    return _batch_from_rows(rows, POLYMER_INSTANCES_SCHEMA)


def citations_batch(entries: Sequence[RcsbEntry]) -> pa.RecordBatch:
    """Build an `rcsb.citations` record batch."""
    rows: list[dict[str, object]] = []
    for e in entries:
        pub = date_of(e.public_day)
        eid = f"pdb:{e.pdb_id}"
        rows.extend(
            {
                "_id": f"pdb.citation:{e.pdb_id}_{cit.citation_id}",
                "_public_on": pub,
                "_public_precision": "day",
                "pdb_id": e.pdb_id,
                "entry_id": eid,
                "provenance_source": e.provenance_source,
                "citation_id": cit.citation_id,
                "is_primary": cit.is_primary,
                "title": cit.title,
                "journal": cit.journal,
                "year": cit.year,
                "pmid": cit.pmid,
                "doi": cit.doi,
            }
            for cit in e.citations
        )
    return _batch_from_rows(rows, CITATIONS_SCHEMA)


def file_batch(  # noqa: PLR0913 - explicit file metadata fields
    *,
    record_id: str,
    pdb_id: str,
    provenance_source: str,
    file_kind: str,
    file_qualifier: str | None,
    public_day: int,
    major_revision: int,
    minor_revision: int,
    retrieved: Retrieved,
) -> pa.RecordBatch:
    """Build a single-row `rcsb.files` record batch."""
    row: dict[str, object] = {
        "_id": record_id,
        "_public_on": date_of(public_day),
        "_public_precision": "day",
        "pdb_id": pdb_id,
        "entry_id": f"pdb:{pdb_id}",
        "provenance_source": provenance_source,
        "file_kind": file_kind,
        "file_qualifier": file_qualifier,
        "major_revision": major_revision,
        "minor_revision": minor_revision,
        "content_sha256": retrieved.content_sha256,
        "raw_sha256": retrieved.raw_sha256,
        "raw_size": retrieved.size,
    }
    return _batch_from_rows([row], FILES_SCHEMA)


__all__ = [
    "ASSEMBLIES",
    "ASSEMBLIES_SCHEMA",
    "BINDING_AFFINITIES",
    "BINDING_AFFINITIES_SCHEMA",
    "CITATIONS",
    "CITATIONS_SCHEMA",
    "ENTRIES",
    "ENTRIES_SCHEMA",
    "FILES",
    "FILES_SCHEMA",
    "LIGANDS",
    "LIGANDS_SCHEMA",
    "NONPOLYMER_INSTANCES",
    "NONPOLYMER_INSTANCES_SCHEMA",
    "POLYMER_ENTITIES",
    "POLYMER_ENTITIES_SCHEMA",
    "POLYMER_INSTANCES",
    "POLYMER_INSTANCES_SCHEMA",
    "RECORD_SET_DECLARATIONS",
    "assemblies_batch",
    "binding_affinities_batch",
    "citations_batch",
    "entries_batch",
    "file_batch",
    "ligands_batch",
    "nonpolymer_instances_batch",
    "polymer_batch",
    "polymer_instances_batch",
]

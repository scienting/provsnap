# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure builders for analysis-ready RCSB SBDD, protein ML, and PubChem join tables.

Implements the deterministic analysis derivations of ADR 0108:

- `classify_crystallization_artifact`: flags common solvents, buffers,
  cryoprotectants, detergents, precipitants, and simple inorganic ions by CCD
  `comp_id`.
- `build_complex_rows`: assembles `derived.rcsb_complexes` rows from
  `rcsb.entries`, `rcsb.ligands`, and optional `rcsb.nonpolymer_instances`,
  `rcsb.binding_affinities`, and `rcsb.polymer_entities`, computing molar
  `affinity_value_um` and `p_affinity`.
- `build_protein_ml_rows`: assembles `derived.rcsb_protein_ml` rows (one row
  per `(pdb_id, entity_id)`) from `rcsb.entries`, `rcsb.polymer_entities`, and
  optional `rcsb.polymer_instances` and `rcsb.assemblies`.
- `build_rcsb_pubchem_join_rows`: joins `rcsb.ligands` (plus optional
  `rcsb.entries`) with `pubchem.compounds` by exact `inchikey` (with
  `pubchem_cid` fallback) and conservative row-level license resolution.

This module lives in the pure core: it uses only explicit ASCII case-folding
tables so results are identical across Python releases.
"""

import json
import string
from collections.abc import Mapping, Sequence
from typing import Final

from provsnap._core.licensing import UNVERIFIED
from provsnap._core.pubchem_analysis import compute_p_activity, normalize_molar_unit

__all__ = [
    "RCSB_COMPLEX_TABLE_TRANSFORM",
    "RCSB_PROTEIN_ML_TABLE_TRANSFORM",
    "RCSB_PUBCHEM_JOIN_TRANSFORM",
    "build_complex_rows",
    "build_protein_ml_rows",
    "build_rcsb_pubchem_join_rows",
    "classify_crystallization_artifact",
    "combine_row_licenses",
]

RCSB_COMPLEX_TABLE_TRANSFORM: Final = "provsnap.rcsb_complex_table"
RCSB_PROTEIN_ML_TABLE_TRANSFORM: Final = "provsnap.rcsb_protein_ml_table"
RCSB_PUBCHEM_JOIN_TRANSFORM: Final = "provsnap.rcsb_pubchem_join"

_ASCII_UPPER: Final = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_ASCII_WS: Final = " \t\r\n"

_ARTIFACT_CATEGORIES: Final[Mapping[str, str]] = {
    # Solvents and water
    "HOH": "solvent",
    "DOD": "solvent",
    "DMS": "solvent",
    "DMF": "solvent",
    "EOH": "solvent",
    "MOH": "solvent",
    "IPA": "solvent",
    "ACN": "solvent",
    "ACE": "solvent",
    # Cryoprotectants and polyols
    "GOL": "cryoprotectant",
    "EDO": "cryoprotectant",
    "PEG": "cryoprotectant",
    "PGE": "cryoprotectant",
    "PG4": "cryoprotectant",
    "1PE": "cryoprotectant",
    "P6G": "cryoprotectant",
    "MPD": "cryoprotectant",
    "MRD": "cryoprotectant",
    # Buffers and precipitants
    "SO4": "precipitant",
    "PO4": "buffer",
    "ACT": "buffer",
    "ACY": "buffer",
    "FMT": "buffer",
    "CIT": "buffer",
    "FLC": "buffer",
    "TRS": "buffer",
    "EPE": "buffer",
    "MES": "buffer",
    "MLA": "precipitant",
    "TAR": "precipitant",
    "TLA": "precipitant",
    "NO3": "precipitant",
    "SCN": "precipitant",
    "BME": "buffer",
    "DTT": "buffer",
    "TCE": "buffer",
    # Detergents
    "BOG": "detergent",
    "LMT": "detergent",
    "LDA": "detergent",
    "SDS": "detergent",
    # Simple inorganic ions and unknown placeholders
    "MG": "ion",
    "ZN": "ion",
    "CA": "ion",
    "NA": "ion",
    "CL": "ion",
    "K": "ion",
    "MN": "ion",
    "FE": "ion",
    "FE2": "ion",
    "CU": "ion",
    "NI": "ion",
    "CO": "ion",
    "CD": "ion",
    "BR": "ion",
    "IOD": "ion",
    "NH4": "ion",
    "UNX": "unknown",
    "UNL": "unknown",
}


def classify_crystallization_artifact(comp_id: str | None) -> tuple[bool, str | None]:
    """Classify whether a CCD `comp_id` is a common crystallization artifact.

    Args:
        comp_id: Chemical Component Dictionary identifier, or `None`.

    Returns:
        `(is_artifact, category)` where `category` is one of `"buffer"`,
        `"cryoprotectant"`, `"detergent"`, `"ion"`, `"precipitant"`,
        `"solvent"`, `"unknown"`, or `None`.
    """
    if comp_id is None:
        return False, None
    key = comp_id.strip(_ASCII_WS).translate(_ASCII_UPPER)
    category = _ARTIFACT_CATEGORIES.get(key)
    return (category is not None), category


def combine_row_licenses(left: str, right: str) -> str:
    """Conservatively combine two verified row licenses in a cross-source join.

    Args:
        left: License ID of the first source row.
        right: License ID of the second source row.

    Returns:
        The combined license ID, never weakening attribution or verification
        requirements.
    """
    if left == right:
        return left
    if left == "CC0-1.0" and right == "CC-BY-4.0":
        return "CC-BY-4.0"
    if right == "CC0-1.0" and left == "CC-BY-4.0":
        return "CC-BY-4.0"
    return UNVERIFIED


def _as_opt_float(value: object) -> float | None:
    if type(value) is bool or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_opt_int(value: object) -> int | None:
    if type(value) is bool or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _as_opt_str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _as_str_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v) for v in value if isinstance(v, str) and v]


def _as_int_list(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value if type(v) is int]


def _json_list(values: Sequence[object]) -> str:
    return json.dumps(list(values), separators=(",", ":"))


def _entry_polymer_summary(
    polymer_entities: Sequence[Mapping[str, object]] | None,
) -> dict[str, tuple[list[str], list[int]]]:
    uniprots: dict[str, set[str]] = {}
    taxa: dict[str, set[int]] = {}
    if polymer_entities is None:
        return {}
    for row in polymer_entities:
        pdb_id = str(row["pdb_id"])
        uniprots.setdefault(pdb_id, set()).update(
            _as_str_list(row.get("uniprot_accessions"))
        )
        taxa.setdefault(pdb_id, set()).update(_as_int_list(row.get("taxon_ids")))
    all_ids = set(uniprots) | set(taxa)
    return {
        pid: (sorted(uniprots.get(pid, set())), sorted(taxa.get(pid, set())))
        for pid in all_ids
    }


def _affinity_metrics(
    aff: Mapping[str, object] | None,
) -> tuple[
    str | None,
    float | None,
    str | None,
    str | None,
    float | None,
    float | None,
    str | None,
]:
    if aff is None:
        return None, None, None, None, None, None, None
    aff_type = _as_opt_str(aff.get("affinity_type"))
    raw_val = _as_opt_float(aff.get("value"))
    raw_unit = _as_opt_str(aff.get("unit"))
    symbol = _as_opt_str(aff.get("symbol"))
    prov_code = _as_opt_str(aff.get("provenance_code"))
    value_um: float | None = None
    p_aff: float | None = None
    if raw_val is not None and raw_unit is not None:
        _, factor = normalize_molar_unit(raw_unit)
        if factor is not None and raw_val > 0.0:
            value_um = round(raw_val * factor, 9)
            p_aff = compute_p_activity(value_um)
    return aff_type, raw_val, raw_unit, symbol, value_um, p_aff, prov_code


def _build_one_complex_row(  # noqa: PLR0913 - explicit joined inputs
    *,
    pdb_id: str,
    entry: Mapping[str, object],
    ligand: Mapping[str, object],
    instance: Mapping[str, object] | None,
    affinity: Mapping[str, object] | None,
    aff_index: int,
    poly_summary: tuple[list[str], list[int]],
) -> dict[str, object]:
    comp_id = str(ligand["comp_id"])
    entity_id = str(ligand["entity_id"])
    asym_id = None if instance is None else _as_opt_str(instance.get("asym_id"))
    id_part = asym_id if asym_id is not None else f"e{entity_id}"
    is_artifact, artifact_cat = classify_crystallization_artifact(comp_id)
    (
        aff_type,
        aff_val,
        aff_unit,
        aff_sym,
        aff_um,
        p_aff,
        aff_prov,
    ) = _affinity_metrics(affinity)
    uniprots, taxa = poly_summary
    return {
        "_id": f"derived.rcsb_complex:{pdb_id}:{id_part}:{comp_id}:{aff_index}",
        "_public_on": entry.get("_public_on"),
        "_public_precision": str(entry.get("_public_precision", "day")),
        "_license": str(ligand.get("_license", entry.get("_license", UNVERIFIED))),
        "_license_rule": ligand.get(
            "_license_rule", entry.get("_license_rule", ())
        ),
        "pdb_id": pdb_id,
        "provenance_source": str(
            entry.get("provenance_source", ligand.get("provenance_source", "PDB"))
        ),
        "experimental_methods_json": _json_list(
            _as_str_list(entry.get("experimental_methods"))
        ),
        "resolution_angstrom": _as_opt_float(entry.get("resolution_angstrom")),
        "r_free": _as_opt_float(entry.get("r_free")),
        "entity_id": entity_id,
        "comp_id": comp_id,
        "ligand_name": _as_opt_str(ligand.get("name")),
        "formula": _as_opt_str(ligand.get("formula")),
        "formula_weight": _as_opt_float(ligand.get("formula_weight")),
        "is_ligand_of_interest": ligand.get("is_ligand_of_interest")
        if type(ligand.get("is_ligand_of_interest")) is bool
        else None,
        "is_crystallization_artifact": is_artifact,
        "artifact_category": artifact_cat,
        "smiles": _as_opt_str(ligand.get("smiles")),
        "inchikey": _as_opt_str(ligand.get("inchikey")),
        "drugbank_id": _as_opt_str(ligand.get("drugbank_id")),
        "chembl_id": _as_opt_str(ligand.get("chembl_id")),
        "pubchem_cid": _as_opt_str(ligand.get("pubchem_cid")),
        "asym_id": asym_id,
        "auth_asym_id": (
            None if instance is None else _as_opt_str(instance.get("auth_asym_id"))
        ),
        "rscc": None if instance is None else _as_opt_float(instance.get("rscc")),
        "rsr": None if instance is None else _as_opt_float(instance.get("rsr")),
        "lldf": None if instance is None else _as_opt_float(instance.get("lldf")),
        "occupancy": (
            None if instance is None else _as_opt_float(instance.get("occupancy"))
        ),
        "average_b_factor": (
            None
            if instance is None
            else _as_opt_float(instance.get("average_b_factor"))
        ),
        "mogul_bonds_rmsz": (
            None
            if instance is None
            else _as_opt_float(instance.get("mogul_bonds_rmsz"))
        ),
        "mogul_angles_rmsz": (
            None
            if instance is None
            else _as_opt_float(instance.get("mogul_angles_rmsz"))
        ),
        "is_covalent": (
            bool(instance.get("is_covalent")) if instance is not None else None
        ),
        "affinity_type": aff_type,
        "affinity_value": aff_val,
        "affinity_unit": aff_unit,
        "affinity_symbol": aff_sym,
        "affinity_value_um": aff_um,
        "p_affinity": p_aff,
        "affinity_provenance": aff_prov,
        "uniprot_accessions_json": _json_list(uniprots),
        "taxon_ids_json": _json_list(taxa),
    }


def _index_complex_aux(
    nonpolymer_instances: Sequence[Mapping[str, object]] | None,
    binding_affinities: Sequence[Mapping[str, object]] | None,
) -> tuple[
    dict[tuple[str, str, str], list[Mapping[str, object]]],
    dict[tuple[str, str], list[Mapping[str, object]]],
]:
    inst_by_key: dict[tuple[str, str, str], list[Mapping[str, object]]] = {}
    if nonpolymer_instances is not None:
        for inst in nonpolymer_instances:
            key = (str(inst["pdb_id"]), str(inst["entity_id"]), str(inst["comp_id"]))
            inst_by_key.setdefault(key, []).append(inst)

    aff_by_key: dict[tuple[str, str], list[Mapping[str, object]]] = {}
    if binding_affinities is not None:
        for aff in binding_affinities:
            key = (str(aff["pdb_id"]), str(aff["comp_id"]))
            aff_by_key.setdefault(key, []).append(aff)
    return inst_by_key, aff_by_key


def build_complex_rows(
    *,
    entries: Sequence[Mapping[str, object]],
    ligands: Sequence[Mapping[str, object]],
    nonpolymer_instances: Sequence[Mapping[str, object]] | None = None,
    binding_affinities: Sequence[Mapping[str, object]] | None = None,
    polymer_entities: Sequence[Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Build deterministic `derived.rcsb_complexes` rows for SBDD analysis.

    Args:
        entries: Rows from `rcsb.entries`.
        ligands: Rows from `rcsb.ligands`.
        nonpolymer_instances: Optional rows from `rcsb.nonpolymer_instances`.
        binding_affinities: Optional rows from `rcsb.binding_affinities`.
        polymer_entities: Optional rows from `rcsb.polymer_entities`.

    Returns:
        Rows sorted deterministically by `_id`.
    """
    entries_by_id = {str(r["pdb_id"]): r for r in entries}
    poly_by_entry = _entry_polymer_summary(polymer_entities)
    inst_by_key, aff_by_key = _index_complex_aux(
        nonpolymer_instances, binding_affinities
    )

    rows: list[dict[str, object]] = []
    for lig in ligands:
        pdb_id = str(lig["pdb_id"])
        entry = entries_by_id.get(pdb_id)
        if entry is None:
            continue
        entity_id = str(lig["entity_id"])
        comp_id = str(lig["comp_id"])
        matched_insts = sorted(
            inst_by_key.get((pdb_id, entity_id, comp_id), []),
            key=lambda item: str(item.get("asym_id", "")),
        )
        instances: list[Mapping[str, object] | None] = (
            list(matched_insts) if matched_insts else [None]
        )
        matched_affs = aff_by_key.get((pdb_id, comp_id), [])
        affinities: list[Mapping[str, object] | None] = (
            list(matched_affs) if matched_affs else [None]
        )
        poly_summary = poly_by_entry.get(pdb_id, ([], []))
        for inst in instances:
            for aff_idx, aff in enumerate(affinities):
                rows.append(
                    _build_one_complex_row(
                        pdb_id=pdb_id,
                        entry=entry,
                        ligand=lig,
                        instance=inst,
                        affinity=aff,
                        aff_index=aff_idx,
                        poly_summary=poly_summary,
                    )
                )
    rows.sort(key=lambda r: str(r["_id"]))
    return rows


def _summarize_polymer_instances(
    instances: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    clashes = [
        v
        for r in instances
        if (v := _as_opt_float(r.get("clashscore"))) is not None
    ]
    ramas = [
        v
        for r in instances
        if (v := _as_opt_float(r.get("ramachandran_outliers_percent"))) is not None
    ]
    rotas = [
        v
        for r in instances
        if (v := _as_opt_float(r.get("rotamer_outliers_percent"))) is not None
    ]
    rsrzs = [
        v
        for r in instances
        if (v := _as_opt_float(r.get("rsrz_outliers_percent"))) is not None
    ]
    modeled = [
        v
        for r in instances
        if (v := _as_opt_int(r.get("modeled_residue_count"))) is not None
    ]
    unmodeled = [
        v
        for r in instances
        if (v := _as_opt_int(r.get("unmodeled_residue_count"))) is not None
    ]
    return {
        "chain_instance_count": len(instances),
        "mean_clashscore": (
            round(sum(clashes) / len(clashes), 6) if clashes else None
        ),
        "max_ramachandran_outliers_percent": max(ramas) if ramas else None,
        "max_rotamer_outliers_percent": max(rotas) if rotas else None,
        "max_rsrz_outliers_percent": max(rsrzs) if rsrzs else None,
        "total_modeled_residues": sum(modeled) if modeled else None,
        "total_unmodeled_residues": sum(unmodeled) if unmodeled else None,
    }


def _primary_assemblies(
    assemblies: Sequence[Mapping[str, object]] | None,
) -> dict[str, Mapping[str, object]]:
    by_entry: dict[str, Mapping[str, object]] = {}
    if assemblies is None:
        return by_entry
    for asm in sorted(
        assemblies, key=lambda r: (str(r["pdb_id"]), str(r.get("assembly_id", "")))
    ):
        pdb_id = str(asm["pdb_id"])
        if pdb_id not in by_entry or str(asm.get("assembly_id")) == "1":
            by_entry[pdb_id] = asm
    return by_entry


def build_protein_ml_rows(
    *,
    entries: Sequence[Mapping[str, object]],
    polymer_entities: Sequence[Mapping[str, object]],
    polymer_instances: Sequence[Mapping[str, object]] | None = None,
    assemblies: Sequence[Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Build deterministic `derived.rcsb_protein_ml` rows (one per entity).

    Args:
        entries: Rows from `rcsb.entries`.
        polymer_entities: Rows from `rcsb.polymer_entities`.
        polymer_instances: Optional rows from `rcsb.polymer_instances`.
        assemblies: Optional rows from `rcsb.assemblies`.

    Returns:
        Rows sorted deterministically by `_id`.
    """
    entries_by_id = {str(r["pdb_id"]): r for r in entries}
    asm_by_entry = _primary_assemblies(assemblies)

    inst_by_entity: dict[tuple[str, str], list[Mapping[str, object]]] = {}
    if polymer_instances is not None:
        for inst in polymer_instances:
            key = (str(inst["pdb_id"]), str(inst["entity_id"]))
            inst_by_entity.setdefault(key, []).append(inst)

    rows: list[dict[str, object]] = []
    for poly in polymer_entities:
        pdb_id = str(poly["pdb_id"])
        entry = entries_by_id.get(pdb_id)
        if entry is None:
            continue
        entity_id = str(poly["entity_id"])
        val_summary = _summarize_polymer_instances(
            inst_by_entity.get((pdb_id, entity_id), [])
        )
        asm = asm_by_entry.get(pdb_id)
        rows.append(
            {
                "_id": f"derived.rcsb_protein_ml:{pdb_id}:{entity_id}",
                "_public_on": entry.get("_public_on"),
                "_public_precision": str(entry.get("_public_precision", "day")),
                "_license": str(
                    poly.get("_license", entry.get("_license", UNVERIFIED))
                ),
                "_license_rule": poly.get(
                    "_license_rule", entry.get("_license_rule", ())
                ),
                "pdb_id": pdb_id,
                "entity_id": entity_id,
                "provenance_source": str(
                    entry.get(
                        "provenance_source", poly.get("provenance_source", "PDB")
                    )
                ),
                "experimental_methods_json": _json_list(
                    _as_str_list(entry.get("experimental_methods"))
                ),
                "resolution_angstrom": _as_opt_float(entry.get("resolution_angstrom")),
                "r_work": _as_opt_float(entry.get("r_work")),
                "r_free": _as_opt_float(entry.get("r_free")),
                "global_plddt": _as_opt_float(entry.get("global_plddt")),
                "sequence": str(poly["sequence"]),
                "sequence_raw": _as_opt_str(poly.get("sequence_raw")),
                "sequence_sha256": str(poly["sequence_sha256"]),
                "length": _as_opt_int(poly.get("length")) or 0,
                "molecule_type": str(poly["molecule_type"]),
                "taxon_ids": (
                    taxa if (taxa := _as_int_list(poly.get("taxon_ids"))) else None
                ),
                "organism_names_json": _json_list(
                    _as_str_list(poly.get("organism_names"))
                ),
                "uniprot_accessions_json": _json_list(
                    _as_str_list(poly.get("uniprot_accessions"))
                ),
                "ec_numbers_json": _json_list(_as_str_list(poly.get("ec_numbers"))),
                "asym_ids_json": _json_list(_as_str_list(poly.get("asym_ids"))),
                "mutation_count": _as_opt_int(poly.get("mutation_count")),
                "formula_weight_kda": _as_opt_float(poly.get("formula_weight_kda")),
                "cluster_id_30": _as_opt_int(poly.get("cluster_id_30")),
                "cluster_id_50": _as_opt_int(poly.get("cluster_id_50")),
                "cluster_id_70": _as_opt_int(poly.get("cluster_id_70")),
                "cluster_id_90": _as_opt_int(poly.get("cluster_id_90")),
                "cluster_id_95": _as_opt_int(poly.get("cluster_id_95")),
                "cluster_id_100": _as_opt_int(poly.get("cluster_id_100")),
                **val_summary,
                "primary_oligomeric_count": (
                    None
                    if asm is None
                    else _as_opt_int(asm.get("oligomeric_count"))
                ),
                "primary_oligomeric_details": (
                    None
                    if asm is None
                    else _as_opt_str(asm.get("oligomeric_details"))
                ),
                "primary_symmetry_symbol": (
                    None
                    if asm is None
                    else _as_opt_str(asm.get("symmetry_symbol"))
                ),
                "primary_stoichiometry_json": _json_list(
                    [] if asm is None else _as_str_list(asm.get("stoichiometry"))
                ),
            }
        )
    rows.sort(key=lambda r: str(r["_id"]))
    return rows


def build_rcsb_pubchem_join_rows(
    *,
    ligands: Sequence[Mapping[str, object]],
    compounds: Sequence[Mapping[str, object]],
    entries: Sequence[Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Join `rcsb.ligands` with `pubchem.compounds` by `inchikey` or `pubchem_cid`.

    Args:
        ligands: Rows from `rcsb.ligands`.
        compounds: Rows from `pubchem.compounds`.
        entries: Optional rows from `rcsb.entries` for resolution and methods.

    Returns:
        Joined rows sorted deterministically by `_id`.
    """
    entries_by_id = (
        {} if entries is None else {str(r["pdb_id"]): r for r in entries}
    )
    by_inchikey: dict[str, list[Mapping[str, object]]] = {}
    by_cid: dict[str, Mapping[str, object]] = {}
    for comp in compounds:
        cid = str(comp["cid"])
        by_cid[cid] = comp
        ik = _as_opt_str(comp.get("inchikey"))
        if ik is not None:
            by_inchikey.setdefault(ik, []).append(comp)
    for bucket in by_inchikey.values():
        bucket.sort(key=lambda c: str(c["cid"]))

    rows: list[dict[str, object]] = []
    for lig in ligands:
        ik = _as_opt_str(lig.get("inchikey"))
        lig_cid = _as_opt_str(lig.get("pubchem_cid"))
        matches: list[tuple[str, Mapping[str, object]]] = []
        if ik is not None and ik in by_inchikey:
            matches = [("inchikey", c) for c in by_inchikey[ik]]
        elif lig_cid is not None and lig_cid in by_cid:
            matches = [("pubchem_cid", by_cid[lig_cid])]
        if not matches:
            continue

        pdb_id = str(lig["pdb_id"])
        entity_id = str(lig["entity_id"])
        comp_id = str(lig["comp_id"])
        entry = entries_by_id.get(pdb_id)
        lig_lic = str(lig.get("_license", UNVERIFIED))
        for join_key, comp in matches:
            cid = str(comp["cid"])
            comp_lic = str(comp.get("_license", UNVERIFIED))
            combined_lic = combine_row_licenses(lig_lic, comp_lic)
            row_id = f"derived.rcsb_pubchem_join:{pdb_id}:{entity_id}:{comp_id}:{cid}"
            rows.append(
                {
                    "_id": row_id,
                    "_public_on": lig.get("_public_on"),
                    "_public_precision": str(lig.get("_public_precision", "day")),
                    "_license": combined_lic,
                    "_license_rule": lig.get("_license_rule", ()),
                    "pdb_id": pdb_id,
                    "provenance_source": str(lig.get("provenance_source", "PDB")),
                    "resolution_angstrom": (
                        None
                        if entry is None
                        else _as_opt_float(entry.get("resolution_angstrom"))
                    ),
                    "entity_id": entity_id,
                    "comp_id": comp_id,
                    "join_key": join_key,
                    "cid": cid,
                    "inchikey": ik or _as_opt_str(comp.get("inchikey")),
                    "rcsb_smiles": _as_opt_str(lig.get("smiles")),
                    "pubchem_smiles": _as_opt_str(comp.get("smiles")),
                    "molecular_formula": _as_opt_str(comp.get("molecular_formula")),
                    "molecular_weight": _as_opt_str(comp.get("molecular_weight")),
                    "xlogp": _as_opt_float(comp.get("xlogp")),
                    "tpsa": _as_opt_float(comp.get("tpsa")),
                    "h_bond_donor_count": _as_opt_int(comp.get("h_bond_donor_count")),
                    "h_bond_acceptor_count": _as_opt_int(
                        comp.get("h_bond_acceptor_count")
                    ),
                    "rotatable_bond_count": _as_opt_int(
                        comp.get("rotatable_bond_count")
                    ),
                }
            )
    rows.sort(key=lambda r: str(r["_id"]))
    return rows

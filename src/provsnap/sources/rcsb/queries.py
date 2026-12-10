# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Deterministic RCSB Search API v2 and GraphQL query builders (ADR 0107)."""

import json
from collections.abc import Collection, Mapping
from typing import Final

SEARCH_PAGE_SIZE: Final = 1000
"""Maximum identifiers requested per Search API v2 page."""

_PLAN_QUERY: Final = (
    "query($ids: [String!]!) {"
    " entries(entry_ids: $ids) {"
    " rcsb_id"
    " rcsb_accession_info { initial_release_date major_revision minor_revision }"
    " exptl { method }"
    " rcsb_comp_model_provenance { source_db }"
    " assemblies { rcsb_assembly_container_identifiers { assembly_id } }"
    " nonpolymer_entities {"
    " rcsb_nonpolymer_entity_container_identifiers { nonpolymer_comp_id }"
    " }"
    " }"
    " }"
)

_ENTRY_FIELDS: Final = (
    " rcsb_id"
    " struct { title }"
    " struct_keywords { pdbx_keywords text }"
    " exptl { method }"
    " refine { ls_R_factor_R_work ls_R_factor_R_free }"
    " symmetry { space_group_name_H_M }"
    " software { name classification }"
    " rcsb_entry_info {"
    " resolution_combined"
    " polymer_entity_count"
    " nonpolymer_entity_count"
    " solvent_entity_count"
    " assembly_count"
    " molecular_weight"
    " }"
    " rcsb_comp_model_provenance { source_db }"
    " rcsb_ma_qa_metric_global { ma_qa_metric_global { type value } }"
    " rcsb_accession_info {"
    " initial_release_date deposit_date revision_date"
    " major_revision minor_revision status_code"
    " }"
)

_POLYMER_ENTITY_BLOCK: Final = (
    " polymer_entities {"
    " rcsb_polymer_entity_container_identifiers {"
    " entity_id asym_ids auth_asym_ids uniprot_ids"
    " }"
    " rcsb_polymer_entity {"
    " pdbx_description pdbx_mutation formula_weight"
    " rcsb_ec_lineage { id }"
    " }"
    " entity_poly {"
    " pdbx_seq_one_letter_code_can"
    " pdbx_seq_one_letter_code"
    " rcsb_entity_polymer_type"
    " }"
    " rcsb_entity_source_organism {"
    " ncbi_taxonomy_id ncbi_scientific_name"
    " rcsb_gene_name { value }"
    " }"
    " rcsb_entity_host_organism { ncbi_scientific_name }"
    " rcsb_cluster_membership { cluster_id identity }"
    " }"
)

_LIGAND_BLOCK: Final = (
    " nonpolymer_entities {"
    " rcsb_nonpolymer_entity_container_identifiers {"
    " entity_id nonpolymer_comp_id"
    " }"
    " rcsb_nonpolymer_entity { pdbx_description }"
    " nonpolymer_comp {"
    " chem_comp { id name formula formula_weight type }"
    " rcsb_chem_comp_descriptor { SMILES SMILES_stereo InChI InChIKey }"
    " rcsb_chem_comp_container_identifiers {"
    " drugbank_id chembl_id pubchem_cid"
    " }"
    " }"
    " }"
)

_ASSEMBLY_BLOCK: Final = (
    " assemblies {"
    " rcsb_assembly_container_identifiers { assembly_id }"
    " rcsb_assembly_info {"
    " polymer_entity_instance_count"
    " nonpolymer_entity_instance_count"
    " polymer_composition"
    " }"
    " pdbx_struct_assembly { oligomeric_count oligomeric_details }"
    " rcsb_struct_symmetry { symbol type oligomeric_state stoichiometry }"
    " }"
)

_BINDING_AFFINITY_BLOCK: Final = (
    " rcsb_binding_affinity {"
    " comp_id type value unit symbol provenance_code link"
    " reference_sequence_identity"
    " }"
)

_NONPOLYMER_INSTANCE_BLOCK: Final = (
    " nonpolymer_entities {"
    " rcsb_nonpolymer_entity_container_identifiers {"
    " entity_id nonpolymer_comp_id"
    " }"
    " nonpolymer_entity_instances {"
    " rcsb_nonpolymer_entity_instance_container_identifiers {"
    " asym_id auth_asym_id auth_seq_id comp_id"
    " }"
    " rcsb_nonpolymer_instance_validation_score {"
    " RSCC RSR LLDF average_occupancy average_b_factor"
    " mogul_bonds_RMSZ mogul_angles_RMSZ"
    " }"
    " rcsb_nonpolymer_instance_feature_summary { type count }"
    " }"
    " }"
)

_POLYMER_INSTANCE_BLOCK: Final = (
    " polymer_entities {"
    " rcsb_polymer_entity_container_identifiers { entity_id }"
    " polymer_entity_instances {"
    " rcsb_polymer_entity_instance_container_identifiers {"
    " asym_id auth_asym_id"
    " }"
    " rcsb_polymer_instance_validation_score {"
    " clashscore rama_outliers_percent rota_outliers_percent"
    " rsrz_outliers_percent"
    " }"
    " rcsb_polymer_instance_feature_summary { type count }"
    " }"
    " }"
)

_CITATION_BLOCK: Final = (
    " rcsb_primary_citation {"
    " id title rcsb_journal_abbrev year pdbx_database_id_PubMed"
    " pdbx_database_id_DOI"
    " }"
    " citation {"
    " id title rcsb_journal_abbrev year pdbx_database_id_PubMed"
    " pdbx_database_id_DOI"
    " }"
)

_RETURN_SORT_BY: Final[Mapping[str, str]] = {
    "entry": "rcsb_entry_container_identifiers.entry_id",
    "polymer_entity": "rcsb_polymer_entity_container_identifiers.rcsb_id",
    "assembly": "rcsb_assembly_container_identifiers.rcsb_id",
    "non_polymer_entity": "rcsb_nonpolymer_entity_container_identifiers.rcsb_id",
}

__all__ = [
    "SEARCH_PAGE_SIZE",
    "graphql_body",
    "plan_graphql_body",
    "search_query_body",
]


def _graphql_entry_id(pdb_id: str) -> str:
    """Format canonical ID for RCSB Data GraphQL `entries(entry_ids: ...)`."""
    if pdb_id.startswith("pdb_0000"):
        return pdb_id[8:].upper()
    return pdb_id


def plan_graphql_body(pdb_ids: tuple[str, ...]) -> bytes:
    """Serialize one deterministic planning GraphQL request body.

    Args:
        pdb_ids: Canonical RCSB IDs in byte order.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    api_ids = [_graphql_entry_id(pid) for pid in pdb_ids]
    payload = {"query": _PLAN_QUERY, "variables": {"ids": api_ids}}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def graphql_body(
    pdb_ids: tuple[str, ...],
    *,
    record_sets: Collection[str] | None = None,
) -> bytes:
    """Serialize one deterministic metadata GraphQL request body.

    Requests only the GraphQL subtrees required for `record_sets` (or the
    default `entries`, `polymer_entities`, and `ligands` subtrees when
    `record_sets` is `None`).

    Args:
        pdb_ids: Canonical RCSB IDs in byte order.
        record_sets: Requested short record-set names, or `None`.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    wanted = (
        {"entries", "polymer_entities", "ligands"}
        if record_sets is None
        else set(record_sets)
    )
    parts = [_ENTRY_FIELDS]
    if "polymer_entities" in wanted and "polymer_instances" in wanted:
        # Merge polymer_entities and polymer_entity_instances into one block
        parts.append(
            _POLYMER_ENTITY_BLOCK[:-2]
            + _POLYMER_INSTANCE_BLOCK.removeprefix(
                " polymer_entities {"
                " rcsb_polymer_entity_container_identifiers { entity_id }"
            )
        )
    elif "polymer_entities" in wanted:
        parts.append(_POLYMER_ENTITY_BLOCK)
    elif "polymer_instances" in wanted:
        parts.append(_POLYMER_INSTANCE_BLOCK)

    if "ligands" in wanted and "nonpolymer_instances" in wanted:
        parts.append(
            _LIGAND_BLOCK[:-2]
            + _NONPOLYMER_INSTANCE_BLOCK.removeprefix(
                " nonpolymer_entities {"
                " rcsb_nonpolymer_entity_container_identifiers {"
                " entity_id nonpolymer_comp_id"
                " }"
            )
        )
    elif "ligands" in wanted:
        parts.append(_LIGAND_BLOCK)
    elif "nonpolymer_instances" in wanted:
        parts.append(_NONPOLYMER_INSTANCE_BLOCK)

    if "assemblies" in wanted:
        parts.append(_ASSEMBLY_BLOCK)
    if "binding_affinities" in wanted:
        parts.append(_BINDING_AFFINITY_BLOCK)
    if "citations" in wanted:
        parts.append(_CITATION_BLOCK)

    query = (
        "query($ids: [String!]!) { entries(entry_ids: $ids) {"
        + "".join(parts)
        + " } }"
    )
    api_ids = [_graphql_entry_id(pid) for pid in pdb_ids]
    payload = {"query": query, "variables": {"ids": api_ids}}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _text_node(
    attribute: str, operator: str, value: object = None
) -> dict[str, object]:
    params: dict[str, object] = {"attribute": attribute, "operator": operator}
    if value is not None:
        params["value"] = value
    return {"type": "terminal", "service": "text", "parameters": params}


def _filter_nodes(filters: Mapping[str, object]) -> list[dict[str, object]]:
    nodes: list[dict[str, object]] = []
    in_map = (
        ("experimental_methods", "exptl.method"),
        ("polymer_types", "entity_poly.rcsb_entity_polymer_type"),
        ("taxon_ids", "rcsb_entity_source_organism.ncbi_taxonomy_id"),
        ("uniprot_ids", "rcsb_polymer_entity_container_identifiers.uniprot_ids"),
        (
            "comp_ids",
            "rcsb_nonpolymer_entity_container_identifiers.nonpolymer_comp_id",
        ),
        ("oligomeric_state", "rcsb_struct_symmetry.oligomeric_state"),
    )
    for key, attr in in_map:
        raw_val = filters.get(key)
        if isinstance(raw_val, (list, tuple)):
            nodes.append(_text_node(attr, "in", list(raw_val)))

    num_map = (
        ("resolution_max", "rcsb_entry_info.resolution_combined", "less_or_equal"),
        ("resolution_min", "rcsb_entry_info.resolution_combined", "greater_or_equal"),
        ("r_free_max", "refine.ls_R_factor_R_free", "less_or_equal"),
        (
            "plddt_min",
            "rcsb_ma_qa_metric_global.ma_qa_metric_global.value",
            "greater_or_equal",
        ),
    )
    for key, attr, op in num_map:
        if key in filters:
            nodes.append(_text_node(attr, op, float(str(filters[key]))))

    int_map = (
        (
            "sequence_length_min",
            "entity_poly.rcsb_sample_sequence_length",
            "greater_or_equal",
        ),
        (
            "sequence_length_max",
            "entity_poly.rcsb_sample_sequence_length",
            "less_or_equal",
        ),
    )
    for key, attr, op in int_map:
        if key in filters:
            nodes.append(_text_node(attr, op, filters[key]))

    if filters.get("has_binding_affinity") is True:
        nodes.append(_text_node("rcsb_binding_affinity.value", "exists"))
    if filters.get("has_ligand") is True:
        nodes.append(
            _text_node("rcsb_entry_info.nonpolymer_entity_count", "greater", 0)
        )
    return nodes


def _similarity_node(clause: Mapping[str, object]) -> dict[str, object]:
    kind = str(clause["kind"])
    value = str(clause["value"])
    if kind == "sequence":
        params: dict[str, object] = {
            "value": value,
            "sequence_type": str(clause.get("sequence_type", "protein")),
        }
        if "evalue_cutoff" in clause:
            params["evalue_cutoff"] = float(str(clause["evalue_cutoff"]))
        if "identity_cutoff" in clause:
            params["identity_cutoff"] = float(str(clause["identity_cutoff"]))
        return {"type": "terminal", "service": "sequence", "parameters": params}
    if kind == "structure":
        entry_val: dict[str, object] = {"entry_id": _graphql_entry_id(value)}
        if "assembly_id" in clause:
            entry_val["assembly_id"] = str(clause["assembly_id"])
        if "chain_id" in clause:
            entry_val["asym_id"] = str(clause["chain_id"])
        params = {
            "value": entry_val,
            "operator": str(clause.get("operator", "strict_shape_match")),
        }
        return {"type": "terminal", "service": "structure", "parameters": params}
    # chemical
    params = {
        "type": "descriptor",
        "descriptor_type": str(clause.get("descriptor_type", "SMILES")),
        "value": value,
        "match_type": str(clause.get("match_type", "graph-relaxed")),
    }
    return {"type": "terminal", "service": "chemical", "parameters": params}


def search_query_body(  # noqa: PLR0913 - explicit Search API v2 parameters
    *,
    since: str | None,
    before: str | None,
    cutoff: str,
    start: int,
    rows: int = SEARCH_PAGE_SIZE,
    return_type: str = "entry",
    results_content_type: tuple[str, ...] = ("experimental",),
    filters: Mapping[str, object] | None = None,
    similarity: tuple[Mapping[str, object], ...] | None = None,
    raw_query: str | None = None,
) -> bytes:
    """Serialize one deterministic Search API v2 query page.

    Auto-wraps any user query (`filters`, `similarity`, or `raw_query`) in an
    outer `AND` group enforcing `initial_release_date <= cutoff` and optional
    half-open `public` date window bounds (ADR 0106).

    Args:
        since: Optional inclusive `YYYY-MM-DD` start date.
        before: Optional exclusive `YYYY-MM-DD` end date.
        cutoff: Inclusive `YYYY-MM-DD` pin cutoff date.
        start: Zero-based pagination offset.
        rows: Page size.
        return_type: Search API v2 return granularity.
        results_content_type: Content types (`experimental`, `computational`).
        filters: Optional normalized structured filters.
        similarity: Optional normalized similarity clauses.
        raw_query: Optional canonical JSON text of a raw Search API v2 query.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    nodes: list[dict[str, object]] = [
        _text_node(
            "rcsb_accession_info.initial_release_date",
            "less_or_equal",
            f"{cutoff}T23:59:59Z",
        )
    ]
    if since is not None:
        nodes.append(
            _text_node(
                "rcsb_accession_info.initial_release_date",
                "greater_or_equal",
                f"{since}T00:00:00Z",
            )
        )
    if before is not None:
        nodes.append(
            _text_node(
                "rcsb_accession_info.initial_release_date",
                "less",
                f"{before}T00:00:00Z",
            )
        )
    if filters is not None and filters:
        nodes.extend(_filter_nodes(filters))
    if similarity is not None and similarity:
        nodes.extend(_similarity_node(clause) for clause in similarity)
    if raw_query is not None:
        parsed = json.loads(raw_query)
        user_node = (
            parsed["query"]
            if isinstance(parsed, dict) and "query" in parsed
            else parsed
        )
        nodes.append(user_node)

    sort_by = _RETURN_SORT_BY.get(return_type, _RETURN_SORT_BY["entry"])
    request_options: dict[str, object] = {
        "paginate": {"start": start, "rows": rows},
        "results_verbosity": "compact",
        "sort": [{"sort_by": sort_by, "direction": "asc"}],
    }
    if list(results_content_type) != ["experimental"]:
        request_options["results_content_type"] = list(results_content_type)

    payload: dict[str, object] = {
        "query": {
            "type": "group",
            "logical_operator": "and",
            "nodes": nodes,
        },
        "return_type": return_type,
        "request_options": request_options,
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")

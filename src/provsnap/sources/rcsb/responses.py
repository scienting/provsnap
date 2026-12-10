# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Strict response readers for the RCSB PDB APIs (ADR 0068, ADR 0093, ADR 0107).

Each reader decodes UTF-8 without a byte-order mark, checks JSON nesting depth,
rejects duplicate object keys and non-JSON numbers (`NaN`, `Infinity`), and
enforces exact allowed object key sets so upstream schema drift raises
`ColumnMismatchError` (`record.column_mismatch`, exit 6) with `Origin.UPSTREAM`.
"""

import datetime as dt
import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast

from provsnap._core.canonical import MAX_INTEGER, check_string, decode_utf8
from provsnap._core.dates import utc_day
from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    DuplicateKeyError,
    InvalidRecordValueError,
    Origin,
    TypeMismatchError,
)
from provsnap._core.ids import canonical_pdb_id, is_csm_id
from provsnap._core.json_text import check_text_depth
from provsnap._core.sequences import canonical_sequence
from provsnap._core.values import (
    date_of,
    float64_from_decimal_text,
    int_from_integer_text,
)

__all__ = [
    "HoldingsStatus",
    "PlannedEntry",
    "RcsbAssembly",
    "RcsbBindingAffinity",
    "RcsbCitation",
    "RcsbEntry",
    "RcsbLigand",
    "RcsbNonpolymerInstance",
    "RcsbPolymerEntity",
    "RcsbPolymerInstance",
    "SearchPage",
    "read_graphql_entries",
    "read_holdings_status",
    "read_planned_entries",
    "read_search_page",
]

_UPDATE_ID = re.compile(r"([0-9]{4})_([0-9]{2})", re.ASCII)
_ENTITY_ID = re.compile(r"[0-9A-Za-z._-]{1,64}", re.ASCII)
_COMP_ID = re.compile(r"[0-9A-Za-z._-]{1,64}", re.ASCII)
_ASYM_ID = re.compile(r"[0-9A-Za-z._-]{1,64}", re.ASCII)
_SEARCH_RESULT_TYPES = frozenset(
    {"entry", "polymer_entity", "assembly", "non_polymer_entity"}
)

_HOLDINGS_KEYS = frozenset(
    {
        "rcsb_id",
        "rcsb_repository_holdings_combined",
        "rcsb_repository_holdings_combined_entry_container_identifiers",
    }
)
_HOLDINGS_COMBINED_REQUIRED = frozenset({"status"})
_HOLDINGS_COMBINED_ALLOWED = frozenset(
    {"id_code_replaced_by_latest", "status", "status_code"}
)
_HOLDINGS_IDENTIFIERS_KEYS = frozenset({"entry_id", "rcsb_id", "update_id"})

_SEARCH_REQUIRED = frozenset({"query_id", "result_type", "total_count"})
_SEARCH_ALLOWED = _SEARCH_REQUIRED | {"result_set", "return_explain_metadata"}

_GQL_TOP_KEYS = frozenset({"data"})
_GQL_DATA_KEYS = frozenset({"entries"})

_PLAN_ENTRY_REQUIRED = frozenset({"rcsb_id", "rcsb_accession_info"})
_PLAN_ENTRY_ALLOWED = _PLAN_ENTRY_REQUIRED | {
    "exptl",
    "rcsb_comp_model_provenance",
    "assemblies",
    "nonpolymer_entities",
}
_PLAN_ACCESSION_KEYS = frozenset(
    {"initial_release_date", "major_revision", "minor_revision"}
)

_FULL_ENTRY_REQUIRED = frozenset({"rcsb_id", "rcsb_accession_info"})
_FULL_ENTRY_ALLOWED = _FULL_ENTRY_REQUIRED | {
    "struct",
    "struct_keywords",
    "exptl",
    "refine",
    "symmetry",
    "software",
    "rcsb_entry_info",
    "rcsb_comp_model_provenance",
    "rcsb_ma_qa_metric_global",
    "polymer_entities",
    "nonpolymer_entities",
    "assemblies",
    "rcsb_binding_affinity",
    "rcsb_primary_citation",
    "citation",
}

_STRUCT_KEYS = frozenset({"title"})
_KEYWORDS_ALLOWED = frozenset({"pdbx_keywords", "text"})
_EXPTL_KEYS = frozenset({"method"})
_REFINE_ALLOWED = frozenset({"ls_R_factor_R_work", "ls_R_factor_R_free"})
_SYMMETRY_ALLOWED = frozenset({"space_group_name_H_M"})
_SOFTWARE_ALLOWED = frozenset({"name", "classification"})
_ENTRY_INFO_ALLOWED = frozenset(
    {
        "resolution_combined",
        "polymer_entity_count",
        "nonpolymer_entity_count",
        "solvent_entity_count",
        "assembly_count",
        "molecular_weight",
    }
)
_PROVENANCE_ALLOWED = frozenset({"source_db"})
_MA_QA_GLOBAL_OUTER = frozenset({"ma_qa_metric_global"})
_MA_QA_GLOBAL_ITEM = frozenset({"type", "value"})
_FULL_ACCESSION_KEYS = frozenset(
    {
        "initial_release_date",
        "deposit_date",
        "revision_date",
        "major_revision",
        "minor_revision",
        "status_code",
    }
)

_POLYMER_REQUIRED = frozenset({"rcsb_polymer_entity_container_identifiers"})
_POLYMER_ALLOWED = _POLYMER_REQUIRED | {
    "rcsb_polymer_entity",
    "entity_poly",
    "rcsb_entity_source_organism",
    "rcsb_entity_host_organism",
    "rcsb_cluster_membership",
    "polymer_entity_instances",
}
_POLYMER_ID_REQUIRED = frozenset({"entity_id"})
_POLYMER_ID_ALLOWED = _POLYMER_ID_REQUIRED | {
    "asym_ids",
    "auth_asym_ids",
    "uniprot_ids",
}
_POLYMER_DESC_ALLOWED = frozenset(
    {"pdbx_description", "pdbx_mutation", "formula_weight", "rcsb_ec_lineage"}
)
_ENTITY_POLY_ALLOWED = frozenset(
    {
        "pdbx_seq_one_letter_code_can",
        "pdbx_seq_one_letter_code",
        "rcsb_entity_polymer_type",
    }
)
_ORGANISM_ALLOWED = frozenset(
    {"ncbi_taxonomy_id", "ncbi_scientific_name", "rcsb_gene_name"}
)
_HOST_ORGANISM_ALLOWED = frozenset({"ncbi_scientific_name"})
_CLUSTER_ALLOWED = frozenset({"cluster_id", "identity"})

_NONPOLYMER_REQUIRED = frozenset({"rcsb_nonpolymer_entity_container_identifiers"})
_NONPOLYMER_ALLOWED = _NONPOLYMER_REQUIRED | {
    "rcsb_nonpolymer_entity",
    "nonpolymer_comp",
    "nonpolymer_entity_instances",
}
_NONPOLYMER_ID_ALLOWED = frozenset({"entity_id", "nonpolymer_comp_id"})
_NONPOLYMER_DESC_ALLOWED = frozenset({"pdbx_description"})
_NONPOLYMER_COMP_ALLOWED = frozenset(
    {
        "chem_comp",
        "rcsb_chem_comp_descriptor",
        "rcsb_chem_comp_container_identifiers",
    }
)
_CHEM_COMP_REQUIRED = frozenset({"id"})
_CHEM_COMP_ALLOWED = _CHEM_COMP_REQUIRED | {
    "name",
    "formula",
    "formula_weight",
    "type",
}
_DESCRIPTOR_KEYS = frozenset({"SMILES", "SMILES_stereo", "InChI", "InChIKey"})
_COMP_IDENTIFIERS_ALLOWED = frozenset({"drugbank_id", "chembl_id", "pubchem_cid"})

_ASSEMBLY_REQUIRED = frozenset({"rcsb_assembly_container_identifiers"})
_ASSEMBLY_ALLOWED = _ASSEMBLY_REQUIRED | {
    "rcsb_assembly_info",
    "pdbx_struct_assembly",
    "rcsb_struct_symmetry",
}
_ASSEMBLY_ID_KEYS = frozenset({"assembly_id"})
_ASSEMBLY_INFO_ALLOWED = frozenset(
    {
        "polymer_entity_instance_count",
        "nonpolymer_entity_instance_count",
        "polymer_composition",
    }
)
_STRUCT_ASSEMBLY_ALLOWED = frozenset({"oligomeric_count", "oligomeric_details"})
_STRUCT_SYMMETRY_ALLOWED = frozenset(
    {"symbol", "type", "oligomeric_state", "stoichiometry"}
)

_AFFINITY_ALLOWED = frozenset(
    {
        "comp_id",
        "type",
        "value",
        "unit",
        "symbol",
        "provenance_code",
        "link",
        "reference_sequence_identity",
    }
)

_NONPOLY_INST_REQUIRED = frozenset(
    {"rcsb_nonpolymer_entity_instance_container_identifiers"}
)
_NONPOLY_INST_ALLOWED = _NONPOLY_INST_REQUIRED | {
    "rcsb_nonpolymer_instance_validation_score",
    "rcsb_nonpolymer_instance_feature_summary",
}
_NONPOLY_INST_ID_REQUIRED = frozenset({"asym_id"})
_NONPOLY_INST_ID_ALLOWED = _NONPOLY_INST_ID_REQUIRED | {
    "auth_asym_id",
    "auth_seq_id",
    "comp_id",
}
_NONPOLY_VAL_ALLOWED = frozenset(
    {
        "RSCC",
        "RSR",
        "LLDF",
        "average_occupancy",
        "average_b_factor",
        "mogul_bonds_RMSZ",
        "mogul_angles_RMSZ",
    }
)
_FEATURE_SUMMARY_ALLOWED = frozenset({"type", "count"})

_POLY_INST_REQUIRED = frozenset({"rcsb_polymer_entity_instance_container_identifiers"})
_POLY_INST_ALLOWED = _POLY_INST_REQUIRED | {
    "rcsb_polymer_instance_validation_score",
    "rcsb_polymer_instance_feature_summary",
}
_POLY_INST_ID_REQUIRED = frozenset({"asym_id"})
_POLY_INST_ID_ALLOWED = _POLY_INST_ID_REQUIRED | {"auth_asym_id"}
_POLY_VAL_ALLOWED = frozenset(
    {
        "clashscore",
        "rama_outliers_percent",
        "rota_outliers_percent",
        "rsrz_outliers_percent",
    }
)

_CITATION_ALLOWED = frozenset(
    {
        "id",
        "title",
        "rcsb_journal_abbrev",
        "year",
        "pdbx_database_id_PubMed",
        "pdbx_database_id_DOI",
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class HoldingsStatus:
    """One response from `/rest/v1/holdings/status/<id>`."""

    pdb_id: str
    status: str
    update_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchPage:
    """One page from `https://search.rcsb.org/rcsbsearch/v2/query`."""

    total_count: int
    result_type: str
    pdb_ids: tuple[str, ...]
    matched_sub_ids: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class PlannedEntry:
    """Minimal entry metadata fetched during `plan`."""

    pdb_id: str
    provenance_source: str = "PDB"
    public_day: int
    major_revision: int
    minor_revision: int
    experimental_methods: tuple[str, ...] = ()
    assembly_ids: tuple[str, ...] = ()
    comp_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbPolymerEntity:
    """One polymer entity of an RCSB PDB or CSM entry."""

    entity_id: str
    sequence: str
    sequence_raw: str | None = None
    polymer_type: str | None
    taxon_ids: tuple[int, ...] | None
    organism_names: tuple[str, ...] = ()
    expression_hosts: tuple[str, ...] = ()
    uniprot_accessions: tuple[str, ...]
    gene_names: tuple[str, ...] = ()
    ec_numbers: tuple[str, ...] = ()
    asym_ids: tuple[str, ...] = ()
    auth_asym_ids: tuple[str, ...] = ()
    mutation_count: int | None = None
    formula_weight_kda: float | None = None
    description: str | None = None
    cluster_id_30: int | None = None
    cluster_id_50: int | None = None
    cluster_id_70: int | None = None
    cluster_id_90: int | None = None
    cluster_id_95: int | None = None
    cluster_id_100: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbLigand:
    """One non-polymer ligand entity of an RCSB PDB entry."""

    entity_id: str
    comp_id: str
    name: str | None = None
    formula: str | None = None
    formula_weight: float | None = None
    comp_type: str | None = None
    is_ligand_of_interest: bool | None = None
    smiles: str | None = None
    inchi: str | None = None
    inchikey: str | None = None
    drugbank_id: str | None = None
    chembl_id: str | None = None
    pubchem_cid: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbAssembly:
    """One biological assembly of an RCSB PDB entry."""

    assembly_id: str
    oligomeric_count: int | None = None
    oligomeric_details: str | None = None
    polymer_entity_instance_count: int | None = None
    nonpolymer_entity_instance_count: int | None = None
    symmetry_symbol: str | None = None
    symmetry_type: str | None = None
    stoichiometry: tuple[str, ...] = ()
    polymer_composition: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbBindingAffinity:
    """One curated binding affinity annotation on an RCSB PDB entry."""

    comp_id: str
    affinity_type: str
    value: float | None = None
    unit: str | None = None
    symbol: str | None = None
    provenance_code: str | None = None
    link: str | None = None
    reference_sequence_identity: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbNonpolymerInstance:
    """One non-polymer ligand instance with per-instance validation metrics."""

    entity_id: str
    comp_id: str
    asym_id: str
    auth_asym_id: str | None = None
    auth_seq_id: str | None = None
    rscc: float | None = None
    rsr: float | None = None
    lldf: float | None = None
    occupancy: float | None = None
    average_b_factor: float | None = None
    mogul_bonds_rmsz: float | None = None
    mogul_angles_rmsz: float | None = None
    is_covalent: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbPolymerInstance:
    """One polymer chain instance with per-chain validation metrics."""

    entity_id: str
    asym_id: str
    auth_asym_id: str | None = None
    clashscore: float | None = None
    ramachandran_outliers_percent: float | None = None
    rotamer_outliers_percent: float | None = None
    rsrz_outliers_percent: float | None = None
    unmodeled_residue_count: int | None = None
    modeled_residue_count: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbCitation:
    """One primary or secondary citation of an RCSB PDB entry."""

    citation_id: str
    is_primary: bool
    title: str | None = None
    journal: str | None = None
    year: int | None = None
    pmid: int | None = None
    doi: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbEntry:
    """One complete RCSB PDB or CSM entry from GraphQL."""

    pdb_id: str
    provenance_source: str = "PDB"
    public_day: int
    deposit_date: dt.date | None = None
    revision_date: dt.date | None = None
    major_revision: int
    minor_revision: int
    title: str | None = None
    experimental_methods: tuple[str, ...] = ()
    resolution_angstrom: float | None = None
    r_work: float | None = None
    r_free: float | None = None
    space_group: str | None = None
    refinement_software: tuple[str, ...] = ()
    polymer_entity_count: int | None = None
    nonpolymer_entity_count: int | None = None
    water_count: int | None = None
    assembly_count: int | None = None
    molecular_weight_kda: float | None = None
    keywords: tuple[str, ...] = ()
    global_plddt: float | None = None
    polymer_entities: tuple[RcsbPolymerEntity, ...] = ()
    ligands: tuple[RcsbLigand, ...] = ()
    assemblies: tuple[RcsbAssembly, ...] = ()
    binding_affinities: tuple[RcsbBindingAffinity, ...] = ()
    nonpolymer_instances: tuple[RcsbNonpolymerInstance, ...] = ()
    polymer_instances: tuple[RcsbPolymerInstance, ...] = ()
    citations: tuple[RcsbCitation, ...] = ()


@contextmanager
def _upstream() -> Generator[None]:
    try:
        yield
    except DataError as error:
        error.attach_origin(Origin.UPSTREAM)
        raise


def _parse_json(data: bytes, where: str) -> object:
    text = decode_utf8(data)
    check_text_depth(text)
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_float=float64_from_decimal_text,
            parse_int=int_from_integer_text,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError:
        msg = f"{where} is not valid JSON"
        raise InvalidRecordValueError(msg) from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            msg = "an RCSB JSON object repeats a key"
            raise DuplicateKeyError(msg)
        obj[key] = value
    return obj


def _reject_constant(token: str) -> object:
    msg = f"an RCSB JSON response holds {token}, which is not valid JSON"
    raise InvalidRecordValueError(msg)


def _as_object(value: object, where: str) -> dict[str, object]:
    if type(value) is not dict:
        msg = f"{where} must be a JSON object"
        raise TypeMismatchError(msg)
    return cast("dict[str, object]", value)


def _check_keys(
    obj: dict[str, object],
    required: frozenset[str],
    where: str,
    *,
    allowed: frozenset[str] | None = None,
) -> None:
    keys = frozenset(obj)
    permitted = required if allowed is None else allowed
    missing = sorted(required - keys)
    if missing:
        msg = f"{where} lacks required member(s): {', '.join(missing)}"
        raise ColumnMismatchError(msg)
    extra = keys - permitted
    if extra:
        msg = f"{where} holds unexpected member(s) not declared in its schema"
        raise ColumnMismatchError(msg)


def _as_str(value: object, where: str) -> str:
    if type(value) is not str:
        msg = f"{where} must be a string"
        raise TypeMismatchError(msg)
    return check_string(value)


def _as_opt_str(value: object, where: str) -> str | None:
    if value is None:
        return None
    return _as_str(value, where)


def _as_int(value: object, where: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum or value > MAX_INTEGER:
        msg = f"{where} must be an integer from {minimum} to {MAX_INTEGER}"
        raise TypeMismatchError(msg)
    return value


def _as_opt_int(value: object, where: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    return _as_int(value, where, minimum=minimum)


def _as_opt_float(value: object, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{where} must be a finite number"
        raise TypeMismatchError(msg)
    return float(value)


def _as_opt_list(value: object, where: str) -> list[object]:
    if value is None:
        return []
    if type(value) is not list:
        msg = f"{where} must be a JSON array or null"
        raise TypeMismatchError(msg)
    return cast("list[object]", value)


def _parse_pdb_id(value: object, where: str) -> str:
    token = _as_str(value, where)
    try:
        return canonical_pdb_id(token, where, allow_legacy=True)
    except DataError:
        msg = f"{where} is not a valid PDB ID"
        raise InvalidRecordValueError(msg) from None


def _parse_timestamp_day(value: object, where: str) -> int:
    return utc_day(_as_str(value, where))


def _parse_opt_timestamp_date(value: object, where: str) -> dt.date | None:
    if value is None:
        return None
    return date_of(utc_day(_as_str(value, where)))


def _infer_provenance(pdb_id: str, raw_prov: object, where: str) -> str:
    if raw_prov is not None:
        prov = _as_object(raw_prov, where)
        _check_keys(prov, frozenset(), where, allowed=_PROVENANCE_ALLOWED)
        source_db = _as_opt_str(prov.get("source_db"), f"{where}.source_db")
        if source_db is not None and source_db:
            return source_db
    if is_csm_id(pdb_id):
        if pdb_id.startswith("AF_"):
            return "AlphaFoldDB"
        if pdb_id.startswith("MA_"):
            return "ModelArchive"
    return "PDB"


def _parse_search_hit(
    item: object, result_type: str, where: str
) -> tuple[str, str | None]:
    token = _as_str(item, where)
    if result_type == "entry":
        return _parse_pdb_id(token, where), None
    sep = "-" if result_type == "assembly" else "_"
    if sep not in token:
        msg = f"{where} does not carry expected {sep!r} separator for {result_type}"
        raise InvalidRecordValueError(msg)
    entry_part, sub_id = token.rsplit(sep, 1)
    if not sub_id or _ENTITY_ID.fullmatch(sub_id) is None:
        msg = f"{where} has an invalid sub-identifier"
        raise InvalidRecordValueError(msg)
    return _parse_pdb_id(entry_part, where), sub_id


def read_holdings_status(data: bytes) -> HoldingsStatus:
    """Parse one `/rest/v1/holdings/status/<id>` response strictly."""
    where = "the RCSB holdings status response"
    with _upstream():
        root = _as_object(_parse_json(data, where), where)
        _check_keys(root, _HOLDINGS_KEYS, where)
        pdb_id = _parse_pdb_id(root["rcsb_id"], f"{where}.rcsb_id")
        combined = _as_object(
            root["rcsb_repository_holdings_combined"],
            f"{where}.rcsb_repository_holdings_combined",
        )
        _check_keys(
            combined,
            _HOLDINGS_COMBINED_REQUIRED,
            f"{where}.rcsb_repository_holdings_combined",
            allowed=_HOLDINGS_COMBINED_ALLOWED,
        )
        status = _as_str(
            combined["status"], f"{where}.rcsb_repository_holdings_combined.status"
        )
        ids_obj = _as_object(
            root["rcsb_repository_holdings_combined_entry_container_identifiers"],
            f"{where}.identifiers",
        )
        _check_keys(ids_obj, _HOLDINGS_IDENTIFIERS_KEYS, f"{where}.identifiers")
        update_id = _as_str(ids_obj["update_id"], f"{where}.identifiers.update_id")
        if _UPDATE_ID.fullmatch(update_id) is None:
            msg = f"{where}.identifiers.update_id is not YYYY_WW"
            raise InvalidRecordValueError(msg)
        return HoldingsStatus(pdb_id=pdb_id, status=status, update_id=update_id)


def read_search_page(data: bytes) -> SearchPage:
    """Parse one RCSB Search API v2 response strictly."""
    where = "the RCSB Search API response"
    with _upstream():
        root = _as_object(_parse_json(data, where), where)
        _check_keys(root, _SEARCH_REQUIRED, where, allowed=_SEARCH_ALLOWED)
        _as_str(root["query_id"], f"{where}.query_id")
        result_type = _as_str(root["result_type"], f"{where}.result_type")
        if result_type not in _SEARCH_RESULT_TYPES:
            msg = f"{where}.result_type must be one of {sorted(_SEARCH_RESULT_TYPES)}"
            raise InvalidRecordValueError(msg)
        total = _as_int(root["total_count"], f"{where}.total_count")
        raw_hits = _as_opt_list(root.get("result_set"), f"{where}.result_set")
        matched = tuple(
            _parse_search_hit(item, result_type, f"{where}.result_set[{idx}]")
            for idx, item in enumerate(raw_hits)
        )
        pdb_ids = tuple(entry_id for entry_id, _ in matched)
        return SearchPage(
            total_count=total,
            result_type=result_type,
            pdb_ids=pdb_ids,
            matched_sub_ids=matched,
        )


def _graphql_entries_list(data: bytes, where: str) -> list[object]:
    root = _as_object(_parse_json(data, where), where)
    _check_keys(root, _GQL_TOP_KEYS, where)
    payload = _as_object(root["data"], f"{where}.data")
    _check_keys(payload, _GQL_DATA_KEYS, f"{where}.data")
    return _as_opt_list(payload["entries"], f"{where}.data.entries")


def read_planned_entries(data: bytes) -> tuple[PlannedEntry, ...]:
    """Parse one lightweight GraphQL planning batch strictly."""
    where = "the RCSB GraphQL planning response"
    with _upstream():
        entries_raw = _graphql_entries_list(data, where)
        parsed: list[PlannedEntry] = []
        for index, raw in enumerate(entries_raw):
            if raw is None:
                continue
            item_where = f"{where}.data.entries[{index}]"
            entry = _as_object(raw, item_where)
            _check_keys(
                entry,
                _PLAN_ENTRY_REQUIRED,
                item_where,
                allowed=_PLAN_ENTRY_ALLOWED,
            )
            pdb_id = _parse_pdb_id(entry["rcsb_id"], f"{item_where}.rcsb_id")
            acc = _as_object(
                entry["rcsb_accession_info"], f"{item_where}.rcsb_accession_info"
            )
            _check_keys(acc, _PLAN_ACCESSION_KEYS, f"{item_where}.rcsb_accession_info")
            public_day = _parse_timestamp_day(
                acc["initial_release_date"],
                f"{item_where}.rcsb_accession_info.initial_release_date",
            )
            major = _as_int(
                acc["major_revision"],
                f"{item_where}.rcsb_accession_info.major_revision",
                minimum=1,
            )
            minor = _as_int(
                acc["minor_revision"],
                f"{item_where}.rcsb_accession_info.minor_revision",
                minimum=0,
            )
            provenance = _infer_provenance(
                pdb_id,
                entry.get("rcsb_comp_model_provenance"),
                f"{item_where}.rcsb_comp_model_provenance",
            )
            methods = _parse_methods(entry.get("exptl"), f"{item_where}.exptl")
            asm_ids = _parse_plan_assemblies(
                entry.get("assemblies"), f"{item_where}.assemblies"
            )
            comp_ids = _parse_plan_comp_ids(
                entry.get("nonpolymer_entities"), f"{item_where}.nonpolymer_entities"
            )
            parsed.append(
                PlannedEntry(
                    pdb_id=pdb_id,
                    provenance_source=provenance,
                    public_day=public_day,
                    major_revision=major,
                    minor_revision=minor,
                    experimental_methods=methods,
                    assembly_ids=asm_ids,
                    comp_ids=comp_ids,
                )
            )
        return tuple(parsed)


def _parse_methods(raw: object, where: str) -> tuple[str, ...]:
    methods: set[str] = set()
    for idx, exptl_raw in enumerate(_as_opt_list(raw, where)):
        exptl = _as_object(exptl_raw, f"{where}[{idx}]")
        _check_keys(exptl, _EXPTL_KEYS, f"{where}[{idx}]")
        method = _as_opt_str(exptl["method"], f"{where}[{idx}].method")
        if method is not None:
            methods.add(method)
    return tuple(sorted(methods))


def _parse_plan_assemblies(raw: object, where: str) -> tuple[str, ...]:
    ids: set[str] = set()
    for idx, item in enumerate(_as_opt_list(raw, where)):
        if item is None:
            continue
        asm = _as_object(item, f"{where}[{idx}]")
        _check_keys(asm, _ASSEMBLY_REQUIRED, f"{where}[{idx}]")
        cid = _as_object(
            asm["rcsb_assembly_container_identifiers"], f"{where}[{idx}].identifiers"
        )
        _check_keys(cid, _ASSEMBLY_ID_KEYS, f"{where}[{idx}].identifiers")
        aid = _as_str(cid["assembly_id"], f"{where}[{idx}].identifiers.assembly_id")
        ids.add(aid)
    return tuple(sorted(ids))


def _parse_plan_comp_ids(raw: object, where: str) -> tuple[str, ...]:
    ids: set[str] = set()
    for idx, item in enumerate(_as_opt_list(raw, where)):
        if item is None:
            continue
        np = _as_object(item, f"{where}[{idx}]")
        _check_keys(np, _NONPOLYMER_REQUIRED, f"{where}[{idx}]")
        cid = _as_object(
            np["rcsb_nonpolymer_entity_container_identifiers"],
            f"{where}[{idx}].identifiers",
        )
        _check_keys(
            cid,
            frozenset(),
            f"{where}[{idx}].identifiers",
            allowed=_NONPOLYMER_ID_ALLOWED,
        )
        comp = _as_opt_str(
            cid.get("nonpolymer_comp_id"),
            f"{where}[{idx}].identifiers.nonpolymer_comp_id",
        )
        if comp is not None:
            ids.add(comp)
    return tuple(sorted(ids))


def read_graphql_entries(data: bytes) -> tuple[RcsbEntry, ...]:
    """Parse one full GraphQL metadata batch strictly."""
    where = "the RCSB GraphQL entries response"
    with _upstream():
        entries_raw = _graphql_entries_list(data, where)
        return tuple(
            _parse_full_entry(raw, f"{where}.data.entries[{index}]")
            for index, raw in enumerate(entries_raw)
            if raw is not None
        )


def _parse_keywords(raw: object, where: str) -> tuple[str, ...]:
    keywords: set[str] = set()
    if raw is None:
        return ()
    kw = _as_object(raw, where)
    _check_keys(kw, frozenset(), where, allowed=_KEYWORDS_ALLOWED)
    for field in ("pdbx_keywords", "text"):
        val = _as_opt_str(kw.get(field), f"{where}.{field}")
        if val is not None and val:
            for token in val.split(","):
                cleaned = token.strip()
                if cleaned:
                    keywords.add(cleaned)
    return tuple(sorted(keywords))


def _parse_refine(raw: object, where: str) -> tuple[float | None, float | None]:
    r_work: float | None = None
    r_free: float | None = None
    for idx, ref_raw in enumerate(_as_opt_list(raw, where)):
        if ref_raw is None:
            continue
        ref = _as_object(ref_raw, f"{where}[{idx}]")
        _check_keys(ref, frozenset(), f"{where}[{idx}]", allowed=_REFINE_ALLOWED)
        if r_work is None:
            r_work = _as_opt_float(
                ref.get("ls_R_factor_R_work"), f"{where}[{idx}].ls_R_factor_R_work"
            )
        if r_free is None:
            r_free = _as_opt_float(
                ref.get("ls_R_factor_R_free"), f"{where}[{idx}].ls_R_factor_R_free"
            )
    return r_work, r_free


def _parse_software(raw: object, where: str) -> tuple[str, ...]:
    software: set[str] = set()
    for idx, sw_raw in enumerate(_as_opt_list(raw, where)):
        if sw_raw is None:
            continue
        sw = _as_object(sw_raw, f"{where}[{idx}]")
        _check_keys(sw, frozenset(), f"{where}[{idx}]", allowed=_SOFTWARE_ALLOWED)
        sw_name = _as_opt_str(sw.get("name"), f"{where}[{idx}].name")
        if sw_name is not None and sw_name:
            software.add(sw_name)
    return tuple(sorted(software))


def _parse_global_plddt(raw: object, where: str) -> float | None:
    for idx, qa_raw in enumerate(_as_opt_list(raw, where)):
        if qa_raw is None:
            continue
        qa_obj = _as_object(qa_raw, f"{where}[{idx}]")
        _check_keys(qa_obj, frozenset(), f"{where}[{idx}]", allowed=_MA_QA_GLOBAL_OUTER)
        for j, m_raw in enumerate(
            _as_opt_list(
                qa_obj.get("ma_qa_metric_global"),
                f"{where}[{idx}].ma_qa_metric_global",
            )
        ):
            if m_raw is None:
                continue
            metric = _as_object(m_raw, f"{where}.ma_qa_metric_global[{j}]")
            _check_keys(
                metric,
                frozenset(),
                f"{where}.ma_qa_metric_global[{j}]",
                allowed=_MA_QA_GLOBAL_ITEM,
            )
            if metric.get("type") == "pLDDT":
                return _as_opt_float(
                    metric.get("value"), f"{where}.ma_qa_metric_global[{j}].value"
                )
    return None


def _parse_entry_scalars(
    entry: dict[str, object], where: str
) -> dict[str, object]:
    title: str | None = None
    if entry.get("struct") is not None:
        struct = _as_object(entry["struct"], f"{where}.struct")
        _check_keys(struct, _STRUCT_KEYS, f"{where}.struct")
        title = _as_opt_str(struct["title"], f"{where}.struct.title")

    r_work, r_free = _parse_refine(entry.get("refine"), f"{where}.refine")

    space_group: str | None = None
    if entry.get("symmetry") is not None:
        sym = _as_object(entry["symmetry"], f"{where}.symmetry")
        _check_keys(sym, frozenset(), f"{where}.symmetry", allowed=_SYMMETRY_ALLOWED)
        space_group = _as_opt_str(
            sym.get("space_group_name_H_M"), f"{where}.symmetry.space_group_name_H_M"
        )

    return {
        "title": title,
        "keywords": _parse_keywords(
            entry.get("struct_keywords"), f"{where}.struct_keywords"
        ),
        "r_work": r_work,
        "r_free": r_free,
        "space_group": space_group,
        "refinement_software": _parse_software(
            entry.get("software"), f"{where}.software"
        ),
        "global_plddt": _parse_global_plddt(
            entry.get("rcsb_ma_qa_metric_global"),
            f"{where}.rcsb_ma_qa_metric_global",
        ),
    }


def _parse_entry_info(
    raw_info: object, where: str
) -> tuple[float | None, int | None, int | None, int | None, int | None, float | None]:
    if raw_info is None:
        return None, None, None, None, None, None
    info = _as_object(raw_info, where)
    _check_keys(info, frozenset(), where, allowed=_ENTRY_INFO_ALLOWED)
    res_values: list[float] = []
    for idx, res in enumerate(
        _as_opt_list(info.get("resolution_combined"), f"{where}.resolution_combined")
    ):
        val = _as_opt_float(res, f"{where}.resolution_combined[{idx}]")
        if val is not None:
            res_values.append(val)
    resolution = min(res_values) if res_values else None
    return (
        resolution,
        _as_opt_int(info.get("polymer_entity_count"), f"{where}.polymer_entity_count"),
        _as_opt_int(
            info.get("nonpolymer_entity_count"), f"{where}.nonpolymer_entity_count"
        ),
        _as_opt_int(info.get("solvent_entity_count"), f"{where}.solvent_entity_count"),
        _as_opt_int(info.get("assembly_count"), f"{where}.assembly_count"),
        _as_opt_float(info.get("molecular_weight"), f"{where}.molecular_weight"),
    )


def _parse_full_entry(raw: object, where: str) -> RcsbEntry:
    entry = _as_object(raw, where)
    _check_keys(entry, _FULL_ENTRY_REQUIRED, where, allowed=_FULL_ENTRY_ALLOWED)
    pdb_id = _parse_pdb_id(entry["rcsb_id"], f"{where}.rcsb_id")
    provenance = _infer_provenance(
        pdb_id,
        entry.get("rcsb_comp_model_provenance"),
        f"{where}.rcsb_comp_model_provenance",
    )
    methods = _parse_methods(entry.get("exptl"), f"{where}.exptl")
    scalars = _parse_entry_scalars(entry, where)
    res, poly_cnt, nonpoly_cnt, water_cnt, asm_cnt, mw_kda = _parse_entry_info(
        entry.get("rcsb_entry_info"), f"{where}.rcsb_entry_info"
    )

    acc = _as_object(entry["rcsb_accession_info"], f"{where}.rcsb_accession_info")
    _check_keys(acc, _FULL_ACCESSION_KEYS, f"{where}.rcsb_accession_info")
    public_day = _parse_timestamp_day(
        acc["initial_release_date"],
        f"{where}.rcsb_accession_info.initial_release_date",
    )
    deposit = _parse_opt_timestamp_date(
        acc["deposit_date"], f"{where}.rcsb_accession_info.deposit_date"
    )
    revision = _parse_opt_timestamp_date(
        acc["revision_date"], f"{where}.rcsb_accession_info.revision_date"
    )
    major = _as_int(
        acc["major_revision"], f"{where}.rcsb_accession_info.major_revision", minimum=1
    )
    minor = _as_int(
        acc["minor_revision"], f"{where}.rcsb_accession_info.minor_revision", minimum=0
    )
    _as_opt_str(acc["status_code"], f"{where}.rcsb_accession_info.status_code")

    polymers, poly_instances = _parse_polymer_section(
        entry.get("polymer_entities"), f"{where}.polymer_entities"
    )
    ligands, nonpoly_instances = _parse_nonpolymer_section(
        entry.get("nonpolymer_entities"), f"{where}.nonpolymer_entities"
    )
    assemblies = _parse_assemblies(entry.get("assemblies"), f"{where}.assemblies")
    affinities = _parse_affinities(
        entry.get("rcsb_binding_affinity"), f"{where}.rcsb_binding_affinity"
    )
    citations = _parse_citations(
        entry.get("rcsb_primary_citation"),
        entry.get("citation"),
        where,
    )
    return RcsbEntry(
        pdb_id=pdb_id,
        provenance_source=provenance,
        public_day=public_day,
        deposit_date=deposit,
        revision_date=revision,
        major_revision=major,
        minor_revision=minor,
        title=cast("str | None", scalars["title"]),
        experimental_methods=methods,
        resolution_angstrom=res,
        r_work=cast("float | None", scalars["r_work"]),
        r_free=cast("float | None", scalars["r_free"]),
        space_group=cast("str | None", scalars["space_group"]),
        refinement_software=cast("tuple[str, ...]", scalars["refinement_software"]),
        polymer_entity_count=poly_cnt,
        nonpolymer_entity_count=nonpoly_cnt,
        water_count=water_cnt,
        assembly_count=asm_cnt,
        molecular_weight_kda=mw_kda,
        keywords=cast("tuple[str, ...]", scalars["keywords"]),
        global_plddt=cast("float | None", scalars["global_plddt"]),
        polymer_entities=polymers,
        ligands=ligands,
        assemblies=assemblies,
        binding_affinities=affinities,
        nonpolymer_instances=nonpoly_instances,
        polymer_instances=poly_instances,
        citations=citations,
    )


def _parse_polymer_section(
    raw: object, where: str
) -> tuple[tuple[RcsbPolymerEntity, ...], tuple[RcsbPolymerInstance, ...]]:
    entities: list[RcsbPolymerEntity] = []
    instances: list[RcsbPolymerInstance] = []
    for idx, poly_raw in enumerate(_as_opt_list(raw, where)):
        if poly_raw is None:
            continue
        p_where = f"{where}[{idx}]"
        poly = _as_object(poly_raw, p_where)
        _check_keys(poly, _POLYMER_REQUIRED, p_where, allowed=_POLYMER_ALLOWED)
        ids_obj = _as_object(
            poly["rcsb_polymer_entity_container_identifiers"], f"{p_where}.identifiers"
        )
        _check_keys(
            ids_obj,
            _POLYMER_ID_REQUIRED,
            f"{p_where}.identifiers",
            allowed=_POLYMER_ID_ALLOWED,
        )
        entity_id = _as_str(ids_obj["entity_id"], f"{p_where}.identifiers.entity_id")
        if _ENTITY_ID.fullmatch(entity_id) is None:
            msg = f"{p_where}.identifiers.entity_id has an invalid form"
            raise InvalidRecordValueError(msg)

        entity = _parse_polymer_entity(poly, ids_obj, entity_id, p_where)
        if entity is not None:
            entities.append(entity)
        instances.extend(
            _parse_polymer_instances(
                poly.get("polymer_entity_instances"), entity_id, p_where
            )
        )
    return tuple(entities), tuple(instances)


def _parse_polymer_desc(
    raw: object, where: str
) -> tuple[str | None, int | None, float | None, tuple[str, ...]]:
    if raw is None:
        return None, None, None, ()
    desc_obj = _as_object(raw, where)
    _check_keys(desc_obj, frozenset(), where, allowed=_POLYMER_DESC_ALLOWED)
    description = _as_opt_str(
        desc_obj.get("pdbx_description"), f"{where}.pdbx_description"
    )
    mutation_count: int | None = None
    mut_str = _as_opt_str(desc_obj.get("pdbx_mutation"), f"{where}.pdbx_mutation")
    if mut_str is not None and mut_str:
        mutation_count = len([m for m in mut_str.split(",") if m.strip()])
    formula_weight_kda = _as_opt_float(
        desc_obj.get("formula_weight"), f"{where}.formula_weight"
    )
    ec_numbers: set[str] = set()
    for i, ec_raw in enumerate(
        _as_opt_list(desc_obj.get("rcsb_ec_lineage"), f"{where}.rcsb_ec_lineage")
    ):
        if ec_raw is None:
            continue
        ec_obj = _as_object(ec_raw, f"{where}.rcsb_ec_lineage[{i}]")
        ec_id = _as_opt_str(ec_obj.get("id"), f"{where}.rcsb_ec_lineage[{i}].id")
        if ec_id is not None and ec_id:
            ec_numbers.add(ec_id)
    return description, mutation_count, formula_weight_kda, tuple(sorted(ec_numbers))


def _parse_host_organisms(raw: object, where: str) -> tuple[str, ...]:
    hosts: set[str] = set()
    for i, h_raw in enumerate(_as_opt_list(raw, where)):
        if h_raw is None:
            continue
        h_obj = _as_object(h_raw, f"{where}[{i}]")
        _check_keys(h_obj, frozenset(), f"{where}[{i}]", allowed=_HOST_ORGANISM_ALLOWED)
        h_name = _as_opt_str(
            h_obj.get("ncbi_scientific_name"),
            f"{where}[{i}].ncbi_scientific_name",
        )
        if h_name is not None and h_name:
            hosts.add(h_name)
    return tuple(sorted(hosts))


def _parse_polymer_entity(
    poly: dict[str, object],
    ids_obj: dict[str, object],
    entity_id: str,
    where: str,
) -> RcsbPolymerEntity | None:
    if poly.get("entity_poly") is None:
        return None
    ep = _as_object(poly["entity_poly"], f"{where}.entity_poly")
    _check_keys(ep, frozenset(), f"{where}.entity_poly", allowed=_ENTITY_POLY_ALLOWED)
    seq_can = _as_opt_str(
        ep.get("pdbx_seq_one_letter_code_can"),
        f"{where}.entity_poly.pdbx_seq_one_letter_code_can",
    )
    if seq_can is None:
        return None
    sequence = seq_can.replace("\n", "").replace("\r", "")
    canonical_sequence(sequence)
    seq_raw_val = _as_opt_str(
        ep.get("pdbx_seq_one_letter_code"),
        f"{where}.entity_poly.pdbx_seq_one_letter_code",
    )
    sequence_raw = (
        None if seq_raw_val is None else seq_raw_val.replace("\n", "").replace("\r", "")
    )
    polymer_type = _as_opt_str(
        ep.get("rcsb_entity_polymer_type"),
        f"{where}.entity_poly.rcsb_entity_polymer_type",
    )
    asym_ids = tuple(
        sorted(
            {
                _as_str(c, f"{where}.identifiers.asym_ids[{i}]")
                for i, c in enumerate(
                    _as_opt_list(
                        ids_obj.get("asym_ids"), f"{where}.identifiers.asym_ids"
                    )
                )
            }
        )
    )
    auth_asym_ids = tuple(
        sorted(
            {
                _as_str(c, f"{where}.identifiers.auth_asym_ids[{i}]")
                for i, c in enumerate(
                    _as_opt_list(
                        ids_obj.get("auth_asym_ids"),
                        f"{where}.identifiers.auth_asym_ids",
                    )
                )
            }
        )
    )
    uniprots = tuple(
        sorted(
            {
                _as_str(u, f"{where}.identifiers.uniprot_ids[{i}]")
                for i, u in enumerate(
                    _as_opt_list(
                        ids_obj.get("uniprot_ids"), f"{where}.identifiers.uniprot_ids"
                    )
                )
            }
        )
    )

    description, mutation_count, formula_weight_kda, ec_numbers = _parse_polymer_desc(
        poly.get("rcsb_polymer_entity"), f"{where}.rcsb_polymer_entity"
    )
    taxa, org_names, gene_names = _parse_source_organisms(
        poly.get("rcsb_entity_source_organism"), f"{where}.rcsb_entity_source_organism"
    )
    hosts = _parse_host_organisms(
        poly.get("rcsb_entity_host_organism"), f"{where}.rcsb_entity_host_organism"
    )
    clusters = _parse_clusters(
        poly.get("rcsb_cluster_membership"), f"{where}.rcsb_cluster_membership"
    )
    return RcsbPolymerEntity(
        entity_id=entity_id,
        sequence=sequence,
        sequence_raw=sequence_raw,
        polymer_type=polymer_type,
        taxon_ids=taxa,
        organism_names=org_names,
        expression_hosts=hosts,
        uniprot_accessions=uniprots,
        gene_names=gene_names,
        ec_numbers=ec_numbers,
        asym_ids=asym_ids,
        auth_asym_ids=auth_asym_ids,
        mutation_count=mutation_count,
        formula_weight_kda=formula_weight_kda,
        description=description,
        cluster_id_30=clusters.get(30),
        cluster_id_50=clusters.get(50),
        cluster_id_70=clusters.get(70),
        cluster_id_90=clusters.get(90),
        cluster_id_95=clusters.get(95),
        cluster_id_100=clusters.get(100),
    )


def _parse_source_organisms(
    raw: object, where: str
) -> tuple[tuple[int, ...] | None, tuple[str, ...], tuple[str, ...]]:
    taxa: set[int] = set()
    names: set[str] = set()
    genes: set[str] = set()
    for idx, org_raw in enumerate(_as_opt_list(raw, where)):
        if org_raw is None:
            continue
        org = _as_object(org_raw, f"{where}[{idx}]")
        _check_keys(org, frozenset(), f"{where}[{idx}]", allowed=_ORGANISM_ALLOWED)
        tax_id = _as_opt_int(
            org.get("ncbi_taxonomy_id"), f"{where}[{idx}].ncbi_taxonomy_id", minimum=1
        )
        if tax_id is not None:
            taxa.add(tax_id)
        sci = _as_opt_str(
            org.get("ncbi_scientific_name"), f"{where}[{idx}].ncbi_scientific_name"
        )
        if sci is not None and sci:
            names.add(sci)
        for j, g_raw in enumerate(
            _as_opt_list(org.get("rcsb_gene_name"), f"{where}[{idx}].rcsb_gene_name")
        ):
            if g_raw is None:
                continue
            g_obj = _as_object(g_raw, f"{where}[{idx}].rcsb_gene_name[{j}]")
            val = _as_opt_str(
                g_obj.get("value"), f"{where}[{idx}].rcsb_gene_name[{j}].value"
            )
            if val is not None and val:
                genes.add(val)
    return (
        tuple(sorted(taxa)) if taxa else None,
        tuple(sorted(names)),
        tuple(sorted(genes)),
    )


def _parse_clusters(raw: object, where: str) -> dict[int, int]:
    out: dict[int, int] = {}
    for idx, c_raw in enumerate(_as_opt_list(raw, where)):
        if c_raw is None:
            continue
        c_obj = _as_object(c_raw, f"{where}[{idx}]")
        _check_keys(c_obj, frozenset(), f"{where}[{idx}]", allowed=_CLUSTER_ALLOWED)
        ident = _as_opt_int(c_obj.get("identity"), f"{where}[{idx}].identity")
        cid = _as_opt_int(c_obj.get("cluster_id"), f"{where}[{idx}].cluster_id")
        if ident in {30, 50, 70, 90, 95, 100} and cid is not None:
            out[ident] = cid
    return out


def _parse_polymer_instances(
    raw: object, entity_id: str, where: str
) -> list[RcsbPolymerInstance]:
    out: list[RcsbPolymerInstance] = []
    for idx, inst_raw in enumerate(
        _as_opt_list(raw, f"{where}.polymer_entity_instances")
    ):
        if inst_raw is None:
            continue
        i_where = f"{where}.polymer_entity_instances[{idx}]"
        inst = _as_object(inst_raw, i_where)
        _check_keys(
            inst, _POLY_INST_REQUIRED, i_where, allowed=_POLY_INST_ALLOWED
        )
        cid = _as_object(
            inst["rcsb_polymer_entity_instance_container_identifiers"],
            f"{i_where}.identifiers",
        )
        _check_keys(
            cid,
            _POLY_INST_ID_REQUIRED,
            f"{i_where}.identifiers",
            allowed=_POLY_INST_ID_ALLOWED,
        )
        asym_id = _as_str(cid["asym_id"], f"{i_where}.identifiers.asym_id")
        if _ASYM_ID.fullmatch(asym_id) is None:
            msg = f"{i_where}.identifiers.asym_id has an invalid form"
            raise InvalidRecordValueError(msg)
        auth_asym = _as_opt_str(
            cid.get("auth_asym_id"), f"{i_where}.identifiers.auth_asym_id"
        )
        clash = rama = rota = rsrz = None
        for v_idx, v_raw in enumerate(
            _as_opt_list(
                inst.get("rcsb_polymer_instance_validation_score"),
                f"{i_where}.validation_score",
            )
        ):
            if v_raw is None:
                continue
            v_obj = _as_object(v_raw, f"{i_where}.validation_score[{v_idx}]")
            _check_keys(
                v_obj,
                frozenset(),
                f"{i_where}.validation_score[{v_idx}]",
                allowed=_POLY_VAL_ALLOWED,
            )
            clash = _as_opt_float(v_obj.get("clashscore"), f"{i_where}.clashscore")
            rama = _as_opt_float(
                v_obj.get("rama_outliers_percent"), f"{i_where}.rama_outliers_percent"
            )
            rota = _as_opt_float(
                v_obj.get("rota_outliers_percent"), f"{i_where}.rota_outliers_percent"
            )
            rsrz = _as_opt_float(
                v_obj.get("rsrz_outliers_percent"), f"{i_where}.rsrz_outliers_percent"
            )
            break
        unmodeled: int | None = None
        modeled: int | None = None
        for f_idx, f_raw in enumerate(
            _as_opt_list(
                inst.get("rcsb_polymer_instance_feature_summary"),
                f"{i_where}.feature_summary",
            )
        ):
            if f_raw is None:
                continue
            f_obj = _as_object(f_raw, f"{i_where}.feature_summary[{f_idx}]")
            _check_keys(
                f_obj,
                frozenset(),
                f"{i_where}.feature_summary[{f_idx}]",
                allowed=_FEATURE_SUMMARY_ALLOWED,
            )
            ftype = _as_opt_str(f_obj.get("type"), f"{i_where}.feature_summary.type")
            cnt = _as_opt_int(f_obj.get("count"), f"{i_where}.feature_summary.count")
            if ftype == "UNOBSERVED_RESIDUE_XYZ" and cnt is not None:
                unmodeled = cnt
            elif ftype == "OBSERVED_RESIDUE_XYZ" and cnt is not None:
                modeled = cnt
        out.append(
            RcsbPolymerInstance(
                entity_id=entity_id,
                asym_id=asym_id,
                auth_asym_id=auth_asym,
                clashscore=clash,
                ramachandran_outliers_percent=rama,
                rotamer_outliers_percent=rota,
                rsrz_outliers_percent=rsrz,
                unmodeled_residue_count=unmodeled,
                modeled_residue_count=modeled,
            )
        )
    return out


def _parse_nonpolymer_section(
    raw: object, where: str
) -> tuple[tuple[RcsbLigand, ...], tuple[RcsbNonpolymerInstance, ...]]:
    ligands: list[RcsbLigand] = []
    instances: list[RcsbNonpolymerInstance] = []
    for idx, lig_raw in enumerate(_as_opt_list(raw, where)):
        if lig_raw is None:
            continue
        l_where = f"{where}[{idx}]"
        lig = _as_object(lig_raw, l_where)
        _check_keys(lig, _NONPOLYMER_REQUIRED, l_where, allowed=_NONPOLYMER_ALLOWED)
        ids_obj = _as_object(
            lig["rcsb_nonpolymer_entity_container_identifiers"],
            f"{l_where}.identifiers",
        )
        _check_keys(
            ids_obj,
            frozenset({"entity_id"}),
            f"{l_where}.identifiers",
            allowed=_NONPOLYMER_ID_ALLOWED,
        )
        entity_id = _as_str(ids_obj["entity_id"], f"{l_where}.identifiers.entity_id")
        if _ENTITY_ID.fullmatch(entity_id) is None:
            msg = f"{l_where}.identifiers.entity_id has an invalid form"
            raise InvalidRecordValueError(msg)
        fallback_comp = _as_opt_str(
            ids_obj.get("nonpolymer_comp_id"),
            f"{l_where}.identifiers.nonpolymer_comp_id",
        )
        parsed_lig = _parse_ligand_entity(lig, entity_id, l_where)
        if parsed_lig is not None:
            ligands.append(parsed_lig)
        instances.extend(
            _parse_nonpolymer_instances(
                lig.get("nonpolymer_entity_instances"),
                entity_id,
                fallback_comp,
                l_where,
            )
        )
    return tuple(ligands), tuple(instances)


def _parse_ligand_entity(
    lig: dict[str, object], entity_id: str, where: str
) -> RcsbLigand | None:
    if lig.get("nonpolymer_comp") is None:
        return None
    comp = _as_object(lig["nonpolymer_comp"], f"{where}.nonpolymer_comp")
    _check_keys(
        comp, frozenset(), f"{where}.nonpolymer_comp", allowed=_NONPOLYMER_COMP_ALLOWED
    )
    if comp.get("chem_comp") is None:
        return None
    chem = _as_object(comp["chem_comp"], f"{where}.nonpolymer_comp.chem_comp")
    _check_keys(
        chem,
        _CHEM_COMP_REQUIRED,
        f"{where}.nonpolymer_comp.chem_comp",
        allowed=_CHEM_COMP_ALLOWED,
    )
    comp_id = _as_str(chem["id"], f"{where}.nonpolymer_comp.chem_comp.id")
    if _COMP_ID.fullmatch(comp_id) is None:
        msg = f"{where}.nonpolymer_comp.chem_comp.id has an invalid form"
        raise InvalidRecordValueError(msg)
    name = _as_opt_str(chem.get("name"), f"{where}.chem_comp.name")
    formula = _as_opt_str(chem.get("formula"), f"{where}.chem_comp.formula")
    formula_weight = _as_opt_float(
        chem.get("formula_weight"), f"{where}.chem_comp.formula_weight"
    )
    comp_type = _as_opt_str(chem.get("type"), f"{where}.chem_comp.type")

    smiles = inchi = inchikey = None
    if comp.get("rcsb_chem_comp_descriptor") is not None:
        desc = _as_object(
            comp["rcsb_chem_comp_descriptor"], f"{where}.rcsb_chem_comp_descriptor"
        )
        _check_keys(desc, _DESCRIPTOR_KEYS, f"{where}.rcsb_chem_comp_descriptor")
        smiles_plain = _as_opt_str(desc["SMILES"], f"{where}.descriptor.SMILES")
        smiles_stereo = _as_opt_str(
            desc["SMILES_stereo"], f"{where}.descriptor.SMILES_stereo"
        )
        smiles = smiles_stereo if smiles_stereo is not None else smiles_plain
        inchi = _as_opt_str(desc["InChI"], f"{where}.descriptor.InChI")
        inchikey = _as_opt_str(desc["InChIKey"], f"{where}.descriptor.InChIKey")

    drugbank_id = chembl_id = pubchem_cid = None
    if comp.get("rcsb_chem_comp_container_identifiers") is not None:
        cids = _as_object(
            comp["rcsb_chem_comp_container_identifiers"], f"{where}.comp_identifiers"
        )
        _check_keys(
            cids,
            frozenset(),
            f"{where}.comp_identifiers",
            allowed=_COMP_IDENTIFIERS_ALLOWED,
        )
        drugbank_id = _as_opt_str(cids.get("drugbank_id"), f"{where}.drugbank_id")
        chembl_id = _as_opt_str(cids.get("chembl_id"), f"{where}.chembl_id")
        pubchem_cid = _as_opt_str(cids.get("pubchem_cid"), f"{where}.pubchem_cid")

    return RcsbLigand(
        entity_id=entity_id,
        comp_id=comp_id,
        name=name,
        formula=formula,
        formula_weight=formula_weight,
        comp_type=comp_type,
        smiles=smiles,
        inchi=inchi,
        inchikey=inchikey,
        drugbank_id=drugbank_id,
        chembl_id=chembl_id,
        pubchem_cid=pubchem_cid,
    )


def _parse_nonpolymer_instances(
    raw: object, entity_id: str, fallback_comp: str | None, where: str
) -> list[RcsbNonpolymerInstance]:
    out: list[RcsbNonpolymerInstance] = []
    for idx, inst_raw in enumerate(
        _as_opt_list(raw, f"{where}.nonpolymer_entity_instances")
    ):
        if inst_raw is None:
            continue
        i_where = f"{where}.nonpolymer_entity_instances[{idx}]"
        inst = _as_object(inst_raw, i_where)
        _check_keys(
            inst, _NONPOLY_INST_REQUIRED, i_where, allowed=_NONPOLY_INST_ALLOWED
        )
        cid = _as_object(
            inst["rcsb_nonpolymer_entity_instance_container_identifiers"],
            f"{i_where}.identifiers",
        )
        _check_keys(
            cid,
            _NONPOLY_INST_ID_REQUIRED,
            f"{i_where}.identifiers",
            allowed=_NONPOLY_INST_ID_ALLOWED,
        )
        asym_id = _as_str(cid["asym_id"], f"{i_where}.identifiers.asym_id")
        if _ASYM_ID.fullmatch(asym_id) is None:
            msg = f"{i_where}.identifiers.asym_id has an invalid form"
            raise InvalidRecordValueError(msg)
        comp_id = _as_opt_str(cid.get("comp_id"), f"{i_where}.comp_id") or fallback_comp
        if comp_id is None:
            continue
        auth_asym = _as_opt_str(cid.get("auth_asym_id"), f"{i_where}.auth_asym_id")
        auth_seq = (
            None
            if cid.get("auth_seq_id") is None
            else str(cid["auth_seq_id"])
            if type(cid["auth_seq_id"]) is int
            else _as_str(cid["auth_seq_id"], f"{i_where}.auth_seq_id")
        )
        rscc = rsr = lldf = occ = bfac = mbonds = mangles = None
        for v_idx, v_raw in enumerate(
            _as_opt_list(
                inst.get("rcsb_nonpolymer_instance_validation_score"),
                f"{i_where}.validation_score",
            )
        ):
            if v_raw is None:
                continue
            v_obj = _as_object(v_raw, f"{i_where}.validation_score[{v_idx}]")
            _check_keys(
                v_obj,
                frozenset(),
                f"{i_where}.validation_score[{v_idx}]",
                allowed=_NONPOLY_VAL_ALLOWED,
            )
            rscc = _as_opt_float(v_obj.get("RSCC"), f"{i_where}.RSCC")
            rsr = _as_opt_float(v_obj.get("RSR"), f"{i_where}.RSR")
            lldf = _as_opt_float(v_obj.get("LLDF"), f"{i_where}.LLDF")
            occ = _as_opt_float(
                v_obj.get("average_occupancy"), f"{i_where}.average_occupancy"
            )
            bfac = _as_opt_float(
                v_obj.get("average_b_factor"), f"{i_where}.average_b_factor"
            )
            mbonds = _as_opt_float(
                v_obj.get("mogul_bonds_RMSZ"), f"{i_where}.mogul_bonds_RMSZ"
            )
            mangles = _as_opt_float(
                v_obj.get("mogul_angles_RMSZ"), f"{i_where}.mogul_angles_RMSZ"
            )
            break
        is_covalent = False
        for f_idx, f_raw in enumerate(
            _as_opt_list(
                inst.get("rcsb_nonpolymer_instance_feature_summary"),
                f"{i_where}.feature_summary",
            )
        ):
            if f_raw is None:
                continue
            f_obj = _as_object(f_raw, f"{i_where}.feature_summary[{f_idx}]")
            _check_keys(
                f_obj,
                frozenset(),
                f"{i_where}.feature_summary[{f_idx}]",
                allowed=_FEATURE_SUMMARY_ALLOWED,
            )
            ftype = _as_opt_str(f_obj.get("type"), f"{i_where}.feature_summary.type")
            cnt = _as_opt_int(f_obj.get("count"), f"{i_where}.feature_summary.count")
            if ftype == "COVALENT_LINK" and cnt is not None and cnt > 0:
                is_covalent = True
        out.append(
            RcsbNonpolymerInstance(
                entity_id=entity_id,
                comp_id=comp_id,
                asym_id=asym_id,
                auth_asym_id=auth_asym,
                auth_seq_id=auth_seq,
                rscc=rscc,
                rsr=rsr,
                lldf=lldf,
                occupancy=occ,
                average_b_factor=bfac,
                mogul_bonds_rmsz=mbonds,
                mogul_angles_rmsz=mangles,
                is_covalent=is_covalent,
            )
        )
    return out


def _parse_assemblies(raw: object, where: str) -> tuple[RcsbAssembly, ...]:
    out: list[RcsbAssembly] = []
    for idx, a_raw in enumerate(_as_opt_list(raw, where)):
        if a_raw is None:
            continue
        a_where = f"{where}[{idx}]"
        asm = _as_object(a_raw, a_where)
        _check_keys(asm, _ASSEMBLY_REQUIRED, a_where, allowed=_ASSEMBLY_ALLOWED)
        cid = _as_object(
            asm["rcsb_assembly_container_identifiers"], f"{a_where}.identifiers"
        )
        _check_keys(cid, _ASSEMBLY_ID_KEYS, f"{a_where}.identifiers")
        assembly_id = _as_str(cid["assembly_id"], f"{a_where}.assembly_id")

        poly_cnt = nonpoly_cnt = None
        poly_comp = None
        if asm.get("rcsb_assembly_info") is not None:
            info = _as_object(asm["rcsb_assembly_info"], f"{a_where}.info")
            _check_keys(
                info, frozenset(), f"{a_where}.info", allowed=_ASSEMBLY_INFO_ALLOWED
            )
            poly_cnt = _as_opt_int(
                info.get("polymer_entity_instance_count"), f"{a_where}.poly_cnt"
            )
            nonpoly_cnt = _as_opt_int(
                info.get("nonpolymer_entity_instance_count"), f"{a_where}.nonpoly_cnt"
            )
            poly_comp = _as_opt_str(
                info.get("polymer_composition"), f"{a_where}.polymer_composition"
            )

        oligo_cnt = None
        oligo_det = None
        if asm.get("pdbx_struct_assembly") is not None:
            psa = _as_object(asm["pdbx_struct_assembly"], f"{a_where}.psa")
            _check_keys(
                psa, frozenset(), f"{a_where}.psa", allowed=_STRUCT_ASSEMBLY_ALLOWED
            )
            oligo_cnt = _as_opt_int(
                psa.get("oligomeric_count"), f"{a_where}.oligomeric_count"
            )
            oligo_det = _as_opt_str(
                psa.get("oligomeric_details"), f"{a_where}.oligomeric_details"
            )

        sym_symbol = sym_type = None
        stoich: list[str] = []
        for s_idx, s_raw in enumerate(
            _as_opt_list(asm.get("rcsb_struct_symmetry"), f"{a_where}.symmetry")
        ):
            if s_raw is None:
                continue
            sym = _as_object(s_raw, f"{a_where}.symmetry[{s_idx}]")
            _check_keys(
                sym,
                frozenset(),
                f"{a_where}.symmetry[{s_idx}]",
                allowed=_STRUCT_SYMMETRY_ALLOWED,
            )
            sym_symbol = _as_opt_str(sym.get("symbol"), f"{a_where}.symbol")
            sym_type = _as_opt_str(sym.get("type"), f"{a_where}.type")
            stoich = sorted(
                {
                    _as_str(x, f"{a_where}.stoichiometry[{j}]")
                    for j, x in enumerate(
                        _as_opt_list(sym.get("stoichiometry"), f"{a_where}.stoich")
                    )
                }
            )
            break

        out.append(
            RcsbAssembly(
                assembly_id=assembly_id,
                oligomeric_count=oligo_cnt,
                oligomeric_details=oligo_det,
                polymer_entity_instance_count=poly_cnt,
                nonpolymer_entity_instance_count=nonpoly_cnt,
                symmetry_symbol=sym_symbol,
                symmetry_type=sym_type,
                stoichiometry=tuple(stoich),
                polymer_composition=poly_comp,
            )
        )
    return tuple(out)


def _parse_affinities(raw: object, where: str) -> tuple[RcsbBindingAffinity, ...]:
    out: list[RcsbBindingAffinity] = []
    for idx, af_raw in enumerate(_as_opt_list(raw, where)):
        if af_raw is None:
            continue
        af_where = f"{where}[{idx}]"
        af = _as_object(af_raw, af_where)
        _check_keys(af, frozenset(), af_where, allowed=_AFFINITY_ALLOWED)
        comp_id = _as_opt_str(af.get("comp_id"), f"{af_where}.comp_id")
        aff_type = _as_opt_str(af.get("type"), f"{af_where}.type")
        if comp_id is None or aff_type is None:
            continue
        out.append(
            RcsbBindingAffinity(
                comp_id=comp_id,
                affinity_type=aff_type,
                value=_as_opt_float(af.get("value"), f"{af_where}.value"),
                unit=_as_opt_str(af.get("unit"), f"{af_where}.unit"),
                symbol=_as_opt_str(af.get("symbol"), f"{af_where}.symbol"),
                provenance_code=_as_opt_str(
                    af.get("provenance_code"), f"{af_where}.provenance_code"
                ),
                link=_as_opt_str(af.get("link"), f"{af_where}.link"),
                reference_sequence_identity=_as_opt_int(
                    af.get("reference_sequence_identity"),
                    f"{af_where}.reference_sequence_identity",
                ),
            )
        )
    return tuple(out)


def _parse_citations(
    primary_raw: object, list_raw: object, where: str
) -> tuple[RcsbCitation, ...]:
    seen: dict[str, RcsbCitation] = {}

    def _add(raw_obj: object, *, is_primary: bool, c_where: str) -> None:
        if raw_obj is None:
            return
        cit = _as_object(raw_obj, c_where)
        _check_keys(cit, frozenset(), c_where, allowed=_CITATION_ALLOWED)
        cid = _as_opt_str(cit.get("id"), f"{c_where}.id")
        if cid is None or not cid:
            return
        if cid in seen and seen[cid].is_primary:
            return
        seen[cid] = RcsbCitation(
            citation_id=cid,
            is_primary=is_primary,
            title=_as_opt_str(cit.get("title"), f"{c_where}.title"),
            journal=_as_opt_str(cit.get("rcsb_journal_abbrev"), f"{c_where}.journal"),
            year=_as_opt_int(cit.get("year"), f"{c_where}.year"),
            pmid=_as_opt_int(cit.get("pdbx_database_id_PubMed"), f"{c_where}.pmid"),
            doi=_as_opt_str(cit.get("pdbx_database_id_DOI"), f"{c_where}.doi"),
        )

    _add(primary_raw, is_primary=True, c_where=f"{where}.rcsb_primary_citation")
    for idx, item in enumerate(_as_opt_list(list_raw, f"{where}.citation")):
        _add(item, is_primary=False, c_where=f"{where}.citation[{idx}]")
    return tuple(seen[k] for k in sorted(seen))

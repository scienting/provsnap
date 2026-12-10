# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Strict response readers for the RCSB PDB APIs (ADR 0068, ADR 0093).

Each reader decodes UTF-8 without a byte-order mark, checks JSON nesting depth,
and rejects duplicate object keys and non-JSON numbers (`NaN`, `Infinity`).
Each reader also checks exact object keys so upstream schema drift raises
`ColumnMismatchError` (`record.column_mismatch`, exit 6) with `Origin.UPSTREAM`
instead of silently coercing missing or extra fields to `None`.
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
from provsnap._core.ids import canonical_pdb_id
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
    "RcsbEntry",
    "RcsbLigand",
    "RcsbPolymerEntity",
    "SearchPage",
    "read_graphql_entries",
    "read_holdings_status",
    "read_planned_entries",
    "read_search_page",
]

_UPDATE_ID = re.compile(r"([0-9]{4})_([0-9]{2})", re.ASCII)
_ENTITY_ID = re.compile(r"[0-9A-Za-z._-]{1,64}", re.ASCII)
_COMP_ID = re.compile(r"[0-9A-Za-z._-]{1,64}", re.ASCII)

_HOLDINGS_KEYS = frozenset(
    {
        "rcsb_id",
        "rcsb_repository_holdings_combined",
        "rcsb_repository_holdings_combined_entry_container_identifiers",
    }
)
_HOLDINGS_COMBINED_REQUIRED = frozenset({"status"})
_HOLDINGS_COMBINED_ALLOWED = frozenset(
    {
        "id_code_replaced_by_latest",
        "status",
        "status_code",
    }
)
_HOLDINGS_IDENTIFIERS_KEYS = frozenset({"entry_id", "rcsb_id", "update_id"})

_SEARCH_REQUIRED = frozenset({"query_id", "result_type", "total_count"})
_SEARCH_ALLOWED = _SEARCH_REQUIRED | {"result_set", "return_explain_metadata"}

_GQL_TOP_KEYS = frozenset({"data"})
_GQL_DATA_KEYS = frozenset({"entries"})

_PLAN_ENTRY_KEYS = frozenset({"rcsb_id", "rcsb_accession_info"})
_PLAN_ACCESSION_KEYS = frozenset(
    {"initial_release_date", "major_revision", "minor_revision"}
)

_FULL_ENTRY_KEYS = frozenset(
    {
        "rcsb_id",
        "struct",
        "exptl",
        "rcsb_entry_info",
        "rcsb_accession_info",
        "polymer_entities",
        "nonpolymer_entities",
    }
)
_STRUCT_KEYS = frozenset({"title"})
_EXPTL_KEYS = frozenset({"method"})
_ENTRY_INFO_KEYS = frozenset({"resolution_combined"})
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
_POLYMER_KEYS = frozenset(
    {
        "rcsb_polymer_entity_container_identifiers",
        "rcsb_polymer_entity",
        "entity_poly",
        "rcsb_entity_source_organism",
    }
)
_POLYMER_ID_KEYS = frozenset({"entity_id", "auth_asym_ids", "uniprot_ids"})
_POLYMER_DESC_KEYS = frozenset({"pdbx_description"})
_ENTITY_POLY_KEYS = frozenset(
    {"pdbx_seq_one_letter_code_can", "rcsb_entity_polymer_type"}
)
_ORGANISM_KEYS = frozenset({"ncbi_taxonomy_id"})

_NONPOLYMER_KEYS = frozenset(
    {"rcsb_nonpolymer_entity_container_identifiers", "nonpolymer_comp"}
)
_NONPOLYMER_ID_KEYS = frozenset({"entity_id"})
_NONPOLYMER_COMP_KEYS = frozenset({"chem_comp", "rcsb_chem_comp_descriptor"})
_CHEM_COMP_KEYS = frozenset({"id", "name", "formula"})
_DESCRIPTOR_KEYS = frozenset({"SMILES", "SMILES_stereo", "InChI", "InChIKey"})


@dataclass(frozen=True, slots=True, kw_only=True)
class HoldingsStatus:
    """One response from `/rest/v1/holdings/status/<id>`.

    Attributes:
        pdb_id: Canonical extended PDB ID (`pdb_0000xxxx`).
        status: Upstream holdings status (`CURRENT`, `REMOVED`, `UNRELEASED`, etc.).
        update_id: Weekly update identifier (`YYYY_WW`), e.g. `2026_49`.
    """

    pdb_id: str
    status: str
    update_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchPage:
    """One page from `https://search.rcsb.org/rcsbsearch/v2/query`.

    Attributes:
        total_count: Total matching entries reported by the Search API.
        pdb_ids: Canonical extended PDB IDs returned on this page.
    """

    total_count: int
    pdb_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class PlannedEntry:
    """Minimal entry metadata fetched during `plan`.

    Attributes:
        pdb_id: Canonical extended PDB ID.
        public_day: Initial release date as a `date32` day count.
        major_revision: Major revision integer.
        minor_revision: Minor revision integer.
    """

    pdb_id: str
    public_day: int
    major_revision: int
    minor_revision: int


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbPolymerEntity:
    """One polymer entity of an RCSB PDB entry."""

    entity_id: str
    sequence: str
    polymer_type: str | None
    taxon_ids: tuple[int, ...] | None
    uniprot_accessions: tuple[str, ...]
    chain_ids: tuple[str, ...]
    description: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbLigand:
    """One non-polymer ligand entity of an RCSB PDB entry."""

    entity_id: str
    comp_id: str
    name: str | None
    formula: str | None
    smiles: str | None
    inchi: str | None
    inchikey: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RcsbEntry:
    """One complete RCSB PDB entry from GraphQL."""

    pdb_id: str
    public_day: int
    deposit_date: dt.date | None
    revision_date: dt.date | None
    major_revision: int
    minor_revision: int
    title: str | None
    experimental_methods: tuple[str, ...]
    resolution_angstrom: float | None
    polymer_entities: tuple[RcsbPolymerEntity, ...]
    ligands: tuple[RcsbLigand, ...]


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


def read_holdings_status(data: bytes) -> HoldingsStatus:
    """Parse one `/rest/v1/holdings/status/<id>` response strictly.

    Args:
        data: The decoded UTF-8 JSON response bytes.

    Returns:
        The parsed holdings status and weekly `update_id`.
    """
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
    """Parse one RCSB Search API response strictly.

    Args:
        data: The decoded UTF-8 JSON response bytes.

    Returns:
        The total count and canonical extended PDB IDs on this page.
    """
    where = "the RCSB Search API response"
    with _upstream():
        root = _as_object(_parse_json(data, where), where)
        _check_keys(root, _SEARCH_REQUIRED, where, allowed=_SEARCH_ALLOWED)
        _as_str(root["query_id"], f"{where}.query_id")
        result_type = _as_str(root["result_type"], f"{where}.result_type")
        if result_type != "entry":
            msg = f"{where}.result_type must be entry"
            raise InvalidRecordValueError(msg)
        total = _as_int(root["total_count"], f"{where}.total_count")
        raw_hits = _as_opt_list(root.get("result_set"), f"{where}.result_set")
        pdb_ids = tuple(
            _parse_pdb_id(item, f"{where}.result_set[{index}]")
            for index, item in enumerate(raw_hits)
        )
        return SearchPage(total_count=total, pdb_ids=pdb_ids)


def read_planned_entries(data: bytes) -> tuple[PlannedEntry, ...]:
    """Parse one lightweight GraphQL planning batch strictly.

    Args:
        data: The decoded UTF-8 JSON response bytes.

    Returns:
        The parsed entries present in the batch.
    """
    where = "the RCSB GraphQL planning response"
    with _upstream():
        entries_raw = _graphql_entries_list(data, where)
        parsed: list[PlannedEntry] = []
        for index, raw in enumerate(entries_raw):
            if raw is None:
                continue
            item_where = f"{where}.data.entries[{index}]"
            entry = _as_object(raw, item_where)
            _check_keys(entry, _PLAN_ENTRY_KEYS, item_where)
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
            parsed.append(
                PlannedEntry(
                    pdb_id=pdb_id,
                    public_day=public_day,
                    major_revision=major,
                    minor_revision=minor,
                )
            )
        return tuple(parsed)


def read_graphql_entries(data: bytes) -> tuple[RcsbEntry, ...]:
    """Parse one full GraphQL metadata batch strictly.

    Args:
        data: The decoded UTF-8 JSON response bytes.

    Returns:
        The parsed entries with polymer and non-polymer entities.
    """
    where = "the RCSB GraphQL entries response"
    with _upstream():
        entries_raw = _graphql_entries_list(data, where)
        return tuple(
            _parse_full_entry(raw, f"{where}.data.entries[{index}]")
            for index, raw in enumerate(entries_raw)
            if raw is not None
        )


def _graphql_entries_list(data: bytes, where: str) -> list[object]:
    root = _as_object(_parse_json(data, where), where)
    _check_keys(root, _GQL_TOP_KEYS, where)
    payload = _as_object(root["data"], f"{where}.data")
    _check_keys(payload, _GQL_DATA_KEYS, f"{where}.data")
    return _as_opt_list(payload["entries"], f"{where}.data.entries")


def _parse_full_entry(raw: object, where: str) -> RcsbEntry:
    entry = _as_object(raw, where)
    _check_keys(entry, _FULL_ENTRY_KEYS, where)
    pdb_id = _parse_pdb_id(entry["rcsb_id"], f"{where}.rcsb_id")

    title: str | None = None
    if entry["struct"] is not None:
        struct = _as_object(entry["struct"], f"{where}.struct")
        _check_keys(struct, _STRUCT_KEYS, f"{where}.struct")
        title = _as_opt_str(struct["title"], f"{where}.struct.title")

    methods: set[str] = set()
    for idx, exptl_raw in enumerate(_as_opt_list(entry["exptl"], f"{where}.exptl")):
        exptl = _as_object(exptl_raw, f"{where}.exptl[{idx}]")
        _check_keys(exptl, _EXPTL_KEYS, f"{where}.exptl[{idx}]")
        method = _as_opt_str(exptl["method"], f"{where}.exptl[{idx}].method")
        if method is not None:
            methods.add(method)

    resolution: float | None = None
    if entry["rcsb_entry_info"] is not None:
        info = _as_object(entry["rcsb_entry_info"], f"{where}.rcsb_entry_info")
        _check_keys(info, _ENTRY_INFO_KEYS, f"{where}.rcsb_entry_info")
        res_values: list[float] = []
        for idx, res in enumerate(
            _as_opt_list(
                info["resolution_combined"],
                f"{where}.rcsb_entry_info.resolution_combined",
            )
        ):
            if isinstance(res, bool) or not isinstance(res, (int, float)):
                msg = (
                    f"{where}.rcsb_entry_info.resolution_combined[{idx}] must be"
                    " a finite number"
                )
                raise TypeMismatchError(msg)
            res_values.append(float(res))
        if res_values:
            resolution = min(res_values)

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

    polymers = tuple(
        parsed
        for idx, poly_raw in enumerate(
            _as_opt_list(entry["polymer_entities"], f"{where}.polymer_entities")
        )
        if (parsed := _parse_polymer(poly_raw, f"{where}.polymer_entities[{idx}]"))
        is not None
    )
    ligands = tuple(
        parsed
        for idx, lig_raw in enumerate(
            _as_opt_list(entry["nonpolymer_entities"], f"{where}.nonpolymer_entities")
        )
        if (parsed := _parse_ligand(lig_raw, f"{where}.nonpolymer_entities[{idx}]"))
        is not None
    )
    return RcsbEntry(
        pdb_id=pdb_id,
        public_day=public_day,
        deposit_date=deposit,
        revision_date=revision,
        major_revision=major,
        minor_revision=minor,
        title=title,
        experimental_methods=tuple(sorted(methods)),
        resolution_angstrom=resolution,
        polymer_entities=polymers,
        ligands=ligands,
    )


def _parse_polymer(raw: object, where: str) -> RcsbPolymerEntity | None:
    if raw is None:
        return None
    poly = _as_object(raw, where)
    _check_keys(poly, _POLYMER_KEYS, where)
    ids_obj = _as_object(
        poly["rcsb_polymer_entity_container_identifiers"],
        f"{where}.identifiers",
    )
    _check_keys(ids_obj, _POLYMER_ID_KEYS, f"{where}.identifiers")
    entity_id = _as_str(ids_obj["entity_id"], f"{where}.identifiers.entity_id")
    if _ENTITY_ID.fullmatch(entity_id) is None:
        msg = f"{where}.identifiers.entity_id has an invalid form"
        raise InvalidRecordValueError(msg)
    chain_ids = tuple(
        sorted(
            {
                _as_str(c, f"{where}.identifiers.auth_asym_ids[{i}]")
                for i, c in enumerate(
                    _as_opt_list(
                        ids_obj["auth_asym_ids"], f"{where}.identifiers.auth_asym_ids"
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
                        ids_obj["uniprot_ids"], f"{where}.identifiers.uniprot_ids"
                    )
                )
            }
        )
    )
    description: str | None = None
    if poly["rcsb_polymer_entity"] is not None:
        desc_obj = _as_object(
            poly["rcsb_polymer_entity"], f"{where}.rcsb_polymer_entity"
        )
        _check_keys(desc_obj, _POLYMER_DESC_KEYS, f"{where}.rcsb_polymer_entity")
        description = _as_opt_str(
            desc_obj["pdbx_description"],
            f"{where}.rcsb_polymer_entity.pdbx_description",
        )
    if poly["entity_poly"] is None:
        return None
    ep = _as_object(poly["entity_poly"], f"{where}.entity_poly")
    _check_keys(ep, _ENTITY_POLY_KEYS, f"{where}.entity_poly")
    seq_raw = _as_opt_str(
        ep["pdbx_seq_one_letter_code_can"],
        f"{where}.entity_poly.pdbx_seq_one_letter_code_can",
    )
    if seq_raw is None:
        return None
    sequence = seq_raw.replace("\n", "").replace("\r", "")
    canonical_sequence(sequence)
    polymer_type = _as_opt_str(
        ep["rcsb_entity_polymer_type"],
        f"{where}.entity_poly.rcsb_entity_polymer_type",
    )
    taxa: set[int] = set()
    for idx, org_raw in enumerate(
        _as_opt_list(
            poly["rcsb_entity_source_organism"],
            f"{where}.rcsb_entity_source_organism",
        )
    ):
        if org_raw is None:
            continue
        org = _as_object(org_raw, f"{where}.rcsb_entity_source_organism[{idx}]")
        _check_keys(org, _ORGANISM_KEYS, f"{where}.rcsb_entity_source_organism[{idx}]")
        tax_id = org["ncbi_taxonomy_id"]
        if tax_id is not None:
            taxa.add(
                _as_int(
                    tax_id,
                    f"{where}.rcsb_entity_source_organism[{idx}].ncbi_taxonomy_id",
                    minimum=1,
                )
            )
    return RcsbPolymerEntity(
        entity_id=entity_id,
        sequence=sequence,
        polymer_type=polymer_type,
        taxon_ids=tuple(sorted(taxa)) if taxa else None,
        uniprot_accessions=uniprots,
        chain_ids=chain_ids,
        description=description,
    )


def _parse_ligand(raw: object, where: str) -> RcsbLigand | None:
    if raw is None:
        return None
    lig = _as_object(raw, where)
    _check_keys(lig, _NONPOLYMER_KEYS, where)
    ids_obj = _as_object(
        lig["rcsb_nonpolymer_entity_container_identifiers"],
        f"{where}.identifiers",
    )
    _check_keys(ids_obj, _NONPOLYMER_ID_KEYS, f"{where}.identifiers")
    entity_id = _as_str(ids_obj["entity_id"], f"{where}.identifiers.entity_id")
    if _ENTITY_ID.fullmatch(entity_id) is None:
        msg = f"{where}.identifiers.entity_id has an invalid form"
        raise InvalidRecordValueError(msg)
    if lig["nonpolymer_comp"] is None:
        return None
    comp = _as_object(lig["nonpolymer_comp"], f"{where}.nonpolymer_comp")
    _check_keys(comp, _NONPOLYMER_COMP_KEYS, f"{where}.nonpolymer_comp")
    if comp["chem_comp"] is None:
        return None
    chem = _as_object(comp["chem_comp"], f"{where}.nonpolymer_comp.chem_comp")
    _check_keys(chem, _CHEM_COMP_KEYS, f"{where}.nonpolymer_comp.chem_comp")
    comp_id = _as_str(chem["id"], f"{where}.nonpolymer_comp.chem_comp.id")
    if _COMP_ID.fullmatch(comp_id) is None:
        msg = f"{where}.nonpolymer_comp.chem_comp.id has an invalid form"
        raise InvalidRecordValueError(msg)
    name = _as_opt_str(chem["name"], f"{where}.nonpolymer_comp.chem_comp.name")
    formula = _as_opt_str(chem["formula"], f"{where}.nonpolymer_comp.chem_comp.formula")
    smiles: str | None = None
    inchi: str | None = None
    inchikey: str | None = None
    if comp["rcsb_chem_comp_descriptor"] is not None:
        desc = _as_object(
            comp["rcsb_chem_comp_descriptor"],
            f"{where}.nonpolymer_comp.rcsb_chem_comp_descriptor",
        )
        _check_keys(
            desc,
            _DESCRIPTOR_KEYS,
            f"{where}.nonpolymer_comp.rcsb_chem_comp_descriptor",
        )
        smiles_plain = _as_opt_str(desc["SMILES"], f"{where}.descriptor.SMILES")
        smiles_stereo = _as_opt_str(
            desc["SMILES_stereo"], f"{where}.descriptor.SMILES_stereo"
        )
        smiles = smiles_stereo if smiles_stereo is not None else smiles_plain
        inchi = _as_opt_str(desc["InChI"], f"{where}.descriptor.InChI")
        inchikey = _as_opt_str(desc["InChIKey"], f"{where}.descriptor.InChIKey")
    return RcsbLigand(
        entity_id=entity_id,
        comp_id=comp_id,
        name=name,
        formula=formula,
        smiles=smiles,
        inchi=inchi,
        inchikey=inchikey,
    )

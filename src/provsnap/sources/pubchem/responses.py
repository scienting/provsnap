# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure parsers for PubChem PUG-REST and PUG-View responses (ADR 0095, ADR 0096)."""

import csv
import datetime as dt
import io
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from provsnap._core.canonical import JsonValue, canonical_json
from provsnap._core.errors import DataError, UpstreamError
from provsnap._core.json_text import check_text_depth
from provsnap._core.pubchem import Heading, SourceRow, served

__all__ = [
    "AssaySummary",
    "AssayTarget",
    "BioactivityCompoundLink",
    "BioactivityRow",
    "CompoundRow",
    "HeadingPage",
    "RawAnnotation",
    "decode_windows1252_repair",
    "parse_assay_csv",
    "parse_assay_summaries",
    "parse_compound_dates",
    "parse_compound_pugview",
    "parse_compounds_csv",
    "parse_heading_page",
    "parse_headings_list",
    "parse_listkey",
    "parse_source_table",
]

# Fixed columns of PUG-REST full BioAssay CSV (`BioAssay CSV README`).
_ASSAY_FIXED_COLUMNS: Final = frozenset(
    {
        "PUBCHEM_RESULT_TAG",
        "PUBCHEM_SID",
        "PUBCHEM_CID",
        "PUBCHEM_EXT_DATASOURCE_SMILES",
        "PUBCHEM_ACTIVITY_OUTCOME",
        "PUBCHEM_ACTIVITY_SCORE",
        "PUBCHEM_ACTIVITY_URL",
        "PUBCHEM_ASSAYDATA_COMMENT",
    }
)

# The five byte values undefined in Windows-1252 (map to `U+FFFD` during repair).
_CP1252_UNDEFINED: Final = frozenset({0x81, 0x8D, 0x8F, 0x90, 0x9D})


def decode_windows1252_repair(raw: bytes) -> tuple[str, bool]:
    """Decode UTF-8 bytes strictly, repairing invalid bytes via Windows-1252.

    Valid UTF-8 sequences are preserved unchanged. When strict UTF-8 decoding
    fails (as observed on WHO ATCvet pages in PubChem's `ATC Code` heading),
    each invalid byte is decoded through `cp1252` (falling back to `U+FFFD` for
    the five undefined Windows-1252 byte values), and `repaired` is returned as
    `True` (ADR 0035, ADR 0095).

    Args:
        raw: Raw response bytes.

    Returns:
        A `(text, repaired)` pair.
    """
    try:
        return raw.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    parts: list[str] = []
    pos = 0
    length = len(raw)
    while pos < length:
        try:
            parts.append(raw[pos:].decode("utf-8"))
            break
        except UnicodeDecodeError as err:
            if err.start > 0:
                parts.append(raw[pos : pos + err.start].decode("utf-8"))
            bad_byte = raw[pos + err.start]
            if bad_byte in _CP1252_UNDEFINED:
                parts.append("\ufffd")
            else:
                parts.append(bytes([bad_byte]).decode("cp1252"))
            pos += err.start + 1
    return "".join(parts), True


def _load_json(
    raw: bytes, what: str, *, allow_repair: bool = False
) -> tuple[object, bool]:
    repaired = False
    if allow_repair:
        text, repaired = decode_windows1252_repair(raw)
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            msg = f"PubChem {what} response is not valid UTF-8"
            raise UpstreamError(msg) from None
    try:
        check_text_depth(text)
        parsed = json.loads(text)
    except (DataError, json.JSONDecodeError):
        msg = f"PubChem {what} response is not valid JSON"
        raise UpstreamError(msg) from None
    return parsed, repaired


def _require_mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(type(k) is str for k in value):
        msg = f"PubChem {what} must be a JSON object"
        raise UpstreamError(msg)
    return {str(k): v for k, v in value.items()}


def _require_list(value: object, what: str) -> Sequence[object]:
    if not isinstance(value, list):
        msg = f"PubChem {what} must be a JSON array"
        raise UpstreamError(msg)
    return value


def _opt_str(value: object, what: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        msg = f"PubChem {what} must be a string or null"
        raise UpstreamError(msg)
    return value or None


def _req_str(value: object, what: str) -> str:
    if type(value) is not str or not value:
        msg = f"PubChem {what} must be a non-empty string"
        raise UpstreamError(msg)
    return value


def _req_int(value: object, what: str) -> int:
    if type(value) is not int:
        msg = f"PubChem {what} must be an integer"
        raise UpstreamError(msg)
    return value


def _parse_date_dict(value: object, what: str) -> dt.date | None:
    if value is None:
        return None
    obj = _require_mapping(value, what)
    year = obj.get("Year")
    month = obj.get("Month")
    day = obj.get("Day")
    if type(year) is not int or type(month) is not int or type(day) is not int:
        msg = f"PubChem {what} must hold integer Year, Month, and Day"
        raise UpstreamError(msg)
    try:
        return dt.date(year, month, day)
    except ValueError:
        msg = f"PubChem {what} holds an invalid calendar date"
        raise UpstreamError(msg) from None


def parse_source_table(raw: bytes) -> tuple[SourceRow, ...]:
    """Parse PubChem's `sourcetable/all/CSV` into `SourceRow` entries.

    Args:
        raw: Decoded UTF-8 bytes of `sourcetable/all/CSV`.

    Returns:
        Tuple of `SourceRow(dsn, name)` entries.

    Raises:
        UpstreamError: If the CSV lacks `Source Name` or `DSN` columns.
    """
    text, _ = decode_windows1252_repair(raw)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fieldnames = reader.fieldnames or []
    if "Source Name" not in fieldnames or "DSN" not in fieldnames:
        msg = "PubChem source table CSV lacks required Source Name or DSN columns"
        raise UpstreamError(msg)
    rows: list[SourceRow] = []
    for entry in reader:
        dsn = (entry.get("DSN") or "").strip()
        name = (entry.get("Source Name") or "").strip()
        if not dsn:
            continue
        rows.append(served(SourceRow, {"dsn": dsn, "name": name}, "source row"))
    return tuple(rows)


def parse_headings_list(raw: bytes) -> tuple[Heading, ...]:
    """Parse `/rest/pug/annotations/headings/JSON` into `Heading` entries.

    Args:
        raw: Response body bytes.

    Returns:
        Tuple of `Heading(heading, heading_type)` entries.

    Raises:
        UpstreamError: If the JSON does not match PubChem's headings schema.
    """
    parsed, _ = _load_json(raw, "headings list")
    root = _require_mapping(parsed, "headings list")
    info = _require_mapping(root.get("InformationList"), "InformationList")
    items = _require_list(info.get("Annotation"), "InformationList.Annotation")
    headings: list[Heading] = []
    for item in items:
        obj = _require_mapping(item, "heading entry")
        heading = _req_str(obj.get("Heading"), "Heading")
        heading_type = _req_str(obj.get("Type"), "Type")
        headings.append(
            served(
                Heading,
                {"heading": heading, "heading_type": heading_type},
                "heading",
            )
        )
    return tuple(headings)


@dataclass(frozen=True, slots=True, kw_only=True)
class RawAnnotation:
    """One normalized annotation extracted from PUG-View (heading or compound)."""

    anid: int
    heading: str
    heading_type: str
    source_name: str
    source_id: str | None
    name: str | None
    url: str | None
    value_text: str
    external_table_name: str | None
    is_pointer: bool
    repaired: bool
    cids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class HeadingPage:
    """One parsed page of `/rest/pug_view/annotations/heading/JSON`."""

    page: int
    total_pages: int
    annotations: tuple[RawAnnotation, ...]


_POINTER_KEYS: Final = frozenset({"ExternalTableName", "ExternalTableNumRows"})


def _extract_values(items: Sequence[object], what: str) -> tuple[str, str | None, bool]:
    values: list[JsonValue] = []
    external_table: str | None = None
    all_pointer = True
    for item in items:
        obj = _require_mapping(item, what)
        val = obj.get("Value")
        if val is None:
            continue
        val_map = _require_mapping(val, f"{what}.Value")
        keys = set(val_map.keys())
        ext = val_map.get("ExternalTableName")
        if type(ext) is str and ext and external_table is None:
            external_table = ext
        if "ExternalTableName" not in keys or not (keys <= _POINTER_KEYS):
            all_pointer = False
        values.append(_as_json_value(val_map))
    if not values:
        all_pointer = False
    try:
        value_text = canonical_json(values).decode("utf-8")
    except DataError:
        msg = f"PubChem {what} holds a value outside canonical JSON"
        raise UpstreamError(msg) from None
    return value_text, external_table, all_pointer


def _as_json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            msg = "PubChem served a non-finite floating-point value"
            raise UpstreamError(msg)
        return value
    if isinstance(value, list):
        return [_as_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _as_json_value(val) for key, val in value.items()}
    msg = f"PubChem served an unexpected JSON value of type {type(value).__name__}"
    raise UpstreamError(msg)


def parse_heading_page(raw: bytes, *, heading: str, heading_type: str) -> HeadingPage:
    """Parse one page of PUG-View `/rest/pug_view/annotations/heading/JSON`.

    Enforces positive `Page`/`TotalPages` and strictly ascending `ANID` values
    within the page (ADR 0035).

    Args:
        raw: Response body bytes.
        heading: Requested heading string.
        heading_type: Requested heading type (such as `"Compound"`).

    Returns:
        The parsed `HeadingPage`.

    Raises:
        UpstreamError: If the payload structure is invalid or `ANID` values
            are not strictly ascending.
    """
    parsed, page_repaired = _load_json(raw, "heading page", allow_repair=True)
    root = _require_mapping(parsed, "heading page")
    container = _require_mapping(root.get("Annotations"), "Annotations")
    page = _req_int(container.get("Page"), "Annotations.Page")
    total_pages = _req_int(container.get("TotalPages"), "Annotations.TotalPages")
    if page < 1 or total_pages < 1 or page > total_pages:
        msg = (
            f"PubChem heading page reports invalid pagination:"
            f" page {page} of {total_pages}"
        )
        raise UpstreamError(msg)
    raw_items = container.get("Annotation", [])
    items = _require_list(raw_items, "Annotations.Annotation")
    annotations: list[RawAnnotation] = []
    prev_anid: int | None = None
    for item in items:
        obj = _require_mapping(item, "annotation")
        anid = _req_int(obj.get("ANID"), "annotation.ANID")
        if anid < 0:
            msg = "PubChem annotation ANID must be non-negative"
            raise UpstreamError(msg)
        if prev_anid is not None and anid <= prev_anid:
            msg = (
                f"PubChem heading page ANIDs are not strictly ascending:"
                f" {anid} after {prev_anid}"
            )
            raise UpstreamError(msg)
        prev_anid = anid
        source_name = obj.get("SourceName")
        if type(source_name) is not str:
            msg = "PubChem annotation SourceName must be a string"
            raise UpstreamError(msg)
        data_items = _require_list(obj.get("Data", []), "annotation.Data")
        value_text, external_table, is_pointer = _extract_values(
            data_items, "annotation.Data"
        )
        linked = obj.get("LinkedRecords")
        cids: list[str] = []
        if linked is not None:
            linked_map = _require_mapping(linked, "annotation.LinkedRecords")
            raw_cids = linked_map.get("CID", [])
            if raw_cids is not None:
                for raw_cid in _require_list(raw_cids, "LinkedRecords.CID"):
                    if type(raw_cid) is not int or raw_cid < 1:
                        msg = "PubChem LinkedRecords.CID holds a non-positive value"
                        raise UpstreamError(msg)
                    cids.append(str(raw_cid))
        annotations.append(
            RawAnnotation(
                anid=anid,
                heading=heading,
                heading_type=heading_type,
                source_name=source_name,
                source_id=_opt_str(obj.get("SourceID"), "annotation.SourceID"),
                name=_opt_str(obj.get("Name"), "annotation.Name"),
                url=_opt_str(obj.get("URL"), "annotation.URL"),
                value_text=value_text,
                external_table_name=external_table,
                is_pointer=is_pointer,
                repaired=page_repaired,
                cids=tuple(sorted(set(cids))),
            )
        )
    return HeadingPage(
        page=page, total_pages=total_pages, annotations=tuple(annotations)
    )


def _collect_pugview_sections(
    sections: Sequence[object],
    refs_by_num: Mapping[int, Mapping[str, object]],
    grouped: dict[
        tuple[int, str], tuple[Mapping[str, object], list[Mapping[str, object]]]
    ],
) -> None:
    for sec_item in sections:
        sec = _require_mapping(sec_item, "Section")
        sub = sec.get("Section")
        if isinstance(sub, list) and sub:
            _collect_pugview_sections(sub, refs_by_num, grouped)
        toc = sec.get("TOCHeading")
        infos = sec.get("Information")
        if not isinstance(infos, list) or type(toc) is not str or not toc:
            continue
        _group_section_info(toc, infos, refs_by_num, grouped)


def _group_section_info(
    toc: str,
    infos: Sequence[object],
    refs_by_num: Mapping[int, Mapping[str, object]],
    grouped: dict[
        tuple[int, str], tuple[Mapping[str, object], list[Mapping[str, object]]]
    ],
) -> None:
    for info_item in infos:
        info = _require_mapping(info_item, "Section.Information")
        ref_num = info.get("ReferenceNumber")
        if type(ref_num) is not int or ref_num not in refs_by_num:
            continue
        ref = refs_by_num[ref_num]
        anid = ref.get("ANID")
        if type(anid) is not int or anid < 0:
            continue
        key = (anid, toc)
        if key not in grouped:
            grouped[key] = (ref, [])
        grouped[key][1].append(info)


def parse_compound_pugview(raw: bytes, *, cid: str) -> tuple[RawAnnotation, ...]:
    """Parse a per-compound PUG-View JSON record into `RawAnnotation` objects.

    Produces the same normalized annotation fields as `parse_heading_page` so
    per-compound and per-heading fetch paths yield identical `pubchem.annotations`
    record hashes (ADR 0035).

    Args:
        raw: Response body bytes of `/rest/pug_view/data/compound/<cid>/JSON`.
        cid: Canonical CID string of the compound.

    Returns:
        Tuple of `RawAnnotation` objects linked to `(cid,)`.

    Raises:
        UpstreamError: If the PUG-View record structure is invalid.
    """
    parsed, page_repaired = _load_json(raw, "compound PUG-View", allow_repair=True)
    root = _require_mapping(parsed, "compound PUG-View")
    record = _require_mapping(root.get("Record"), "Record")
    refs_by_num: dict[int, Mapping[str, object]] = {}
    for ref_item in _require_list(record.get("Reference", []), "Record.Reference"):
        ref = _require_mapping(ref_item, "Reference")
        ref_num = ref.get("ReferenceNumber")
        if type(ref_num) is int:
            refs_by_num[ref_num] = ref

    grouped: dict[
        tuple[int, str], tuple[Mapping[str, object], list[Mapping[str, object]]]
    ] = {}
    _collect_pugview_sections(
        _require_list(record.get("Section", []), "Record.Section"),
        refs_by_num,
        grouped,
    )
    annotations: list[RawAnnotation] = []
    for (anid, toc), (ref, infos) in sorted(grouped.items()):
        source_name = ref.get("SourceName")
        if type(source_name) is not str:
            continue
        value_text, external_table, is_pointer = _extract_values(
            infos, "Section.Information"
        )
        annotations.append(
            RawAnnotation(
                anid=anid,
                heading=toc,
                heading_type="Compound",
                source_name=source_name,
                source_id=_opt_str(ref.get("SourceID"), "Reference.SourceID"),
                name=_opt_str(ref.get("Name"), "Reference.Name"),
                url=_opt_str(ref.get("URL"), "Reference.URL"),
                value_text=value_text,
                external_table_name=external_table,
                is_pointer=is_pointer,
                repaired=page_repaired,
                cids=(cid,),
            )
        )
    return tuple(annotations)


@dataclass(frozen=True, slots=True, kw_only=True)
class CompoundRow:
    """One parsed compound from PUG-REST `/compound/cid/property/.../CSV`."""

    cid: str
    molecular_formula: str | None
    molecular_weight: str | None
    smiles: str | None
    connectivity_smiles: str | None
    inchi: str | None
    inchikey: str | None
    exact_mass: str | None
    xlogp: float | None
    tpsa: float | None
    complexity: float | None
    charge: int | None
    h_bond_donor_count: int | None
    h_bond_acceptor_count: int | None
    rotatable_bond_count: int | None
    heavy_atom_count: int | None
    iupac_name: str | None = None
    monoisotopic_mass: str | None = None
    isotope_atom_count: int | None = None
    defined_atom_stereo_count: int | None = None
    undefined_atom_stereo_count: int | None = None
    defined_bond_stereo_count: int | None = None
    undefined_bond_stereo_count: int | None = None
    covalent_unit_count: int | None = None
    fingerprint_2d: str | None = None


def _opt_csv_str(row: Mapping[str, str | None], col: str) -> str | None:
    value = row.get(col)
    if value is None or value == "":
        return None
    return value


def _opt_csv_float(row: Mapping[str, str | None], col: str) -> float | None:
    value = _opt_csv_str(row, col)
    if value is None:
        return None
    try:
        parsed = float(value)
    except ValueError:
        msg = f"PubChem CSV column {col} holds a non-numeric float value"
        raise UpstreamError(msg) from None
    if not math.isfinite(parsed):
        msg = f"PubChem CSV column {col} holds a non-finite float value"
        raise UpstreamError(msg)
    return parsed


def _opt_csv_int(row: Mapping[str, str | None], col: str) -> int | None:
    value = _opt_csv_str(row, col)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        msg = f"PubChem CSV column {col} holds a non-integer value"
        raise UpstreamError(msg) from None


def parse_compounds_csv(raw: bytes) -> dict[str, CompoundRow]:
    """Parse PUG-REST `/compound/cid/property/.../CSV` into `CompoundRow` items.

    Reading CSV instead of JSON preserves exact fractional `Complexity` values
    (ADR 0035) and verbatim `MolecularWeight`/`ExactMass` strings.

    Args:
        raw: Response body bytes.

    Returns:
        Mapping from canonical CID string to `CompoundRow`.

    Raises:
        UpstreamError: If required columns are missing or numeric cells fail
            parsing.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        msg = "PubChem compounds CSV is not valid UTF-8"
        raise UpstreamError(msg) from None
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fieldnames = reader.fieldnames or []
    if "CID" not in fieldnames:
        msg = "PubChem compounds CSV lacks required CID column"
        raise UpstreamError(msg)
    rows: dict[str, CompoundRow] = {}
    for entry in reader:
        raw_cid = _opt_csv_str(entry, "CID")
        if raw_cid is None or not raw_cid.isdigit() or raw_cid.startswith("0"):
            msg = "PubChem compounds CSV holds an invalid CID"
            raise UpstreamError(msg)
        # Skip bare rows that carry no chemical structure or properties.
        formula = _opt_csv_str(entry, "MolecularFormula")
        smiles = _opt_csv_str(entry, "SMILES") or _opt_csv_str(entry, "IsomericSMILES")
        conn_smiles = _opt_csv_str(entry, "ConnectivitySMILES") or _opt_csv_str(
            entry, "CanonicalSMILES"
        )
        inchi = _opt_csv_str(entry, "InChI")
        inchikey = _opt_csv_str(entry, "InChIKey")
        if all(x is None for x in (formula, smiles, conn_smiles, inchi, inchikey)):
            continue
        rows[raw_cid] = CompoundRow(
            cid=raw_cid,
            molecular_formula=formula,
            molecular_weight=_opt_csv_str(entry, "MolecularWeight"),
            smiles=smiles,
            connectivity_smiles=conn_smiles,
            inchi=inchi,
            inchikey=inchikey,
            exact_mass=_opt_csv_str(entry, "ExactMass"),
            xlogp=_opt_csv_float(entry, "XLogP"),
            tpsa=_opt_csv_float(entry, "TPSA"),
            complexity=_opt_csv_float(entry, "Complexity"),
            charge=_opt_csv_int(entry, "Charge"),
            h_bond_donor_count=_opt_csv_int(entry, "HBondDonorCount"),
            h_bond_acceptor_count=_opt_csv_int(entry, "HBondAcceptorCount"),
            rotatable_bond_count=_opt_csv_int(entry, "RotatableBondCount"),
            heavy_atom_count=_opt_csv_int(entry, "HeavyAtomCount"),
            iupac_name=_opt_csv_str(entry, "IUPACName"),
            monoisotopic_mass=_opt_csv_str(entry, "MonoisotopicMass"),
            isotope_atom_count=_opt_csv_int(entry, "IsotopeAtomCount"),
            defined_atom_stereo_count=_opt_csv_int(entry, "DefinedAtomStereoCount"),
            undefined_atom_stereo_count=_opt_csv_int(entry, "UndefinedAtomStereoCount"),
            defined_bond_stereo_count=_opt_csv_int(entry, "DefinedBondStereoCount"),
            undefined_bond_stereo_count=_opt_csv_int(entry, "UndefinedBondStereoCount"),
            covalent_unit_count=_opt_csv_int(entry, "CovalentUnitCount"),
            fingerprint_2d=_opt_csv_str(entry, "Fingerprint2D"),
        )
    return rows


def parse_compound_dates(raw: bytes) -> dict[str, dt.date | None]:
    """Parse PUG-REST `/compound/cid/dates/JSON` into `{cid: CreationDate | None}`.

    Args:
        raw: Response body bytes.

    Returns:
        Mapping from canonical CID string to its `CreationDate` (or `None` when
        absent, such as for a nonexistent or undated CID).

    Raises:
        UpstreamError: If the payload structure is invalid.
    """
    parsed, _ = _load_json(raw, "compound dates")
    root = _require_mapping(parsed, "compound dates")
    info_list = _require_mapping(root.get("InformationList"), "InformationList")
    items = _require_list(info_list.get("Information"), "InformationList.Information")
    dates_by_cid: dict[str, dt.date | None] = {}
    for item in items:
        obj = _require_mapping(item, "compound date entry")
        cid = _req_int(obj.get("CID"), "CID")
        if cid < 1:
            msg = "PubChem compound dates holds a non-positive CID"
            raise UpstreamError(msg)
        dates_by_cid[str(cid)] = _parse_date_dict(
            obj.get("CreationDate"), "CreationDate"
        )
    return dates_by_cid


@dataclass(frozen=True, slots=True, kw_only=True)
class AssayTarget:
    """One biological target listed on an assay summary."""

    accession: str
    name: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AssaySummary:
    """Metadata and version pin from `/rest/pug/assay/aid/.../summary/JSON`."""

    aid: str
    source_name: str
    name: str | None
    method: str | None
    version: int | None
    revision: int | None
    sid_count: int
    last_data_change: dt.date | None
    targets: tuple[AssayTarget, ...]
    source_id: str | None = None
    description: str | None = None
    protocol: str | None = None
    comment: str | None = None
    has_score: bool | None = None
    number_of_tids: int | None = None
    cid_count: int | None = None
    active_cid_count: int | None = None


def _opt_text_block(value: object, what: str) -> str | None:
    if value is None:
        return None
    if type(value) is str:
        text = value.strip()
        return text or None
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if type(item) is not str:
                msg = f"PubChem {what} entries must be strings"
                raise UpstreamError(msg)
            parts.append(item)
        joined = "\n".join(parts).strip()
        return joined or None
    msg = f"PubChem {what} must be a string or list of strings"
    raise UpstreamError(msg)


def _opt_nonneg_int(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def parse_assay_summaries(raw: bytes) -> dict[str, AssaySummary]:
    """Parse PUG-REST `/assay/aid/<batch>/summary/JSON`.

    Args:
        raw: Response body bytes.

    Returns:
        Mapping from canonical AID string to `AssaySummary`.

    Raises:
        UpstreamError: If the payload does not match PubChem's summary schema.
    """
    parsed, _ = _load_json(raw, "assay summaries")
    root = _require_mapping(parsed, "assay summaries")
    container = _require_mapping(root.get("AssaySummaries"), "AssaySummaries")
    items = _require_list(container.get("AssaySummary"), "AssaySummaries.AssaySummary")
    summaries: dict[str, AssaySummary] = {}
    for item in items:
        obj = _require_mapping(item, "assay summary")
        aid = _req_int(obj.get("AID"), "AssaySummary.AID")
        if aid < 1:
            msg = "PubChem assay summary holds a non-positive AID"
            raise UpstreamError(msg)
        source_name = obj.get("SourceName")
        if type(source_name) is not str:
            msg = "PubChem assay summary SourceName must be a string"
            raise UpstreamError(msg)
        version_val = obj.get("Version")
        revision_val = obj.get("Revision")
        version = version_val if type(version_val) is int else None
        revision = revision_val if type(revision_val) is int else None
        sid_count_val = obj.get("SIDCountAll", 0)
        sid_count = (
            sid_count_val if type(sid_count_val) is int and sid_count_val >= 0 else 0
        )
        has_score_val = obj.get("HasScore")
        has_score = has_score_val if type(has_score_val) is bool else None
        raw_targets = obj.get("Target", [])
        targets: list[AssayTarget] = []
        seen_accessions: set[str] = set()
        if isinstance(raw_targets, list):
            for t_item in raw_targets:
                t_obj = _require_mapping(t_item, "AssaySummary.Target")
                acc = t_obj.get("Accession")
                if type(acc) is str and acc and acc not in seen_accessions:
                    seen_accessions.add(acc)
                    targets.append(
                        AssayTarget(
                            accession=acc,
                            name=_opt_str(t_obj.get("Name"), "Target.Name"),
                        )
                    )
        summaries[str(aid)] = AssaySummary(
            aid=str(aid),
            source_name=source_name,
            name=_opt_str(obj.get("Name"), "AssaySummary.Name"),
            method=_opt_str(obj.get("Method"), "AssaySummary.Method"),
            version=version,
            revision=revision,
            sid_count=sid_count,
            last_data_change=_parse_date_dict(
                obj.get("LastDataChange"), "AssaySummary.LastDataChange"
            ),
            targets=tuple(targets),
            source_id=_opt_str(obj.get("SourceID"), "AssaySummary.SourceID"),
            description=_opt_text_block(
                obj.get("Description"), "AssaySummary.Description"
            ),
            protocol=_opt_text_block(obj.get("Protocol"), "AssaySummary.Protocol"),
            comment=_opt_text_block(obj.get("Comment"), "AssaySummary.Comment"),
            has_score=has_score,
            number_of_tids=_opt_nonneg_int(obj.get("NumberOfTIDs")),
            cid_count=_opt_nonneg_int(obj.get("CIDCountAll")),
            active_cid_count=_opt_nonneg_int(obj.get("CIDCountActive")),
        )
    return summaries


def parse_listkey(raw: bytes) -> str:
    """Parse a PUG-REST `ListKey` response for paging large BioAssays.

    Args:
        raw: Response body bytes from `.../sids/JSON?list_return=listkey`.

    Returns:
        A nonempty `ListKey` string.

    Raises:
        UpstreamError: If `ListKey` is missing or invalid.
    """
    parsed, _ = _load_json(raw, "listkey")
    root = _require_mapping(parsed, "listkey")
    ident = root.get("IdentifierList")
    if isinstance(ident, Mapping):
        key = ident.get("ListKey")
        if type(key) is str and key:
            return key
    key_top = root.get("ListKey")
    if type(key_top) is str and key_top:
        return key_top
    msg = "PubChem listkey response lacks IdentifierList.ListKey"
    raise UpstreamError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class BioactivityRow:
    """One deposited BioAssay result row from versioned full CSV."""

    aid: str
    version: int
    revision: int
    result_tag: int
    sid: str
    activity_outcome: str | None
    activity_score: int | None
    comment: str | None
    result_values: str
    depositor_smiles: str | None = None
    activity_url: str | None = None
    result_metadata: str = "{}"


@dataclass(frozen=True, slots=True, kw_only=True)
class BioactivityCompoundLink:
    """One substance-to-compound link from a BioAssay result row."""

    aid: str
    version: int
    revision: int
    result_tag: int
    sid: str
    cid: str


_RESULT_METADATA_KEYS: Final[Mapping[str, str]] = {
    "RESULT_TYPE": "type",
    "RESULT_DESCR": "descr",
    "RESULT_UNIT": "unit",
    "RESULT_IS_ACTIVE_CONCENTRATION": "is_active_concentration",
    "RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER": "is_active_concentration_qualifier",
}


def _record_result_metadata(
    tag_raw: str,
    entry: Mapping[str, str | None],
    result_columns: Sequence[str],
    meta_by_col: dict[str, dict[str, JsonValue]],
) -> None:
    meta_key = _RESULT_METADATA_KEYS.get(tag_raw)
    if meta_key is None:
        return
    for col in result_columns:
        val = entry.get(col)
        if val is not None and val != "":
            meta_by_col.setdefault(col, {})[meta_key] = val


def _parse_assay_row(  # noqa: PLR0913 - assay row parameters
    entry: Mapping[str, str | None],
    result_columns: Sequence[str],
    *,
    aid: str,
    version: int,
    revision: int,
    result_metadata: str,
) -> tuple[BioactivityRow, BioactivityCompoundLink | None] | None:
    tag_raw = (entry.get("PUBCHEM_RESULT_TAG") or "").strip()
    if not tag_raw or tag_raw.startswith("RESULT_"):
        return None
    if not tag_raw.isdigit() or tag_raw == "0":
        msg = f"PubChem BioAssay CSV holds an invalid PUBCHEM_RESULT_TAG: {tag_raw!r}"
        raise UpstreamError(msg)
    result_tag = int(tag_raw)
    sid_raw = (entry.get("PUBCHEM_SID") or "").strip()
    if not sid_raw or not sid_raw.isdigit() or sid_raw.startswith("0"):
        msg = "PubChem BioAssay CSV holds an invalid PUBCHEM_SID"
        raise UpstreamError(msg)
    score = _opt_csv_int(entry, "PUBCHEM_ACTIVITY_SCORE")
    result_map: dict[str, JsonValue] = {
        col: val
        for col in result_columns
        if (val := entry.get(col)) is not None and val != ""
    }
    row = BioactivityRow(
        aid=aid,
        version=version,
        revision=revision,
        result_tag=result_tag,
        sid=sid_raw,
        activity_outcome=_opt_csv_str(entry, "PUBCHEM_ACTIVITY_OUTCOME"),
        activity_score=score,
        comment=_opt_csv_str(entry, "PUBCHEM_ASSAYDATA_COMMENT"),
        result_values=canonical_json(result_map).decode("utf-8"),
        depositor_smiles=_opt_csv_str(entry, "PUBCHEM_EXT_DATASOURCE_SMILES"),
        activity_url=_opt_csv_str(entry, "PUBCHEM_ACTIVITY_URL"),
        result_metadata=result_metadata,
    )
    cid_raw = (entry.get("PUBCHEM_CID") or "").strip()
    link = (
        BioactivityCompoundLink(
            aid=aid,
            version=version,
            revision=revision,
            result_tag=result_tag,
            sid=sid_raw,
            cid=cid_raw,
        )
        if cid_raw and cid_raw.isdigit() and not cid_raw.startswith("0")
        else None
    )
    return row, link


def parse_assay_csv(
    raw: bytes, *, aid: str, version: int, revision: int
) -> tuple[tuple[BioactivityRow, ...], tuple[BioactivityCompoundLink, ...]]:
    """Parse a version-pinned PUG-REST full BioAssay CSV page.

    Captures `RESULT_*` metadata header rows (`RESULT_TYPE`, `RESULT_UNIT`,
    `RESULT_DESCR`, `RESULT_IS_ACTIVE_CONCENTRATION`, and
    `RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER`) as canonical JSON in
    `result_metadata`, and preserves every nonempty depositor result column
    verbatim as canonical JSON in `result_values`.

    Args:
        raw: Response body bytes.
        aid: Canonical AID string.
        version: Pinned assay version.
        revision: Pinned assay revision.

    Returns:
        `(bioactivity_rows, compound_links)`.

    Raises:
        UpstreamError: If required columns are missing or a data row holds an
            invalid `PUBCHEM_RESULT_TAG` or `PUBCHEM_SID`.
    """
    text, _ = decode_windows1252_repair(raw)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fieldnames = reader.fieldnames or []
    if "PUBCHEM_RESULT_TAG" not in fieldnames or "PUBCHEM_SID" not in fieldnames:
        msg = "PubChem BioAssay CSV lacks required PUBCHEM_RESULT_TAG or PUBCHEM_SID"
        raise UpstreamError(msg)
    result_columns = [col for col in fieldnames if col not in _ASSAY_FIXED_COLUMNS]
    meta_by_col: dict[str, dict[str, JsonValue]] = {}
    data_entries: list[Mapping[str, str | None]] = []
    for entry in reader:
        tag_raw = (entry.get("PUBCHEM_RESULT_TAG") or "").strip()
        if not tag_raw:
            continue
        if tag_raw.startswith("RESULT_"):
            _record_result_metadata(tag_raw, entry, result_columns, meta_by_col)
            continue
        data_entries.append(entry)
    meta_json_obj: dict[str, JsonValue] = {
        col: meta_by_col[col] for col in sorted(meta_by_col)
    }
    result_metadata = canonical_json(meta_json_obj).decode("utf-8")
    rows: list[BioactivityRow] = []
    links: list[BioactivityCompoundLink] = []
    for entry in data_entries:
        parsed = _parse_assay_row(
            entry,
            result_columns,
            aid=aid,
            version=version,
            revision=revision,
            result_metadata=result_metadata,
        )
        if parsed is None:  # pragma: no cover - filtered above
            continue
        row, link = parsed
        rows.append(row)
        if link is not None:
            links.append(link)
    return tuple(rows), tuple(links)

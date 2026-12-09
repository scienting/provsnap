# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure deterministic PubChem annotation parsers, compound merge, and ChEMBL dedup.

Implements the PubChem derivation transforms of ADR 0004, ADR 0027, ADR 0035,
and ADR 0057:

- `parse_annotation_value`: parses raw text from drug-design headings
  (`Solubility`, `LogP`, `Dissociation Constants`, `Caco2 Permeability`, and
  `Toxicity` / `Toxicity Summary` / `Acute Effects`) into structured numeric
  `value`, `unit`, `relation`, `temperature_c`, and `parser_rule` fields while
  leaving parent raw text untouched.
- `merge_annotations_by_compound`: joins `pubchem.annotations` and
  `pubchem.annotation_compound_links` by compound CID and base heading,
  preferring `(Complete)` HSDB variants when both plain and complete records
  exist (ADR 0035) and assigning `LicenseRef-provsnap-conflict` when merged
  records carry distinct licenses (ADR 0030).
- `flag_chembl_duplicates`: flags `pubchem.bioactivities` rows deposited by
  ChEMBL or overlapping a ChEMBL AID set (ADR 0057).

This module lives in the pure core: it uses only ASCII regexes and explicit
ASCII case-folding tables so results are identical across Python releases.
"""

import json
import math
import re
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

from provsnap._core.licensing import CONFLICT

__all__ = [
    "CHEMBL_PUBCHEM_DEDUP_TRANSFORM",
    "PUBCHEM_MERGE_COMPOUNDS_TRANSFORM",
    "PUBCHEM_PARSE_ANNOTATIONS_TRANSFORM",
    "ParsedAnnotationValue",
    "flag_chembl_duplicates",
    "merge_annotations_by_compound",
    "parse_annotation_value",
]

PUBCHEM_PARSE_ANNOTATIONS_TRANSFORM: Final = "provsnap.pubchem_parse_annotations"
PUBCHEM_MERGE_COMPOUNDS_TRANSFORM: Final = "provsnap.pubchem_merge_compounds"
CHEMBL_PUBCHEM_DEDUP_TRANSFORM: Final = "provsnap.chembl_pubchem_dedup"

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_ASCII_WS: Final = " \t\r\n"
_COMPLETE_SUFFIX: Final = " (Complete)"

# Regexes strictly use `re.ASCII` per the Unicode-table guard.
_NUM = r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
_REL = r"(<=|>=|<|>|~|=)?"

_TEMP_RE = re.compile(
    r"(?:at\s+)?" + _NUM + r"\s*(?:deg\.?\s*C|\u00b0\s*C|C\b)",
    re.ASCII,
)

_SOLUBILITY_UNIT_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*(mg/mL|mg/L|g/100\s*mL|g/L|ug/mL|mol/L|mM|uM|nM|M|ppm|logS)\b",
    re.ASCII,
)

_LOGP_RE = re.compile(
    r"(?:log\s*(?:k?ow|p)\s*[:=]?\s*|xlogp3?\s*[:=]?\s*)?" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)

_PKA_RE = re.compile(
    r"(?:pka[0-9]?\s*[:=]?\s*)?" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)

_CACO2_SCI_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*(?:x|\*)\s*10\^?([+-]?[0-9]+)\s*(cm/s|nm/s)\b",
    re.ASCII | re.IGNORECASE,
)

_CACO2_PLAIN_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*(cm/s|nm/s)\b",
    re.ASCII | re.IGNORECASE,
)

_TOX_RE = re.compile(
    r"\b(LD50|LC50|EC50|IC50|TD50)\b[^0-9<>~=+-]{0,40}"
    + _REL
    + r"\s*"
    + _NUM
    + r"\s*(mg/kg|g/kg|ug/kg|mg/L|g/L|ppm|uM|nM)\b",
    re.ASCII | re.IGNORECASE,
)

_TOXICITY_HEADINGS: Final = frozenset(
    {"Toxicity", "Toxicity Summary", "Acute Effects", "Non-Human Toxicity Values"}
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedAnnotationValue:
    """Structured measurement parsed from a PubChem annotation's raw text."""

    value: float | None
    unit: str | None
    relation: str | None
    temperature_c: float | None
    parser_rule: str


def _parse_ascii_float(text: str) -> float | None:
    if not text.isascii():
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _extract_temperature(text: str) -> float | None:
    match = _TEMP_RE.search(text)
    if match is None:
        return None
    return _parse_ascii_float(match.group(1))


def parse_annotation_value(heading: str, value_text: str) -> ParsedAnnotationValue:
    """Parse one PubChem annotation's raw text for a drug-design heading.

    Args:
        heading: Exact heading string (plain or `(Complete)`).
        value_text: Raw annotation text from `pubchem.annotations.value_text`.

    Returns:
        `ParsedAnnotationValue` with parsed numeric value, unit, relation,
        optional temperature in Celsius, and the rule name that matched (or
        `"unparsed"`).
    """
    base = heading.removesuffix(_COMPLETE_SUFFIX)
    cleaned = value_text.strip(_ASCII_WS)
    if not cleaned:
        return ParsedAnnotationValue(
            value=None,
            unit=None,
            relation=None,
            temperature_c=None,
            parser_rule="unparsed",
        )
    temp = _extract_temperature(cleaned)
    parsers = {
        "Solubility": _parse_solubility,
        "LogP": _parse_logp,
        "Dissociation Constants": _parse_pka,
        "Caco2 Permeability": _parse_caco2,
    }
    parser = parsers.get(base)
    if parser is None and base in _TOXICITY_HEADINGS:
        parser = _parse_toxicity
    if parser is not None:
        return parser(cleaned, temp)
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=None,
        parser_rule="unparsed",
    )


def _parse_solubility(text: str, temp: float | None) -> ParsedAnnotationValue:
    match = _SOLUBILITY_UNIT_RE.search(text)
    if match is not None:
        val = _parse_ascii_float(match.group(2))
        if val is not None:
            unit = " ".join(match.group(3).split(" "))
            return ParsedAnnotationValue(
                value=val,
                unit=unit,
                relation=match.group(1) or "=",
                temperature_c=temp,
                parser_rule="solubility.numeric_unit",
            )
    lowered = text.translate(_ASCII_LOWER)
    if "insoluble" in lowered:
        return ParsedAnnotationValue(
            value=0.0,
            unit="qualitative",
            relation="=",
            temperature_c=temp,
            parser_rule="solubility.qualitative_insoluble",
        )
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
    )


def _parse_logp(text: str, temp: float | None) -> ParsedAnnotationValue:
    match = _LOGP_RE.search(text)
    if match is not None:
        val = _parse_ascii_float(match.group(2))
        if val is not None:
            return ParsedAnnotationValue(
                value=val,
                unit="log10_partition_ratio",
                relation=match.group(1) or "=",
                temperature_c=temp,
                parser_rule="logp.numeric",
            )
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
    )


def _parse_pka(text: str, temp: float | None) -> ParsedAnnotationValue:
    match = _PKA_RE.search(text)
    if match is not None:
        val = _parse_ascii_float(match.group(2))
        if val is not None:
            return ParsedAnnotationValue(
                value=val,
                unit="pKa",
                relation=match.group(1) or "=",
                temperature_c=temp,
                parser_rule="pka.numeric",
            )
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
    )


def _parse_caco2(text: str, temp: float | None) -> ParsedAnnotationValue:
    sci = _CACO2_SCI_RE.search(text)
    if sci is not None:
        mantissa = _parse_ascii_float(sci.group(2))
        exp_str = sci.group(3)
        if mantissa is not None and exp_str.isascii():
            try:
                exponent = int(exp_str)
            except ValueError:
                exponent = 0
            combined = mantissa * (10.0**exponent)
            if math.isfinite(combined):
                return ParsedAnnotationValue(
                    value=combined,
                    unit=sci.group(4).translate(_ASCII_LOWER),
                    relation=sci.group(1) or "=",
                    temperature_c=temp,
                    parser_rule="caco2.scientific",
                )
    plain = _CACO2_PLAIN_RE.search(text)
    if plain is not None:
        val = _parse_ascii_float(plain.group(2))
        if val is not None:
            return ParsedAnnotationValue(
                value=val,
                unit=plain.group(3).translate(_ASCII_LOWER),
                relation=plain.group(1) or "=",
                temperature_c=temp,
                parser_rule="caco2.numeric_unit",
            )
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
    )


def _parse_toxicity(text: str, temp: float | None) -> ParsedAnnotationValue:
    match = _TOX_RE.search(text)
    if match is not None:
        val = _parse_ascii_float(match.group(3))
        if val is not None:
            endpoint = match.group(1).translate(_ASCII_LOWER)
            return ParsedAnnotationValue(
                value=val,
                unit=match.group(4),
                relation=match.group(2) or "=",
                temperature_c=temp,
                parser_rule=f"toxicity.{endpoint}",
            )
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
    )


def merge_annotations_by_compound(
    annotations: Sequence[Mapping[str, object]],
    links: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Merge `pubchem.annotations` by CID and base heading (ADR 0035, ADR 0027).

    When both a plain heading and its `(Complete)` HSDB variant exist for the
    same `(cid, base_heading, heading_type)` and `anid` (or `source_dsn`), the
    `(Complete)` record is kept and the truncated plain HSDB record is dropped.
    When merged annotations carry distinct licenses, the merged row receives
    `LicenseRef-provsnap-conflict` (ADR 0030).

    Args:
        annotations: Rows from `pubchem.annotations`.
        links: Rows from `pubchem.annotation_compound_links`.

    Returns:
        Deterministic list of merged row dictionaries sorted by `_id`.
    """
    ann_by_id: dict[str, Mapping[str, object]] = {
        str(row["_id"]): row for row in annotations
    }
    groups: dict[tuple[str, str, str], list[Mapping[str, object]]] = {}
    for link in links:
        ann = ann_by_id.get(str(link["annotation_id"]))
        if ann is None:
            continue
        cid = str(link["cid"])
        heading = str(ann["heading"])
        heading_type = str(ann["heading_type"])
        base_heading = heading.removesuffix(_COMPLETE_SUFFIX)
        groups.setdefault((cid, heading_type, base_heading), []).append(ann)

    merged_rows: list[dict[str, object]] = []
    for (cid, heading_type, base_heading), items in sorted(groups.items()):
        # Deduplicate by annotation `_id`, then prefer `(Complete)` over plain
        # for any shared `(anid, source_dsn)`.
        unique = list({str(item["_id"]): item for item in items}.values())
        complete_keys = {
            (item.get("anid"), item.get("source_dsn"))
            for item in unique
            if str(item["heading"]).endswith(_COMPLETE_SUFFIX)
        }
        kept: list[Mapping[str, object]] = []
        complete_preferred = False
        for item in unique:
            is_complete = str(item["heading"]).endswith(_COMPLETE_SUFFIX)
            key = (item.get("anid"), item.get("source_dsn"))
            if not is_complete and key in complete_keys:
                complete_preferred = True
                continue
            kept.append(item)
        kept.sort(key=lambda r: str(r["_id"]))

        licenses = sorted({str(r["_license"]) for r in kept})
        if len(licenses) == 1:
            merged_license = licenses[0]
            raw_rule = kept[0].get("_license_rule")
            merged_rules = (
                [str(item) for item in raw_rule]
                if isinstance(raw_rule, list | tuple)
                else []
            )
        else:
            merged_license = CONFLICT
            merged_rules = ["derived.pubchem_merge_compounds.license_conflict"]

        encoded_heading = quote(base_heading, safe="-._~")
        row_id = f"derived.pubchem_merged:{cid}:{heading_type}:{encoded_heading}"
        anids = sorted({int(str(r["anid"])) for r in kept})
        dsns = sorted(
            {str(r["source_dsn"]) for r in kept if r.get("source_dsn") is not None}
        )
        texts = [str(r["value_text"]) for r in kept]
        merged_rows.append(
            {
                "_id": row_id,
                "_public_on": None,
                "_public_precision": "unknown",
                "cid": cid,
                "heading": base_heading,
                "heading_type": heading_type,
                "annotation_count": len(kept),
                "complete_preferred": complete_preferred,
                "anids_json": json.dumps(anids, separators=(",", ":")),
                "source_dsns_json": json.dumps(dsns, separators=(",", ":")),
                "value_texts_json": json.dumps(
                    texts, ensure_ascii=False, separators=(",", ":")
                ),
                "_license": merged_license,
                "_license_rule": merged_rules,
            }
        )
    merged_rows.sort(key=lambda r: str(r["_id"]))
    return merged_rows


def flag_chembl_duplicates(
    bioactivities: Sequence[Mapping[str, object]],
    *,
    chembl_aids: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Flag PubChem bioactivity rows shared with ChEMBL (ADR 0057, ADR 0027).

    Args:
        bioactivities: Rows from `pubchem.bioactivities`.
        chembl_aids: Optional set of PubChem AID strings known to overlap a
            ChEMBL query in the same study.

    Returns:
        Deterministic list of flagged row dictionaries preserving `_license` and
        `_license_rule`, sorted by `_id`.
    """
    flagged: list[dict[str, object]] = []
    for row in sorted(bioactivities, key=lambda r: str(r["_id"])):
        aid = str(row["aid"])
        source_dsn = row.get("source_dsn")
        source_name = str(row.get("source_name") or "")
        if source_dsn == "ChEMBL" or source_name == "ChEMBL":
            is_dup = True
            reason: str | None = "chembl_depositor"
        elif aid in chembl_aids:
            is_dup = True
            reason = "chembl_overlap_aid"
        else:
            is_dup = False
            reason = None

        raw_id = str(row["_id"])
        local = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
        raw_rule = row.get("_license_rule")
        rule_list = (
            [str(item) for item in raw_rule]
            if isinstance(raw_rule, list | tuple)
            else []
        )
        flagged.append(
            {
                "_id": f"derived.chembl_pubchem_dedup:{local}",
                "_public_on": row["_public_on"],
                "_public_precision": str(row["_public_precision"]),
                "bioactivity_id": raw_id,
                "aid": aid,
                "sid": str(row["sid"]),
                "source_name": source_name,
                "source_dsn": None if source_dsn is None else str(source_dsn),
                "activity_outcome": (
                    None
                    if row.get("activity_outcome") is None
                    else str(row["activity_outcome"])
                ),
                "is_chembl_duplicate": is_dup,
                "duplicate_reason": reason,
                "_license": str(row["_license"]),
                "_license_rule": rule_list,
            }
        )
    return flagged

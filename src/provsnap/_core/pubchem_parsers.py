# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure deterministic PubChem annotation parsers, compound merge, and ChEMBL dedup.

Implements the PubChem derivation transforms of ADR 0004, ADR 0027, ADR 0035,
ADR 0057, and ADR 0103:

- `parse_annotation_value`: unpacks canonical PUG-View `Value` JSON (or accepts
  plain text) and parses physicochemical, ADMET, toxicology, occupational
  safety, SBDD, identifier, and `ExternalTableName` pointer annotations into
  structured `ParsedAnnotationValue` fields while leaving parent raw text
  untouched.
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
from collections.abc import Callable, Mapping, Sequence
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
_ASCII_UPPER: Final = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_ASCII_WS: Final = " \t\r\n"
_COMPLETE_SUFFIX: Final = " (Complete)"
_EU_FOOD_DSN: Final = "15617"
_DRUGBANK_DSN: Final = "DrugBank"
_MAX_SCI_EXP: Final = 308
_MAX_DENSITY_SG: Final = 30.0
_MIN_REFRACTIVE_INDEX: Final = 1.0
_MAX_REFRACTIVE_INDEX: Final = 4.0
_MAX_VAPOR_DENSITY: Final = 50.0
_MAX_PH: Final = 14.0
_MAX_PERCENT: Final = 100.0
_MAX_CLINICAL_PHASE: Final = 4
_MAX_CATEGORICAL_LEN: Final = 256
_UNIT_GROUP_INDEX: Final = 3
_PUGVIEW_KEYS: Final = frozenset(
    {
        "StringWithMarkup",
        "Number",
        "Unit",
        "Boolean",
        "DateISO8601",
        "Binary",
        "ExternalTableName",
        "ExternalTableNumRows",
    }
)
_TEXT_NORM_MAP: Final = str.maketrans(
    {
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u00ba": "\u00b0",
        "\u00b5": "u",
        "\u03bc": "u",
        "\u212b": "A",
        "\u00c5": "A",
        "\u00b2": "2",
        "\u00b3": "3",
        "\u00b7": "*",
        "\u00d7": "x",
        "\u00a0": " ",
    }
)

# Regexes strictly use `re.ASCII` per the Unicode-table guard.
_WS_COLLAPSE_RE = re.compile(r"[ \t\r\n]+", re.ASCII)
_REL = r"(<=|>=|<|>|~|=)?"
_NUM_CORE = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|[+-]?\.[0-9]+"
_NUM = r"((?:" + _NUM_CORE + r")(?:[eE][+-]?[0-9]+|\s*[xX*]\s*10\^?[+-]?[0-9]+)?)"
_EU_NUM = r"([+-]?[0-9]+(?:[.,][0-9]+)?)"
_RANGE_SEP = r"(?:\s*(?:to|and|-)\s*)"
_SCI_MUL_RE = re.compile(
    r"^([+-]?[0-9]+(?:\.[0-9]+)?|[+-]?\.[0-9]+)\s*[xX*]\s*10\^?([+-]?[0-9]+)$",
    re.ASCII,
)

_TEMP_CONTEXT_RE = re.compile(
    r"(?:at\s+|@\s*)" + _NUM + r"\s*(?:degrees?\s*C|deg\.?\s*C|\u00b0\s*C|C\b)",
    re.ASCII | re.IGNORECASE,
)
_TEMP_VALUE_C_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?\s*(?:degrees?\s*C|deg\.?\s*C|\u00b0\s*C)",
    re.ASCII | re.IGNORECASE,
)
_TEMP_VALUE_F_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?\s*(?:degrees?\s*F|deg\.?\s*F|\u00b0\s*F)",
    re.ASCII | re.IGNORECASE,
)
_TEMP_VALUE_K_RE = re.compile(
    _REL + r"\s*" + _NUM + r"(?:" + _RANGE_SEP + _NUM + r")?\s*(?:deg\.?\s*)?K\b",
    re.ASCII,
)

_SOLUBILITY_UNITS = (
    r"mg/mL|mg/100\s*mL|mg/L|g/100\s*(?:mL|cc|g)|g/L|"
    r"ug/mL|ug/L|ng/mL|mol/L|mM|uM|nM|M|ppm|logS"
)
_SOLUBILITY_UNIT_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*\[?\s*("
    + _SOLUBILITY_UNITS
    + r")\s*\]?(?:\b|(?=\s|$))",
    re.ASCII | re.IGNORECASE,
)
_LOGP_RE = re.compile(
    r"(?:log\s*(?:k?ow|p)\s*[:=]?\s*|xlogp3?\s*[:=]?\s*)?" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)
_PKA_RE = re.compile(
    r"(?:pka[0-9]?\s*[:=]?\s*)?"
    + _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?",
    re.ASCII | re.IGNORECASE,
)
_CACO2_SCI_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*(cm/s|nm/s)\b",
    re.ASCII | re.IGNORECASE,
)

_DENSITY_UNIT_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*\[?\s*(g/cu\s*cm|g/cm3|g/mL|g/L|kg/m3|lb/gal)\s*\]?",
    re.ASCII | re.IGNORECASE,
)
_LEADING_NUM_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9 /._()-]{0,40}[:=]\s*)?" + _REL + r"\s*" + _NUM,
    re.ASCII,
)
_VP_UNITS = r"mm\s*Hg|mmHg|torr|kPa|hPa|mPa|uPa|nPa|mbar|bar|Pa|atm|psi"
_VAPOR_PRESSURE_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*\[?\s*(" + _VP_UNITS + r")\s*\]?(?:\b|(?=\s|$))",
    re.ASCII | re.IGNORECASE,
)
_VAPOR_PRESSURE_HDR_RE = re.compile(
    r"vapor\s+pressure\s*(?:,\s*|\(\s*)("
    + _VP_UNITS
    + r")[^:]{0,25}:\s*"
    + _REL
    + r"\s*"
    + _NUM,
    re.ASCII | re.IGNORECASE,
)
_HENRY_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*(atm-cu\s*m/mole?|atm[-*]m3/mole?|Pa[-*]m3/mole?|atm/M)\b",
    re.ASCII | re.IGNORECASE,
)
_SURFACE_TENSION_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*(mN/m|dynes?/cm|N/m)\b",
    re.ASCII | re.IGNORECASE,
)
_VISCOSITY_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*(centipoise|poise|cP|mPa[\s.*-]s|Pa[\s.*-]s|mm2/s|cSt)\b",
    re.ASCII | re.IGNORECASE,
)
_OPTICAL_ROT_RE = re.compile(
    r"(?:specific\s+(?:optical\s+)?rotation\s*[:=]?\s*"
    r"|\[[a\u03b1]\][^=:\n]{0,20}(?:[:=]|between)\s*)"
    + _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?",
    re.ASCII | re.IGNORECASE,
)
_PH_RE = re.compile(
    r"(?:pH\s*[:=]?\s*|about\s+)?"
    + _REL
    + r"\s*"
    + _EU_NUM
    + r"(?:"
    + _RANGE_SEP
    + _EU_NUM
    + r")?",
    re.ASCII | re.IGNORECASE,
)
_EV_RE = re.compile(_REL + r"\s*" + _NUM + r"\s*(eV)\b", re.ASCII)
_HEAT_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*(kJ/mol|kcal/mol|gcal/gmole|cal/g|J/g|kJ/g|kJ/kg|MJ/kg|Btu/lb)\b",
    re.ASCII | re.IGNORECASE,
)
_ACID_VAL_RE = re.compile(
    r"(not\s+more\s+than|not\s+less\s+than)?\s*"
    + _REL
    + r"\s*"
    + _EU_NUM
    + r"(?:\s*(mg\s+of\s+potassium\s+hydroxide\s+per\s+gram|mg\s*KOH/g))?",
    re.ASCII | re.IGNORECASE,
)
_EVAP_RATE_RE = re.compile(
    r"(?:evaporation\s+(?:rate|time)[^0-9:]{0,30}[:=]\s*|^)" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)
_EXPLOSIVE_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*(?:\[\s*(ppm)\s*\]|(%|ppm\b))",
    re.ASCII | re.IGNORECASE,
)
_CCS_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*A2(?:\s+(\[[^\]]+\][+-]?))?",
    re.ASCII,
)
_ODOR_LOW_HIGH_RE = re.compile(
    r"odor(?:\s+threshold)?\s+low\s*[:=]\s*"
    + _NUM
    + r"\s*(?:\[\s*([^\]]+)\s*\]|(mg/cu\s*m|mg/m3|mg/L|ppm|ppb))?"
    + r".{0,40}high\s*[:=]\s*"
    + _NUM,
    re.ASCII | re.IGNORECASE,
)
_ODOR_SINGLE_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"\s*(?:\[\s*(ppm|ppb|mg/m3)\s*\]|(mg/cu\s*m|mg/m3|mg/L|ppm|ppb)\b)",
    re.ASCII | re.IGNORECASE,
)
_PROTEIN_BINDING_RE = re.compile(
    _REL + r"\s*" + _NUM + r"\s*%?(?:" + _RANGE_SEP + _NUM + r")?\s*%",
    re.ASCII | re.IGNORECASE,
)
_TIME_UNITS = (
    r"seconds?|sec|minutes?|min|hours?|hrs?|hr|h|days?|weeks?|wks?|years?|yrs?"
)
_HALFLIFE_RE = re.compile(
    _REL
    + r"\s*"
    + _NUM
    + r"(?:\s*(?:\+\s*or\s*-|\+/-|\u00b1)\s*"
    + _NUM
    + r"|"
    + _RANGE_SEP
    + _NUM
    + r")?\s*("
    + _TIME_UNITS
    + r")\b",
    re.ASCII | re.IGNORECASE,
)
_ADE_VD_RE = re.compile(
    r"(?:volume\s+of\s+distribution|\bVd\b)[^0-9<>~=+-]{0,30}"
    + _REL
    + r"\s*"
    + _NUM
    + r"(?:\s*(?:\+\s*or\s*-|\+/-|\u00b1)\s*[0-9.]+)?"
    + r"\s*(L/kg|mL/kg|L)\b",
    re.ASCII | re.IGNORECASE,
)
_ADE_BIOAVAIL_RE = re.compile(
    r"bioavailability[^0-9<>~=+-]{0,30}" + _REL + r"\s*" + _NUM + r"\s*%",
    re.ASCII | re.IGNORECASE,
)
_BCF_RE = re.compile(
    r"\bBCF\b[^0-9<>~=+-]{0,25}" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)
_KOC_RE = re.compile(
    r"\bKoc\b[^0-9<>~=+-]{0,45}" + _REL + r"\s*" + _NUM,
    re.ASCII | re.IGNORECASE,
)
_TOX_UNITS = r"mg/kg|g/kg|ug/kg|ng/kg|mg/L|g/L|ug/L|mg/m3|mg/cu\s*m|ppm|ppb|uM|mM|nM"
_TOX_RE = re.compile(
    r"\b(LD50|LC50|EC50|IC50|TD50|LDLo|TDLo|LCLo|TD)\b[^0-9<>~=+-]{0,45}"
    + _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?\s*("
    + _TOX_UNITS
    + r")\b",
    re.ASCII | re.IGNORECASE,
)
_TOX_CONC_RE = re.compile(
    r"\b(LD50|LC50|EC50|IC50|TD50)\b.{0,220}?(?:Concentration|Dose)\s*[:=]\s*"
    + _REL
    + r"\s*"
    + _NUM
    + r"(?:"
    + _RANGE_SEP
    + _NUM
    + r")?\s*("
    + _TOX_UNITS
    + r")\b",
    re.ASCII | re.IGNORECASE,
)
_OEL_RE = re.compile(
    r"(?:\b(TWA|STEL|ST|Ceiling|IDLH)\b[^0-9<>~=+-]{0,15})?"
    + _REL
    + r"\s*"
    + _NUM
    + r"\s*(ppm|ppb|mg/cu\s*m|mg/m3|ug/m3|f/cc|mppcf)\b",
    re.ASCII | re.IGNORECASE,
)
_EPA_BENCHMARK_RE = re.compile(
    _REL + r"\s*" + _NUM + r"(?:\s*(mg/kg-day|mg/L|ug/L|ug/m3|ppm))?",
    re.ASCII | re.IGNORECASE,
)
_CARCINOGEN_IARC_RE = re.compile(
    r"(?:Group\s+|^)(1|2A|2B|3|4)(?:\b|,|\s)",
    re.ASCII | re.IGNORECASE,
)
_CARCINOGEN_ACGIH_RE = re.compile(r"\b(A[1-5])\b", re.ASCII)
_CARCINOGEN_EPA_RE = re.compile(
    r"(?:CLASSIFICATION|Group)\s*[:=]?\s*(A|B1|B2|C|D|E)\b",
    re.ASCII | re.IGNORECASE,
)
_NFPA_RE = re.compile(r"^\s*([0-4])\s*(?:-|$)", re.ASCII)
_DILI_RE = re.compile(
    r"\b(v?(?:Most|Less|No)-DILI-Concern|Ambiguous\s+DILI-concern)\b",
    re.ASCII | re.IGNORECASE,
)
_MAX_PHASE_RE = re.compile(r"(?:Phase\s+)?([0-4])\b", re.ASCII | re.IGNORECASE)
_ATC_RE = re.compile(r"\b(Q?[A-Z][0-9]{2}[A-Z]{2}(?:[0-9]{2})?)\b", re.ASCII)
_DRUGBANK_ID_RE = re.compile(r"\b(DB[0-9]{5})\b", re.ASCII)
_PHARMGKB_ID_RE = re.compile(r"\b(PA[0-9]+)\b", re.ASCII)
_PDB_ID_RE = re.compile(r"\b([0-9][A-Z0-9]{3})\b", re.ASCII)
_PDB_LIGAND_RE = re.compile(r"^([A-Z0-9]{1,5})$", re.ASCII)
_INT_ONLY_RE = re.compile(r"^[0-9]+$", re.ASCII)
_POLARITY_RE = re.compile(r"^(Positive|Negative)$", re.ASCII | re.IGNORECASE)

_TEMP_HEADINGS: Final[dict[str, str]] = {
    "Melting Point": "temperature.melting_point",
    "Boiling Point": "temperature.boiling_point",
    "Flash Point": "temperature.flash_point",
    "Autoignition Temperature": "temperature.autoignition",
    "Decomposition": "temperature.decomposition",
}
_TOXICITY_HEADINGS: Final = frozenset(
    {
        "Toxicity",
        "Toxicity Summary",
        "Acute Effects",
        "Non-Human Toxicity Values",
        "Human Toxicity Values",
        "Ecotoxicity Values",
        "Toxicity Data",
    }
)
_OEL_HEADINGS: Final[dict[str, str]] = {
    "Threshold Limit Values (TLV)": "oel.tlv",
    "Permissible Exposure Limit (PEL)": "oel.pel",
    "Recommended Exposure Limit (REL)": "oel.rel",
    "Immediately Dangerous to Life or Health (IDLH)": "oel.idlh",
    "Occupational Exposure Limits (OEL)": "oel.oel",
}
_EPA_BENCHMARK_HEADINGS: Final[dict[str, str]] = {
    "EPA Provisional Peer-Reviewed Toxicity Values": "benchmark.epa_pprtv",
    "EPA Human Health Benchmarks for Pharmaceuticals": "benchmark.epa_hhb_rx",
    "RAIS Toxicity Values": "benchmark.rais",
}
_CATEGORICAL_HEADINGS: Final[dict[str, tuple[str, str]]] = {
    "Route of Administration": ("categorical.route_of_administration", "route"),
    "Endocrine Disruptors": ("categorical.endocrine_disruptor", "endocrine_disruptor"),
    "Reactive Group": ("categorical.reactive_group", "reactive_group"),
    "Reactivity Alerts": ("categorical.reactivity_alerts", "reactivity_alert"),
    "Drug Classes": ("categorical.drug_class", "drug_class"),
    "Cellular Locations": ("categorical.cellular_location", "cellular_location"),
}
_UNIT_MAP: Final[dict[str, str]] = {
    "mg/l": "mg/L",
    "mg/ml": "mg/mL",
    "g/l": "g/L",
    "g/100 ml": "g/100 mL",
    "g/100 cc": "g/100 mL",
    "g/100 g": "g/100 g",
    "mg/100 ml": "mg/100 mL",
    "ug/ml": "ug/mL",
    "ug/l": "ug/L",
    "ng/ml": "ng/mL",
    "mol/l": "mol/L",
    "mm": "mM",
    "um": "uM",
    "nm": "nM",
    "m": "M",
    "logs": "logS",
    "ppm": "ppm",
    "ppb": "ppb",
    "mm hg": "mmHg",
    "mmhg": "mmHg",
    "kpa": "kPa",
    "hpa": "hPa",
    "mpa": "mPa",
    "upa": "uPa",
    "npa": "nPa",
    "pa": "Pa",
    "mg/cu m": "mg/m3",
    "mg/m3": "mg/m3",
    "g/cu cm": "g/cm3",
    "g/cm3": "g/cm3",
    "g/ml": "g/mL",
    "centipoise": "cP",
    "poise": "P",
    "cp": "cP",
    "mpa*s": "mPa*s",
    "mpa.s": "mPa*s",
    "mpa-s": "mPa*s",
    "mpa s": "mPa*s",
    "pa*s": "Pa*s",
    "pa.s": "Pa*s",
    "pa-s": "Pa*s",
    "pa s": "Pa*s",
    "dynes/cm": "dyne/cm",
    "dyne/cm": "dyne/cm",
    "mn/m": "mN/m",
    "atm-cu m/mole": "atm*m3/mol",
    "atm-cu m/mol": "atm*m3/mol",
    "atm-m3/mole": "atm*m3/mol",
    "atm-m3/mol": "atm*m3/mol",
    "atm*m3/mole": "atm*m3/mol",
    "atm*m3/mol": "atm*m3/mol",
    "pa-m3/mole": "Pa*m3/mol",
    "pa-m3/mol": "Pa*m3/mol",
    "pa*m3/mole": "Pa*m3/mol",
    "pa*m3/mol": "Pa*m3/mol",
    "mg/kg-day": "mg/kg-day",
    "mg/kg": "mg/kg",
    "g/kg": "g/kg",
    "ug/kg": "ug/kg",
    "ng/kg": "ng/kg",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedAnnotationValue:
    """Structured measurement parsed from a PubChem annotation's value."""

    value: float | None
    unit: str | None
    relation: str | None
    temperature_c: float | None
    parser_rule: str
    value_high: float | None = None
    text_value: str | None = None
    endpoint: str | None = None
    item_count: int = 0


@dataclass(frozen=True, slots=True)
class _UnpackedValue:
    texts: tuple[str, ...]
    numbers: tuple[tuple[float, str | None], ...]
    booleans: tuple[bool, ...]
    dates: tuple[str, ...]
    external_table: str | None
    external_rows: int | None
    item_count: int


def _unparsed(
    *,
    temp: float | None = None,
    item_count: int = 0,
) -> ParsedAnnotationValue:
    return ParsedAnnotationValue(
        value=None,
        unit=None,
        relation=None,
        temperature_c=temp,
        parser_rule="unparsed",
        item_count=item_count,
    )


def _clean_text(text: str) -> str:
    norm = text.translate(_TEXT_NORM_MAP).removeprefix("/p>")
    return _WS_COLLAPSE_RE.sub(" ", norm).strip(_ASCII_WS)


def _clean_number_str(text: str, *, eu_comma: bool) -> str:
    cleaned = text.strip(_ASCII_WS)
    if "," in cleaned:
        return (
            cleaned.replace(",", ".")
            if eu_comma and "." not in cleaned
            else cleaned.replace(",", "")
        )
    return cleaned


def _parse_ascii_float(text: str, *, eu_comma: bool = False) -> float | None:
    cleaned = text.strip(_ASCII_WS)
    if not cleaned or not cleaned.isascii():
        return None
    sci = _SCI_MUL_RE.fullmatch(cleaned)
    if sci is not None:
        mantissa_str = _clean_number_str(sci.group(1), eu_comma=eu_comma)
        exp = int(sci.group(2))
        if not mantissa_str or abs(exp) > _MAX_SCI_EXP:
            return None
        try:
            val = float(f"{mantissa_str}e{exp}")
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    num_str = _clean_number_str(cleaned, eu_comma=eu_comma)
    try:
        val = float(num_str)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _extract_pugview_list(decoded: object) -> list[dict[str, object]] | None:
    if isinstance(decoded, dict) and set(decoded.keys()) & _PUGVIEW_KEYS:
        return [decoded]
    if isinstance(decoded, list):
        typed: list[dict[str, object]] = []
        for item in decoded:
            if not isinstance(item, dict):
                return None
            typed.append(item)
        if not typed or any(set(item.keys()) & _PUGVIEW_KEYS for item in typed):
            return typed
    return None


def _unpack_value_text(value_text: str) -> _UnpackedValue:
    cleaned = value_text.strip(_ASCII_WS)
    if not cleaned:
        return _UnpackedValue((), (), (), (), None, None, 0)
    if cleaned[0] in "[{":
        try:
            decoded = json.loads(cleaned)
        except json.JSONDecodeError:
            decoded = None
        items = _extract_pugview_list(decoded)
        if items is not None:
            return _unpack_pugview_items(items)
    norm = _clean_text(cleaned)
    return _UnpackedValue((norm,) if norm else (), (), (), (), None, None, 1)


def _unpack_strings(obj: Mapping[str, object], out: list[str]) -> None:
    raw_swm = obj.get("StringWithMarkup")
    if not isinstance(raw_swm, list):
        return
    for entry in raw_swm:
        if isinstance(entry, dict) and type(entry.get("String")) is str:
            norm = _clean_text(entry["String"])
            if norm:
                out.append(norm)


def _unpack_numbers(
    obj: Mapping[str, object], out: list[tuple[float, str | None]]
) -> None:
    raw_nums = obj.get("Number")
    if not isinstance(raw_nums, list):
        return
    raw_unit = obj.get("Unit")
    unit = (
        _clean_text(raw_unit)
        if type(raw_unit) is str and raw_unit.strip(_ASCII_WS)
        else None
    )
    out.extend(
        (float(num), unit)
        for num in raw_nums
        if type(num) in {int, float} and math.isfinite(float(num))
    )


def _unpack_pugview_items(items: list[dict[str, object]]) -> _UnpackedValue:
    texts: list[str] = []
    numbers: list[tuple[float, str | None]] = []
    booleans: list[bool] = []
    dates: list[str] = []
    ext_table: str | None = None
    ext_rows: int | None = None
    for obj in items:
        _unpack_strings(obj, texts)
        _unpack_numbers(obj, numbers)
        raw_bools = obj.get("Boolean")
        if isinstance(raw_bools, list):
            booleans.extend(b for b in raw_bools if type(b) is bool)
        raw_dates = obj.get("DateISO8601")
        if isinstance(raw_dates, list):
            dates.extend(
                d.strip(_ASCII_WS)
                for d in raw_dates
                if type(d) is str and d.strip(_ASCII_WS)
            )
        raw_ext = obj.get("ExternalTableName")
        if type(raw_ext) is str and raw_ext.strip(_ASCII_WS) and ext_table is None:
            ext_table = raw_ext.strip(_ASCII_WS)
            raw_rows = obj.get("ExternalTableNumRows")
            if type(raw_rows) is int:
                ext_rows = raw_rows
    return _UnpackedValue(
        texts=tuple(texts),
        numbers=tuple(numbers),
        booleans=tuple(booleans),
        dates=tuple(dates),
        external_table=ext_table,
        external_rows=ext_rows,
        item_count=len(items),
    )


def _normalize_external_collection(raw: str) -> str:
    if "collection=" in raw:
        after = raw.split("collection=", 1)[1]
        return after.split("&", 1)[0]
    return raw.split("&", 1)[0]


def _extract_temperature(texts: Sequence[str]) -> float | None:
    for text in texts:
        match = _TEMP_CONTEXT_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(1))
            if val is not None:
                return val
    return None


def _normalize_unit_case(unit: str) -> str:
    collapsed = _WS_COLLAPSE_RE.sub(" ", unit).strip(_ASCII_WS)
    return _UNIT_MAP.get(collapsed.translate(_ASCII_LOWER), collapsed)


def _normalize_time_unit(raw: str) -> str:
    low = raw.translate(_ASCII_LOWER)
    if low.startswith("sec") or low == "s":
        return "s"
    if low.startswith("min"):
        return "min"
    if low.startswith("h"):
        return "h"
    if low.startswith("day"):
        return "d"
    if low.startswith("w"):
        return "wk"
    return "yr"


def _dispatch_heading(
    base: str,
    unpacked: _UnpackedValue,
    temp: float | None,
    source_dsn: str | None,
) -> ParsedAnnotationValue:
    result: ParsedAnnotationValue | None = None
    if base in _TEMP_HEADINGS:
        result = _parse_temperature_heading(
            unpacked, _TEMP_HEADINGS[base], item_count=unpacked.item_count
        )
    elif base in _TOXICITY_HEADINGS:
        result = _parse_toxicity(unpacked, temp)
    elif base in _OEL_HEADINGS:
        result = _parse_oel(unpacked, _OEL_HEADINGS[base], temp)
    elif base in _EPA_BENCHMARK_HEADINGS:
        result = _parse_epa_benchmark(unpacked, _EPA_BENCHMARK_HEADINGS[base], temp)
    elif base in _CATEGORICAL_HEADINGS:
        rule, endpoint = _CATEGORICAL_HEADINGS[base]
        result = _parse_categorical(unpacked, rule, endpoint)
    else:
        handler = _HEADING_HANDLERS.get(base)
        if handler is not None:
            result = handler(unpacked, temp, source_dsn)
    return _unparsed(item_count=unpacked.item_count) if result is None else result


def parse_annotation_value(
    heading: str,
    value_text: str,
    *,
    source_dsn: str | None = None,
) -> ParsedAnnotationValue:
    """Parse one PubChem annotation's value for a supported heading (ADR 0103).

    Args:
        heading: Exact heading string (plain or `(Complete)`).
        value_text: Raw canonical PUG-View JSON (or plain text) from
            `pubchem.annotations.value_text`.
        source_dsn: Optional depositor DSN from `pubchem.annotations.source_dsn`
            for source-specific parsing rules.

    Returns:
        `ParsedAnnotationValue` with parsed numeric value, optional range high,
        unit, relation, optional temperature in Celsius, optional categorical or
        identifier text, optional endpoint tag, unpacked item count, and the
        rule name that matched (or `"unparsed"`).
    """
    unpacked = _unpack_value_text(value_text)
    if unpacked.item_count == 0:
        return _unparsed()

    if (
        unpacked.external_table is not None
        and not unpacked.texts
        and not unpacked.numbers
        and not unpacked.booleans
        and not unpacked.dates
    ):
        collection = _normalize_external_collection(unpacked.external_table)
        rows = unpacked.external_rows
        return ParsedAnnotationValue(
            value=None if rows is None else float(rows),
            unit=None if rows is None else "rows",
            relation="=" if rows is not None else None,
            temperature_c=None,
            text_value=collection,
            endpoint="external_table",
            item_count=unpacked.item_count,
            parser_rule="pointer.external_table",
        )

    base = heading.removesuffix(_COMPLETE_SUFFIX)
    temp = _extract_temperature(unpacked.texts)
    return _dispatch_heading(base, unpacked, temp, source_dsn)


def _parse_solubility(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for num, unit in unpacked.numbers:
        return ParsedAnnotationValue(
            value=num,
            unit=_normalize_unit_case(unit) if unit is not None else "unknown",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="solubility.structured_number",
        )
    for text in unpacked.texts:
        match = _SOLUBILITY_UNIT_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(match.group(3)),
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="solubility.numeric_unit",
                )
    for text in unpacked.texts:
        if "insoluble" in text.translate(_ASCII_LOWER):
            return ParsedAnnotationValue(
                value=0.0,
                unit="qualitative",
                relation="=",
                temperature_c=temp,
                text_value="insoluble",
                item_count=unpacked.item_count,
                parser_rule="solubility.qualitative_insoluble",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_logp(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        return ParsedAnnotationValue(
            value=unpacked.numbers[0][0],
            unit="log10_partition_ratio",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="logp.structured_number",
        )
    for text in unpacked.texts:
        match = _LOGP_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit="log10_partition_ratio",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="logp.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_logs(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        return ParsedAnnotationValue(
            value=unpacked.numbers[0][0],
            unit="log10_mol_per_L",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="logs.structured_number",
        )
    for text in unpacked.texts:
        match = _LEADING_NUM_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit="log10_mol_per_L",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="logs.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_hydrophobicity(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        return ParsedAnnotationValue(
            value=unpacked.numbers[0][0],
            unit="dimensionless",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="hydrophobicity.structured_number",
        )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_pka(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        return ParsedAnnotationValue(
            value=unpacked.numbers[0][0],
            unit="pKa",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="pka.structured_number",
        )
    for text in unpacked.texts:
        match = _PKA_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                high = _parse_ascii_float(match.group(3)) if match.group(3) else None
                return ParsedAnnotationValue(
                    value=val,
                    value_high=high,
                    unit="pKa",
                    relation="range" if high is not None else (match.group(1) or "="),
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="pka.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_caco2(
    unpacked: _UnpackedValue, temp: float | None, dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, raw_unit = unpacked.numbers[0]
        if raw_unit is None and dsn == _DRUGBANK_DSN:
            return ParsedAnnotationValue(
                value=num,
                unit="log_papp",
                relation="=",
                temperature_c=temp,
                item_count=unpacked.item_count,
                parser_rule="caco2.drugbank_log_papp",
            )
        return ParsedAnnotationValue(
            value=num,
            unit=raw_unit or "log_papp",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="caco2.structured_number",
        )
    for text in unpacked.texts:
        match = _CACO2_SCI_RE.search(text)
        if match is not None:
            raw_num = match.group(2)
            val = _parse_ascii_float(raw_num)
            if val is not None:
                is_sci = _SCI_MUL_RE.fullmatch(raw_num.strip(_ASCII_WS)) is not None
                return ParsedAnnotationValue(
                    value=val,
                    unit=match.group(3).translate(_ASCII_LOWER),
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="caco2.scientific" if is_sci else "caco2.numeric_unit",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_temperature_heading(
    unpacked: _UnpackedValue, rule: str, *, item_count: int
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, raw_unit = unpacked.numbers[0]
        return ParsedAnnotationValue(
            value=num,
            unit=raw_unit or "degC",
            relation="=",
            temperature_c=num if (raw_unit is None or "C" in raw_unit) else None,
            item_count=item_count,
            parser_rule=f"{rule}.structured_number",
        )
    for regex, unit in (
        (_TEMP_VALUE_C_RE, "degC"),
        (_TEMP_VALUE_F_RE, "degF"),
        (_TEMP_VALUE_K_RE, "K"),
    ):
        for text in unpacked.texts:
            match = regex.search(text)
            if match is not None:
                val = _parse_ascii_float(match.group(2))
                if val is not None:
                    high = (
                        _parse_ascii_float(match.group(3)) if match.group(3) else None
                    )
                    return ParsedAnnotationValue(
                        value=val,
                        value_high=high,
                        unit=unit,
                        relation=(
                            "range" if high is not None else (match.group(1) or "=")
                        ),
                        temperature_c=val if unit == "degC" else None,
                        item_count=item_count,
                        parser_rule=rule,
                    )
    return _unparsed(item_count=item_count)


def _parse_density(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, unit = unpacked.numbers[0]
        return ParsedAnnotationValue(
            value=num,
            unit=_normalize_unit_case(unit) if unit is not None else "g/cm3",
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="density.structured_number",
        )
    for text in unpacked.texts:
        match = _DENSITY_UNIT_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(match.group(3)),
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="density.numeric_unit",
                )
    for text in unpacked.texts:
        match = _LEADING_NUM_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None and 0.0 < val < _MAX_DENSITY_SG:
                return ParsedAnnotationValue(
                    value=val,
                    unit="specific_gravity",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="density.specific_gravity",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_pattern_unit(
    unpacked: _UnpackedValue,
    temp: float | None,
    regex: re.Pattern[str],
    rule: str,
    *,
    default_unit: str | None = None,
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, unit = unpacked.numbers[0]
        return ParsedAnnotationValue(
            value=num,
            unit=_normalize_unit_case(unit) if unit is not None else default_unit,
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule=f"{rule}.structured_number",
        )
    for text in unpacked.texts:
        match = regex.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                last_idx = match.lastindex
                raw_u = (
                    match.group(_UNIT_GROUP_INDEX)
                    if last_idx is not None and last_idx >= _UNIT_GROUP_INDEX
                    else None
                )
                unit_val = (
                    _normalize_unit_case(raw_u) if raw_u is not None else default_unit
                )
                return ParsedAnnotationValue(
                    value=val,
                    unit=unit_val,
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule=rule,
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_vapor_pressure(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    parsed = _parse_pattern_unit(
        unpacked,
        temp,
        _VAPOR_PRESSURE_RE,
        "vapor_pressure.numeric_unit",
        default_unit="mmHg",
    )
    if parsed.parser_rule != "unparsed":
        return parsed
    for text in unpacked.texts:
        hdr = _VAPOR_PRESSURE_HDR_RE.search(text)
        if hdr is not None:
            val = _parse_ascii_float(hdr.group(3))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(hdr.group(1)),
                    relation=hdr.group(2) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="vapor_pressure.header_unit",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_refractive_index(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _LEADING_NUM_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if (
                val is not None
                and _MIN_REFRACTIVE_INDEX <= val <= _MAX_REFRACTIVE_INDEX
            ):
                return ParsedAnnotationValue(
                    value=val,
                    unit="dimensionless",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="refractive_index.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_vapor_density(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _DENSITY_UNIT_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(match.group(3)),
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="vapor_density.numeric_unit",
                )
    for text in unpacked.texts:
        match = _LEADING_NUM_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None and 0.0 < val < _MAX_VAPOR_DENSITY:
                return ParsedAnnotationValue(
                    value=val,
                    unit="air_relative",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="vapor_density.relative_air",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_henry(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_pattern_unit(
        unpacked, temp, _HENRY_RE, "henrys_law.numeric_unit", default_unit="atm*m3/mol"
    )


def _parse_surface_tension(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_pattern_unit(
        unpacked,
        temp,
        _SURFACE_TENSION_RE,
        "surface_tension.numeric_unit",
        default_unit="mN/m",
    )


def _relation_from_phrase(explicit: str | None, text: str) -> str:
    if explicit is not None:
        return explicit
    low = text.translate(_ASCII_LOWER)
    if "not less than" in low:
        return ">="
    if "not more than" in low:
        return "<="
    return "="


def _parse_viscosity(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _VISCOSITY_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(match.group(3)),
                    relation=_relation_from_phrase(match.group(1), text),
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="viscosity.numeric_unit",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_optical_rotation(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _OPTICAL_ROT_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                high = _parse_ascii_float(match.group(3)) if match.group(3) else None
                return ParsedAnnotationValue(
                    value=val,
                    value_high=high,
                    unit="deg",
                    relation="range" if high is not None else (match.group(1) or "="),
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="optical_rotation.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_ph(
    unpacked: _UnpackedValue, temp: float | None, dsn: str | None
) -> ParsedAnnotationValue:
    eu = dsn == _EU_FOOD_DSN
    for text in unpacked.texts:
        match = _PH_RE.search(text)
        if match is not None:
            raw_lo = match.group(2)
            raw_hi = match.group(3)
            use_eu = eu or ("," in raw_lo and "." not in raw_lo)
            val = _parse_ascii_float(raw_lo, eu_comma=use_eu)
            if val is not None and 0.0 <= val <= _MAX_PH:
                high = _parse_ascii_float(raw_hi, eu_comma=use_eu) if raw_hi else None
                if high is not None and not (0.0 <= high <= _MAX_PH):
                    high = None
                return ParsedAnnotationValue(
                    value=val,
                    value_high=high,
                    unit="pH",
                    relation="range" if high is not None else (match.group(1) or "="),
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="ph.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_ionization_potential(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_pattern_unit(
        unpacked, temp, _EV_RE, "ionization_potential.ev", default_unit="eV"
    )


def _parse_ionization_efficiency(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    polarity: str | None = None
    val: float | None = unpacked.numbers[0][0] if unpacked.numbers else None
    for text in unpacked.texts:
        if _POLARITY_RE.fullmatch(text):
            polarity = text.translate(_ASCII_LOWER)
        elif val is None:
            parsed = _parse_ascii_float(text)
            if parsed is not None:
                val = parsed
    if val is not None:
        return ParsedAnnotationValue(
            value=val,
            unit="log_ie",
            relation="=",
            temperature_c=temp,
            text_value=polarity,
            endpoint=polarity,
            item_count=unpacked.item_count,
            parser_rule="ionization_efficiency.numeric",
        )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_heat(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_pattern_unit(unpacked, temp, _HEAT_RE, "thermochemistry.heat")


def _parse_acid_value(
    unpacked: _UnpackedValue, temp: float | None, dsn: str | None
) -> ParsedAnnotationValue:
    eu = dsn == _EU_FOOD_DSN
    for text in unpacked.texts:
        match = _ACID_VAL_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(3), eu_comma=eu)
            if val is not None:
                phrase = match.group(1) or ""
                return ParsedAnnotationValue(
                    value=val,
                    unit="mg_KOH/g",
                    relation=_relation_from_phrase(match.group(2), phrase),
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="acid_value.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_evaporation_rate(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _EVAP_RATE_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                low = text.translate(_ASCII_LOWER)
                if "ether" in low:
                    unit = "ether_relative"
                elif "butyl acetate" in low:
                    unit = "butyl_acetate_relative"
                else:
                    unit = "relative"
                return ParsedAnnotationValue(
                    value=val,
                    unit=unit,
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="evaporation_rate.numeric",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_explosive_limit(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _EXPLOSIVE_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                unit = (match.group(3) or match.group(4) or "%").translate(_ASCII_LOWER)
                return ParsedAnnotationValue(
                    value=val,
                    unit=unit,
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="explosive_limit.numeric_unit",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_ccs(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, _ = unpacked.numbers[0]
        adduct = unpacked.texts[0] if unpacked.texts else None
        return ParsedAnnotationValue(
            value=num,
            unit="A^2",
            relation="=",
            temperature_c=temp,
            text_value=adduct,
            endpoint="ccs",
            item_count=unpacked.item_count,
            parser_rule="ccs.structured_number",
        )
    for text in unpacked.texts:
        match = _CCS_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit="A^2",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    text_value=match.group(3),
                    endpoint="ccs",
                    item_count=unpacked.item_count,
                    parser_rule="ccs.numeric_adduct",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_kovats(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        nums = [n for n, _ in unpacked.numbers]
        return ParsedAnnotationValue(
            value=nums[0],
            value_high=max(nums) if len(nums) > 1 else None,
            unit="retention_index",
            relation="=" if len(nums) == 1 else "multi",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule="kovats.structured_number",
        )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_odor_threshold(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        lh = _ODOR_LOW_HIGH_RE.search(text)
        if lh is not None:
            lo = _parse_ascii_float(lh.group(1))
            hi = _parse_ascii_float(lh.group(4))
            if lo is not None:
                raw_u = lh.group(2) or lh.group(3)
                return ParsedAnnotationValue(
                    value=lo,
                    value_high=hi,
                    unit=_normalize_unit_case(raw_u) if raw_u else "ppm",
                    relation="range" if hi is not None else "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="odor_threshold.range",
                )
        single = _ODOR_SINGLE_RE.search(text)
        if single is not None:
            val = _parse_ascii_float(single.group(2))
            if val is not None:
                raw_u = single.group(3) or single.group(4) or "ppm"
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(raw_u),
                    relation=single.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule="odor_threshold.numeric_unit",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_protein_binding(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _PROTEIN_BINDING_RE.search(text)
        if match is not None:
            lo = _parse_ascii_float(match.group(2))
            if lo is not None and 0.0 <= lo <= _MAX_PERCENT:
                hi = _parse_ascii_float(match.group(3)) if match.group(3) else None
                if hi is not None and not (0.0 <= hi <= _MAX_PERCENT):
                    hi = None
                return ParsedAnnotationValue(
                    value=lo,
                    value_high=hi,
                    unit="%",
                    relation="range" if hi is not None else (match.group(1) or "="),
                    temperature_c=temp,
                    endpoint="protein_binding",
                    item_count=unpacked.item_count,
                    parser_rule="admet.protein_binding",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_half_life(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _HALFLIFE_RE.search(text)
        if match is not None:
            lo = _parse_ascii_float(match.group(2))
            if lo is not None:
                hi = _parse_ascii_float(match.group(4)) if match.group(4) else None
                return ParsedAnnotationValue(
                    value=lo,
                    value_high=hi,
                    unit=_normalize_time_unit(match.group(5)),
                    relation="range" if hi is not None else (match.group(1) or "="),
                    temperature_c=temp,
                    endpoint="half_life",
                    item_count=unpacked.item_count,
                    parser_rule="admet.half_life",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_ade(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        vd = _ADE_VD_RE.search(text)
        if vd is not None:
            val = _parse_ascii_float(vd.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit=vd.group(3),
                    relation=vd.group(1) or "=",
                    temperature_c=temp,
                    endpoint="volume_of_distribution",
                    item_count=unpacked.item_count,
                    parser_rule="admet.volume_of_distribution",
                )
        bio = _ADE_BIOAVAIL_RE.search(text)
        if bio is not None:
            val = _parse_ascii_float(bio.group(2))
            if val is not None and 0.0 <= val <= _MAX_PERCENT:
                return ParsedAnnotationValue(
                    value=val,
                    unit="%",
                    relation=bio.group(1) or "=",
                    temperature_c=temp,
                    endpoint="bioavailability",
                    item_count=unpacked.item_count,
                    parser_rule="admet.bioavailability",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_bcf(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _BCF_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit="dimensionless",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    endpoint="bcf",
                    item_count=unpacked.item_count,
                    parser_rule="env_fate.bcf",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_koc(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _KOC_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                return ParsedAnnotationValue(
                    value=val,
                    unit="dimensionless",
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    endpoint="koc",
                    item_count=unpacked.item_count,
                    parser_rule="env_fate.koc",
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_toxicity(
    unpacked: _UnpackedValue, temp: float | None
) -> ParsedAnnotationValue:
    for regex in (_TOX_RE, _TOX_CONC_RE):
        for text in unpacked.texts:
            match = regex.search(text)
            if match is not None:
                val = _parse_ascii_float(match.group(3))
                if val is not None:
                    high = (
                        _parse_ascii_float(match.group(4)) if match.group(4) else None
                    )
                    endpoint = match.group(1).translate(_ASCII_LOWER)
                    return ParsedAnnotationValue(
                        value=val,
                        value_high=high,
                        unit=_normalize_unit_case(match.group(5)),
                        relation=(
                            "range" if high is not None else (match.group(2) or "=")
                        ),
                        temperature_c=temp,
                        endpoint=endpoint,
                        item_count=unpacked.item_count,
                        parser_rule=f"toxicity.{endpoint}",
                    )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_oel(
    unpacked: _UnpackedValue, rule: str, temp: float | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _OEL_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(3))
            if val is not None:
                raw_basis = match.group(1)
                basis = raw_basis.translate(_ASCII_LOWER) if raw_basis else None
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(match.group(4)),
                    relation=match.group(2) or "=",
                    temperature_c=temp,
                    endpoint=basis,
                    item_count=unpacked.item_count,
                    parser_rule=rule,
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_epa_benchmark(
    unpacked: _UnpackedValue, rule: str, temp: float | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        num, unit = unpacked.numbers[0]
        return ParsedAnnotationValue(
            value=num,
            unit=_normalize_unit_case(unit) if unit is not None else None,
            relation="=",
            temperature_c=temp,
            item_count=unpacked.item_count,
            parser_rule=f"{rule}.structured_number",
        )
    for text in unpacked.texts:
        match = _EPA_BENCHMARK_RE.search(text)
        if match is not None:
            val = _parse_ascii_float(match.group(2))
            if val is not None:
                raw_u = match.group(3)
                return ParsedAnnotationValue(
                    value=val,
                    unit=_normalize_unit_case(raw_u) if raw_u is not None else None,
                    relation=match.group(1) or "=",
                    temperature_c=temp,
                    item_count=unpacked.item_count,
                    parser_rule=rule,
                )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_carcinogen(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        low = text.translate(_ASCII_LOWER)
        if "no indication of carcinogenicity" in low or "not listed by iarc" in low:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=temp,
                text_value="not_listed",
                endpoint="iarc",
                item_count=unpacked.item_count,
                parser_rule="carcinogen.not_listed",
            )
        acgih = _CARCINOGEN_ACGIH_RE.search(text)
        if acgih is not None:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=temp,
                text_value=acgih.group(1),
                endpoint="acgih",
                item_count=unpacked.item_count,
                parser_rule="carcinogen.acgih",
            )
        epa = _CARCINOGEN_EPA_RE.search(text)
        if epa is not None:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=temp,
                text_value=epa.group(1).translate(_ASCII_UPPER),
                endpoint="epa",
                item_count=unpacked.item_count,
                parser_rule="carcinogen.epa",
            )
        iarc = _CARCINOGEN_IARC_RE.search(text)
        if iarc is not None:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=temp,
                text_value=iarc.group(1).translate(_ASCII_UPPER),
                endpoint="iarc",
                item_count=unpacked.item_count,
                parser_rule="carcinogen.iarc",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_nfpa(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _NFPA_RE.match(text)
        if match is not None:
            rating = float(int(match.group(1)))
            return ParsedAnnotationValue(
                value=rating,
                unit="nfpa_rating",
                relation="=",
                temperature_c=temp,
                endpoint="nfpa",
                item_count=unpacked.item_count,
                parser_rule="safety.nfpa_rating",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_black_box(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.booleans:
        flag = unpacked.booleans[0]
        return ParsedAnnotationValue(
            value=1.0 if flag else 0.0,
            unit="boolean",
            relation="=",
            temperature_c=temp,
            text_value="Yes" if flag else "No",
            endpoint="black_box_warning",
            item_count=unpacked.item_count,
            parser_rule="safety.black_box_warning",
        )
    for text in unpacked.texts:
        low = text.translate(_ASCII_LOWER)
        if low in {"yes", "true", "no", "false"}:
            flag = low in {"yes", "true"}
            return ParsedAnnotationValue(
                value=1.0 if flag else 0.0,
                unit="boolean",
                relation="=",
                temperature_c=temp,
                text_value="Yes" if flag else "No",
                endpoint="black_box_warning",
                item_count=unpacked.item_count,
                parser_rule="safety.black_box_warning",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_dili(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = _DILI_RE.search(text)
        if match is not None:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=temp,
                text_value=match.group(1),
                endpoint="dilirank",
                item_count=unpacked.item_count,
                parser_rule="toxicity.dilirank",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_max_phase(
    unpacked: _UnpackedValue, temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        phase = int(unpacked.numbers[0][0])
        if 0 <= phase <= _MAX_CLINICAL_PHASE:
            return ParsedAnnotationValue(
                value=float(phase),
                unit="clinical_phase",
                relation="=",
                temperature_c=temp,
                text_value=f"Phase {phase}",
                endpoint="max_phase",
                item_count=unpacked.item_count,
                parser_rule="clinical.max_phase",
            )
    for text in unpacked.texts:
        match = _MAX_PHASE_RE.search(text)
        if match is not None:
            phase = int(match.group(1))
            return ParsedAnnotationValue(
                value=float(phase),
                unit="clinical_phase",
                relation="=",
                temperature_c=temp,
                text_value=f"Phase {phase}",
                endpoint="max_phase",
                item_count=unpacked.item_count,
                parser_rule="clinical.max_phase",
            )
    return _unparsed(temp=temp, item_count=unpacked.item_count)


def _parse_identifier(
    unpacked: _UnpackedValue,
    regex: re.Pattern[str],
    rule: str,
    endpoint: str,
) -> ParsedAnnotationValue:
    for text in unpacked.texts:
        match = regex.search(text)
        if match is not None:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=None,
                text_value=match.group(1),
                endpoint=endpoint,
                item_count=unpacked.item_count,
                parser_rule=rule,
            )
    return _unparsed(item_count=unpacked.item_count)


def _parse_atc(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_identifier(unpacked, _ATC_RE, "identifier.atc_code", "atc")


def _parse_drugbank_id(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_identifier(
        unpacked, _DRUGBANK_ID_RE, "identifier.drugbank_id", "drugbank_id"
    )


def _parse_pharmgkb_id(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_identifier(
        unpacked, _PHARMGKB_ID_RE, "identifier.pharmgkb_id", "pharmgkb_id"
    )


def _parse_pdbe_structure(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_identifier(unpacked, _PDB_ID_RE, "identifier.pdb_id", "pdb_id")


def _parse_pdbe_ligand(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    return _parse_identifier(
        unpacked, _PDB_LIGAND_RE, "identifier.pdb_ligand_code", "pdb_ligand_code"
    )


def _parse_drugcentral_id(
    unpacked: _UnpackedValue, _temp: float | None, _dsn: str | None
) -> ParsedAnnotationValue:
    if unpacked.numbers:
        val = int(unpacked.numbers[0][0])
        return ParsedAnnotationValue(
            value=float(val),
            unit="identifier",
            relation="=",
            temperature_c=None,
            text_value=str(val),
            endpoint="drugcentral_id",
            item_count=unpacked.item_count,
            parser_rule="identifier.drugcentral_id",
        )
    for text in unpacked.texts:
        if _INT_ONLY_RE.fullmatch(text):
            val = int(text)
            return ParsedAnnotationValue(
                value=float(val),
                unit="identifier",
                relation="=",
                temperature_c=None,
                text_value=text,
                endpoint="drugcentral_id",
                item_count=unpacked.item_count,
                parser_rule="identifier.drugcentral_id",
            )
    return _unparsed(item_count=unpacked.item_count)


def _parse_categorical(
    unpacked: _UnpackedValue, rule: str, endpoint: str
) -> ParsedAnnotationValue:
    if unpacked.texts:
        joined = "; ".join(unpacked.texts)
        if len(joined) <= _MAX_CATEGORICAL_LEN:
            return ParsedAnnotationValue(
                value=None,
                unit=None,
                relation=None,
                temperature_c=None,
                text_value=joined,
                endpoint=endpoint,
                item_count=unpacked.item_count,
                parser_rule=rule,
            )
    return _unparsed(item_count=unpacked.item_count)


_HeadingHandler = Callable[
    [_UnpackedValue, float | None, str | None], ParsedAnnotationValue
]

_HEADING_HANDLERS: Final[dict[str, _HeadingHandler]] = {
    "Solubility": _parse_solubility,
    "LogP": _parse_logp,
    "LogS": _parse_logs,
    "Hydrophobicity": _parse_hydrophobicity,
    "Dissociation Constants": _parse_pka,
    "Caco2 Permeability": _parse_caco2,
    "Density": _parse_density,
    "Vapor Pressure": _parse_vapor_pressure,
    "Refractive Index": _parse_refractive_index,
    "Vapor Density": _parse_vapor_density,
    "Henry's Law Constant": _parse_henry,
    "Volatilization from Water/Soil": _parse_henry,
    "Surface Tension": _parse_surface_tension,
    "Viscosity": _parse_viscosity,
    "Optical Rotation": _parse_optical_rotation,
    "pH": _parse_ph,
    "Ionization Potential": _parse_ionization_potential,
    "Ionization Efficiency": _parse_ionization_efficiency,
    "Heat of Combustion": _parse_heat,
    "Heat of Vaporization": _parse_heat,
    "Acid Value": _parse_acid_value,
    "Relative Evaporation Rate": _parse_evaporation_rate,
    "Lower Explosive Limit (LEL)": _parse_explosive_limit,
    "Upper Explosive Limit (UEL)": _parse_explosive_limit,
    "Collision Cross Section": _parse_ccs,
    "Kovats Retention Index": _parse_kovats,
    "Odor Threshold": _parse_odor_threshold,
    "Protein Binding": _parse_protein_binding,
    "Biological Half-Life": _parse_half_life,
    "Absorption, Distribution and Excretion": _parse_ade,
    "Environmental Bioconcentration": _parse_bcf,
    "Soil Adsorption/Mobility": _parse_koc,
    "Carcinogen Classification": _parse_carcinogen,
    "Evidence for Carcinogenicity": _parse_carcinogen,
    "NFPA Hazard Classification": _parse_nfpa,
    "Black Box Warning": _parse_black_box,
    "Drug Induced Liver Injury": _parse_dili,
    "Max Phase": _parse_max_phase,
    "ATC Code": _parse_atc,
    "DrugBank ID": _parse_drugbank_id,
    "PharmGKB ID": _parse_pharmgkb_id,
    "DrugCentral": _parse_drugcentral_id,
    "PDBe Structure Code": _parse_pdbe_structure,
    "PDBe Ligand Code": _parse_pdbe_ligand,
}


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

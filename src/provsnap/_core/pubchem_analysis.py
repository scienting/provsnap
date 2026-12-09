# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure builders for analysis-ready PubChem binding-affinity and annotation tables.

Implements the deterministic analysis derivations of ADR 0104:

- `extract_bioaffinity_from_assay_row`: extracts structured quantitative
  binding affinity (`activity_type`, `activity_relation`, `activity_value`,
  `activity_unit`, `activity_value_um`, `p_activity`), row-level target
  overrides (`TARGET_NCBI_PROTEIN_ACCESSION`, `TARGET_NAME`), PDB codes,
  PubMed IDs, data validity comments, and ChEMBL target metadata from a
  version-pinned `pubchem.bioactivities` row and its `result_metadata`.
- `build_bioaffinity_rows`: assembles `derived.pubchem_bioaffinity` rows from
  version-pinned `pubchem.bioactivities` (plus `bioactivity_compound_links`
  and `bioactivity_target_links`) and/or bulk `pubchem.bioactivity_summaries`,
  optionally enriched with `pubchem.compounds` structure and descriptor
  columns while preventing multi-target Cartesian explosions.
- `build_compound_annotation_rows`: assembles
  `derived.pubchem_compound_annotations` rows by joining `pubchem.annotations`
  and `pubchem.annotation_compound_links`, running `parse_annotation_value`,
  marking `(Complete)` sibling availability, and optionally attaching
  `pubchem.compounds` structure and descriptor columns.

This module lives in the pure core: it uses only ASCII regexes and explicit
ASCII case-folding tables so results are identical across Python releases.
"""

import decimal
import json
import math
import re
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

from provsnap._core.pubchem_parsers import parse_annotation_value

__all__ = [
    "PUBCHEM_BIOAFFINITY_TABLE_TRANSFORM",
    "PUBCHEM_COMPOUND_ANNOTATIONS_TRANSFORM",
    "ExtractedBioaffinity",
    "build_bioaffinity_rows",
    "build_compound_annotation_rows",
    "compute_p_activity",
    "extract_bioaffinity_from_assay_row",
    "normalize_molar_unit",
]

PUBCHEM_BIOAFFINITY_TABLE_TRANSFORM: Final = "provsnap.pubchem_bioaffinity_table"
PUBCHEM_COMPOUND_ANNOTATIONS_TRANSFORM: Final = "provsnap.pubchem_compound_annotations"

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_ASCII_UPPER: Final = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_ASCII_WS: Final = " \t\r\n"
_COMPLETE_SUFFIX: Final = " (Complete)"
_CHEMBL_SOURCE_LOWER: Final = "chembl"

_MOLAR_UNIT_CANONICAL: Final[dict[str, tuple[str, float]]] = {
    "fm": ("fM", 1e-9),
    "femtomolar": ("fM", 1e-9),
    "pm": ("pM", 1e-6),
    "picomolar": ("pM", 1e-6),
    "nm": ("nM", 1e-3),
    "nanomolar": ("nM", 1e-3),
    "um": ("uM", 1.0),
    "micromolar": ("uM", 1.0),
    "mm": ("mM", 1e3),
    "millimolar": ("mM", 1e3),
    "m": ("M", 1e6),
    "molar": ("M", 1e6),
    "mol/l": ("M", 1e6),
    "mmol/l": ("mM", 1e3),
    "umol/l": ("uM", 1.0),
    "nmol/l": ("nM", 1e-3),
    "pmol/l": ("pM", 1e-6),
}

_UNIT_SYNONYMS: Final[dict[str, str]] = {
    "percent": "%",
    "%": "%",
    "ug/ml": "ug/mL",
    "ug.ml-1": "ug/mL",
    "mg/l": "mg/L",
    "mg/ml": "mg/mL",
    "mg/kg": "mg/kg",
    "none": "",
    "unspecified": "",
}

_DIRECT_AFFINITY_COLUMNS: Final[tuple[str, ...]] = (
    "Ki",
    "Kd",
    "IC50",
    "EC50",
    "AC50",
    "Potency",
    "GI50",
    "LC50",
    "CC50",
    "TGI",
    "MIC",
    "ED50",
    "ID50",
    "Km",
    "Kb",
    "IC90",
    "EC90",
    "MIC50",
    "MIC90",
)

_DIRECT_AFFINITY_LOWER: Final[dict[str, str]] = {
    name.translate(_ASCII_LOWER): name for name in _DIRECT_AFFINITY_COLUMNS
}

_QUALIFIER_KEYS: Final[tuple[str, ...]] = (
    "Standard Relation",
    "Activity Qualifier",
    "Affinity_Quilifier",
    "Affinity_Qualifier",
    "Relation",
    "Qualifier",
)

_TARGET_ACC_KEYS: Final[tuple[str, ...]] = (
    "Target Accession(s)",
    "Protein Target",
    "Target Accession",
    "UniProt",
)

_TARGET_NAME_KEYS: Final[tuple[str, ...]] = (
    "Protein Name",
    "Target Name",
    "Target",
)

_PMID_KEYS: Final[tuple[str, ...]] = ("PubMed", "PMID", "PubMed ID")
_PDB_KEYS: Final[tuple[str, ...]] = ("PDB", "PDB ID", "PDB Code")
_VALIDITY_KEYS: Final[tuple[str, ...]] = ("Data Validity Comment", "Activity Comment")

_VALID_RELATIONS: Final = frozenset({"=", "<", ">", "<=", ">=", "~"})
_PDB_CODE_RE: Final = re.compile(r"\b([0-9][A-Za-z0-9]{3})\b", re.ASCII)
_PDB_CHAIN_RE: Final = re.compile(r"^([0-9][A-Za-z0-9]{3})_[A-Za-z0-9]+$", re.ASCII)
_DIGITS_RE: Final = re.compile(r"^[1-9][0-9]*$", re.ASCII)
_CHEMBL_TARGET_ID_RE: Final = re.compile(
    r"Target ChEMBL ID:\s*(CHEMBL[0-9]+)", re.ASCII
)
_CHEMBL_TARGET_NAME_RE: Final = re.compile(
    r"ChEMBL Target Name:\s*([^\r\n]+)", re.ASCII
)
_CHEMBL_TARGET_TYPE_RE: Final = re.compile(
    r"ChEMBL Target Type:\s*([^\r\n]+)", re.ASCII
)
_CHEMBL_CONFIDENCE_RE: Final = re.compile(r"Confidence:\s*([^\r\n]+)", re.ASCII)


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtractedBioaffinity:
    """Structured binding-affinity and target fields extracted from one assay row."""

    activity_type: str | None
    activity_relation: str | None
    activity_value: float | None
    activity_unit: str | None
    activity_value_um: float | None
    p_activity: float | None
    row_target_accession: str | None
    row_target_name: str | None
    pmid: str | None
    pdb_id: str | None
    data_validity_comment: str | None
    target_chembl_id: str | None
    comment_target_name: str | None
    target_type: str | None
    target_confidence: str | None


def normalize_molar_unit(unit: str | None) -> tuple[str | None, float | None]:
    """Normalize a concentration/affinity unit and return its `uM` scale factor.

    Args:
        unit: Raw unit string (for example `"NANOMOLAR"`, `"nM"`, `"uM"`, `"µM"`).

    Returns:
        `(canonical_unit, um_factor)` where `um_factor` is `None` for non-molar
        or unknown units.
    """
    if unit is None:
        return None, None
    cleaned = unit.replace("\u00b5", "u").replace("\u03bc", "u").strip(_ASCII_WS)
    if not cleaned:
        return None, None
    low = cleaned.translate(_ASCII_LOWER)
    molar = _MOLAR_UNIT_CANONICAL.get(low)
    if molar is not None:
        return molar
    synonym = _UNIT_SYNONYMS.get(low)
    if synonym is not None:
        return (synonym or None), None
    return cleaned, None


def compute_p_activity(value_um: float | None) -> float | None:
    """Compute `-log10(value_M)` (`6 - log10(value_uM)`) for positive `uM` values.

    Args:
        value_um: Activity concentration in `uM`.

    Returns:
        Rounded `p_activity` (`pKi`, `pKd`, `pIC50`, `pEC50`, `pAC50`), or
        `None` if `value_um` is missing, non-positive, or non-finite.
    """
    if value_um is None or not math.isfinite(value_um) or value_um <= 0.0:
        return None
    p_val = 6.0 - math.log10(value_um)
    if not math.isfinite(p_val):  # pragma: no cover - defensive
        return None
    return round(p_val, 6)


def _decode_json_object(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): v for k, v in parsed.items()}


def _as_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip(_ASCII_WS)
    return cleaned or None


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        cleaned = value.strip(_ASCII_WS)
        if not cleaned:
            return None
        try:
            fval = float(cleaned)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def _meta_dict(metadata: Mapping[str, object], col: str) -> dict[str, object]:
    raw = metadata.get(col)
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    return {}


_META_TRUE_VALUES: Final = frozenset({"1", "true", "yes"})


def _find_meta_column(
    metadata: Mapping[str, object], key: str, expected: str
) -> str | None:
    for col in sorted(metadata):
        info = _meta_dict(metadata, col)
        val = info.get(key)
        if isinstance(val, str) and val.strip(_ASCII_WS) == expected:
            return col
    return None


def _find_meta_flag_column(metadata: Mapping[str, object], key: str) -> str | None:
    for col in sorted(metadata):
        info = _meta_dict(metadata, col)
        val = info.get(key)
        if (
            isinstance(val, str)
            and val.strip(_ASCII_WS).translate(_ASCII_LOWER) in _META_TRUE_VALUES
        ):
            return col
    return None


def _extract_relation(
    values: Mapping[str, object], metadata: Mapping[str, object]
) -> str | None:
    qual_col = _find_meta_flag_column(metadata, "is_active_concentration_qualifier")
    if qual_col is not None:
        rel = _clean_relation(_as_str(values.get(qual_col)))
        if rel is not None:
            return rel
    for key in _QUALIFIER_KEYS:
        rel = _clean_relation(_as_str(values.get(key)))
        if rel is not None:
            return rel
    return None


def _clean_relation(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip(_ASCII_WS).strip("'\"")
    if cleaned in _VALID_RELATIONS:
        return cleaned
    return None


def _scale_to_um(value: float | None, factor: float | None) -> float | None:
    if value is None or factor is None:
        return None
    scaled = float(decimal.Decimal(str(value)) * decimal.Decimal(str(factor)))
    return scaled if math.isfinite(scaled) else None


def _extract_active_col_value(
    values: Mapping[str, object],
    metadata: Mapping[str, object],
    active_col: str,
    std_type: str | None,
) -> tuple[str | None, float | None, str | None, float | None]:
    active_val = _as_float(values.get(active_col))
    active_unit_raw = _as_str(_meta_dict(metadata, active_col).get("unit"))
    active_unit, factor = normalize_molar_unit(active_unit_raw)
    if active_col == "PubChem Standard Value":
        # BindingDB puts raw `Ki` (`nM`) beside `PubChem Standard Value` (`uM`).
        if std_type is not None:
            direct_raw = _as_float(values.get(std_type))
            if direct_raw is not None:
                d_unit_raw = _as_str(_meta_dict(metadata, std_type).get("unit"))
                d_unit, d_factor = normalize_molar_unit(d_unit_raw)
                val_um = (
                    active_val
                    if active_val is not None
                    else _scale_to_um(direct_raw, d_factor)
                )
                return std_type, direct_raw, d_unit, val_um
        return std_type, active_val, active_unit or "uM", active_val
    inferred_type = std_type or active_col
    val_um = _scale_to_um(active_val, factor)
    return inferred_type, active_val, active_unit, val_um


def _extract_direct_affinity_value(
    values: Mapping[str, object],
    metadata: Mapping[str, object],
    std_type: str | None,
) -> tuple[str | None, float | None, str | None, float | None]:
    for col in sorted(values):
        canonical_ep = _DIRECT_AFFINITY_LOWER.get(col.translate(_ASCII_LOWER))
        if canonical_ep is None:
            continue
        direct_val = _as_float(values.get(col))
        if direct_val is None:
            continue
        col_unit_raw = _as_str(_meta_dict(metadata, col).get("unit"))
        col_unit, factor = normalize_molar_unit(col_unit_raw)
        val_um = _scale_to_um(direct_val, factor)
        return std_type or canonical_ep, direct_val, col_unit, val_um
    return std_type, None, None, None


def _extract_value_and_unit(
    values: Mapping[str, object], metadata: Mapping[str, object]
) -> tuple[str | None, float | None, str | None, float | None]:
    std_type = _as_str(values.get("Standard Type")) or _as_str(
        values.get("PubChem Standard Type")
    )
    std_val = _as_float(values.get("Standard Value"))
    pubchem_std_um = _as_float(values.get("PubChem Standard Value"))
    if std_val is not None:
        unit, factor = normalize_molar_unit(_as_str(values.get("Standard Units")))
        val_um = pubchem_std_um
        if val_um is None and factor is not None:
            val_um = _scale_to_um(std_val, factor)
        return std_type, std_val, unit, val_um

    active_col = _find_meta_flag_column(metadata, "is_active_concentration")
    if active_col is not None:
        return _extract_active_col_value(values, metadata, active_col, std_type)
    if pubchem_std_um is not None:
        return std_type, pubchem_std_um, "uM", pubchem_std_um
    return _extract_direct_affinity_value(values, metadata, std_type)


def _extract_row_target(
    values: Mapping[str, object], metadata: Mapping[str, object]
) -> tuple[str | None, str | None]:
    acc_col = _find_meta_column(metadata, "type", "TARGET_NCBI_PROTEIN_ACCESSION")
    raw_acc = _as_str(values.get(acc_col)) if acc_col is not None else None
    if raw_acc is None:
        for key in _TARGET_ACC_KEYS:
            raw_acc = _as_str(values.get(key))
            if raw_acc is not None:
                break
    name_col = _find_meta_column(metadata, "type", "TARGET_NAME")
    raw_name = _as_str(values.get(name_col)) if name_col is not None else None
    if raw_name is None:
        for key in _TARGET_NAME_KEYS:
            raw_name = _as_str(values.get(key))
            if raw_name is not None:
                break
    return raw_acc, raw_name


def _extract_pmid(
    values: Mapping[str, object], metadata: Mapping[str, object]
) -> str | None:
    pmid_col = _find_meta_column(metadata, "type", "PUBCHEM_NCBI_PUBMED_ID")
    raw = _as_str(values.get(pmid_col)) if pmid_col is not None else None
    if raw is None:
        for key in _PMID_KEYS:
            raw = _as_str(values.get(key))
            if raw is not None:
                break
    if raw is not None and _DIGITS_RE.fullmatch(raw):
        return raw
    return None


def _extract_pdb_id(
    values: Mapping[str, object], row_target_acc: str | None
) -> str | None:
    for key in _PDB_KEYS:
        raw = _as_str(values.get(key))
        if raw is not None:
            match = _PDB_CODE_RE.search(raw)
            if match is not None:
                return str(match.group(1)).translate(_ASCII_UPPER)
    if row_target_acc is not None:
        first_part = row_target_acc.split(",", 1)[0].strip(_ASCII_WS)
        chain_match = _PDB_CHAIN_RE.fullmatch(first_part)
        if chain_match is not None:
            return str(chain_match.group(1)).translate(_ASCII_UPPER)
    return None


def _extract_validity_comment(values: Mapping[str, object]) -> str | None:
    for key in _VALIDITY_KEYS:
        val = _as_str(values.get(key))
        if val is not None:
            return val
    return None


def _extract_chembl_comment_metadata(
    assay_comment: str | None,
) -> tuple[str | None, str | None, str | None, str | None]:
    if assay_comment is None or not assay_comment:
        return None, None, None, None
    cid_m = _CHEMBL_TARGET_ID_RE.search(assay_comment)
    name_m = _CHEMBL_TARGET_NAME_RE.search(assay_comment)
    type_m = _CHEMBL_TARGET_TYPE_RE.search(assay_comment)
    conf_m = _CHEMBL_CONFIDENCE_RE.search(assay_comment)
    return (
        None if cid_m is None else str(cid_m.group(1)),
        None if name_m is None else str(name_m.group(1)).strip(_ASCII_WS) or None,
        None if type_m is None else str(type_m.group(1)).strip(_ASCII_WS) or None,
        None if conf_m is None else str(conf_m.group(1)).strip(_ASCII_WS) or None,
    )


def extract_bioaffinity_from_assay_row(
    result_values_json: str,
    result_metadata_json: str = "{}",
    *,
    assay_comment: str | None = None,
) -> ExtractedBioaffinity:
    """Extract quantitative binding-affinity and target metadata from an assay row.

    Args:
        result_values_json: Canonical JSON from `pubchem.bioactivities.result_values`.
        result_metadata_json: Canonical JSON from
            `pubchem.bioactivities.result_metadata`.
        assay_comment: Optional assay-level comment text from `AssaySummary.Comment`.

    Returns:
        Structured `ExtractedBioaffinity` with normalized molar `activity_value_um`,
        `p_activity`, row-level target overrides, PMID, PDB code, and ChEMBL metadata.
    """
    values = _decode_json_object(result_values_json)
    metadata = _decode_json_object(result_metadata_json)

    activity_type, activity_value, activity_unit, value_um = _extract_value_and_unit(
        values, metadata
    )
    relation = _extract_relation(values, metadata)
    p_activity = compute_p_activity(value_um)
    row_acc, row_name = _extract_row_target(values, metadata)
    pmid = _extract_pmid(values, metadata)
    pdb_id = _extract_pdb_id(values, row_acc)
    validity = _extract_validity_comment(values)
    t_chembl, c_name, t_type, t_conf = _extract_chembl_comment_metadata(assay_comment)

    return ExtractedBioaffinity(
        activity_type=activity_type,
        activity_relation=relation,
        activity_value=activity_value,
        activity_unit=activity_unit,
        activity_value_um=value_um,
        p_activity=p_activity,
        row_target_accession=row_acc,
        row_target_name=row_name,
        pmid=pmid,
        pdb_id=pdb_id,
        data_validity_comment=validity,
        target_chembl_id=t_chembl,
        comment_target_name=c_name,
        target_type=t_type,
        target_confidence=t_conf,
    )


def _is_chembl_row(
    source_name: str,
    source_dsn: str | None,
    aid: str,
    chembl_aids: frozenset[str],
) -> bool:
    if aid in chembl_aids:
        return True
    if source_name.translate(_ASCII_LOWER) == _CHEMBL_SOURCE_LOWER:
        return True
    return source_dsn is not None and (
        source_dsn.translate(_ASCII_LOWER) == _CHEMBL_SOURCE_LOWER
    )


def _compound_lookup(
    compounds: Sequence[Mapping[str, object]] | None,
) -> dict[str, Mapping[str, object]]:
    if compounds is None or not compounds:
        return {}
    return {str(row["cid"]): row for row in compounds}


def _target_lookup(
    target_links: Sequence[Mapping[str, object]] | None,
) -> dict[tuple[str, int, int], list[tuple[str, str | None]]]:
    by_assay: dict[tuple[str, int, int], list[tuple[str, str | None]]] = {}
    if target_links is None or not target_links:
        return by_assay
    for link in target_links:
        key = (str(link["aid"]), int(str(link["version"])), int(str(link["revision"])))
        acc = str(link["target_accession"])
        name = None if link.get("target_name") is None else str(link["target_name"])
        by_assay.setdefault(key, []).append((acc, name))
    for entries in by_assay.values():
        entries.sort(key=lambda pair: pair[0])
    return by_assay


def _resolve_targets(
    extracted: ExtractedBioaffinity,
    assay_targets: Sequence[tuple[str, str | None]],
) -> tuple[str | None, str | None, int, str]:
    if extracted.row_target_accession is not None:
        parts = [
            p.strip(_ASCII_WS)
            for p in extracted.row_target_accession.split(",")
            if p.strip(_ASCII_WS)
        ]
        target_acc = "; ".join(parts) if parts else extracted.row_target_accession
        target_name = extracted.row_target_name or extracted.comment_target_name
        return target_acc, target_name, max(len(parts), 1), "row_override"
    if len(assay_targets) == 1:
        acc, name = assay_targets[0]
        return acc, name or extracted.comment_target_name, 1, "assay_single_target"
    if len(assay_targets) > 1:
        accs = "; ".join(acc for acc, _ in assay_targets)
        names = [name for _, name in assay_targets if name is not None and name != ""]
        joined_names = "; ".join(names) if names else extracted.comment_target_name
        return accs, joined_names, len(assay_targets), "assay_multi_target"
    return None, extracted.comment_target_name, 0, "assay_no_target"


def _compound_bio_fields(
    comp: Mapping[str, object] | None,
) -> dict[str, object]:
    if comp is None:
        return {
            "smiles": None,
            "connectivity_smiles": None,
            "inchikey": None,
            "molecular_formula": None,
            "molecular_weight": None,
            "xlogp": None,
            "tpsa": None,
        }
    return {
        "smiles": comp.get("smiles"),
        "connectivity_smiles": comp.get("connectivity_smiles"),
        "inchikey": comp.get("inchikey"),
        "molecular_formula": comp.get("molecular_formula"),
        "molecular_weight": comp.get("molecular_weight"),
        "xlogp": comp.get("xlogp"),
        "tpsa": comp.get("tpsa"),
    }


def build_bioaffinity_rows(  # noqa: PLR0913 - explicit relational table inputs
    *,
    bioactivities: Sequence[Mapping[str, object]] | None = None,
    compound_links: Sequence[Mapping[str, object]] | None = None,
    target_links: Sequence[Mapping[str, object]] | None = None,
    bioactivity_summaries: Sequence[Mapping[str, object]] | None = None,
    compounds: Sequence[Mapping[str, object]] | None = None,
    chembl_aids: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Build analysis-ready `derived.pubchem_bioaffinity` rows (ADR 0104).

    Combines version-pinned `pubchem.bioactivities` (joined to
    `bioactivity_compound_links` and `bioactivity_target_links`) and/or bulk
    `pubchem.bioactivity_summaries`, optionally enriched with `pubchem.compounds`
    structure and descriptor fields. Row-level targets override assay-level
    target lists so multi-target assays never trigger Cartesian duplication.

    Args:
        bioactivities: Rows from `pubchem.bioactivities`, if present.
        compound_links: Rows from `pubchem.bioactivity_compound_links`, if present.
        target_links: Rows from `pubchem.bioactivity_target_links`, if present.
        bioactivity_summaries: Rows from `pubchem.bioactivity_summaries`, if present.
        compounds: Optional rows from `pubchem.compounds` for SMILES/descriptors.
        chembl_aids: Optional extra AIDs to flag as ChEMBL duplicates.

    Returns:
        Deterministically sorted rows ready for `derived.pubchem_bioaffinity`.
    """
    comp_by_cid = _compound_lookup(compounds)
    targets_by_assay = _target_lookup(target_links)
    cids_by_bio_id: dict[str, list[str]] = {}
    if compound_links is not None:
        for link in compound_links:
            cids_by_bio_id.setdefault(str(link["bioactivity_id"]), []).append(
                str(link["cid"])
            )
        for cid_list in cids_by_bio_id.values():
            cid_list.sort()

    out: list[dict[str, object]] = []
    if bioactivities is not None:
        for row in bioactivities:
            out.extend(
                _bioactivity_csv_to_analysis_rows(
                    row,
                    cids_by_bio_id=cids_by_bio_id,
                    targets_by_assay=targets_by_assay,
                    comp_by_cid=comp_by_cid,
                    chembl_aids=chembl_aids,
                )
            )
    if bioactivity_summaries is not None:
        out.extend(
            _bioactivity_summary_to_analysis_row(
                row, comp_by_cid=comp_by_cid, chembl_aids=chembl_aids
            )
            for row in bioactivity_summaries
        )
    out.sort(key=lambda item: str(item["_id"]))
    return out


def _bioactivity_csv_to_analysis_rows(
    row: Mapping[str, object],
    *,
    cids_by_bio_id: Mapping[str, list[str]],
    targets_by_assay: Mapping[tuple[str, int, int], list[tuple[str, str | None]]],
    comp_by_cid: Mapping[str, Mapping[str, object]],
    chembl_aids: frozenset[str],
) -> list[dict[str, object]]:
    bio_id = str(row["_id"])
    aid = str(row["aid"])
    version = int(str(row["version"]))
    revision = int(str(row["revision"]))
    result_tag = int(str(row["result_tag"]))
    sid = str(row["sid"])
    source_name = str(row["source_name"])
    raw_dsn = row.get("source_dsn")
    source_dsn = None if raw_dsn is None else str(raw_dsn)
    assay_comment = (
        None if row.get("assay_comment") is None else str(row["assay_comment"])
    )
    extracted = extract_bioaffinity_from_assay_row(
        str(row["result_values"]),
        str(row.get("result_metadata") or "{}"),
        assay_comment=assay_comment,
    )
    assay_targets = targets_by_assay.get((aid, version, revision), ())
    target_acc, target_name, target_count, target_resolution = _resolve_targets(
        extracted, assay_targets
    )
    is_chembl = _is_chembl_row(source_name, source_dsn, aid, chembl_aids)
    cids = cids_by_bio_id.get(bio_id) or [None]
    rows: list[dict[str, object]] = []
    for cid in cids:
        cid_suffix = "none" if cid is None else cid
        comp = None if cid is None else comp_by_cid.get(cid)
        rows.append(
            {
                "_id": (
                    f"derived.pubchem_bioaffinity:csv:{aid}:{version}.{revision}:"
                    f"{result_tag}:{cid_suffix}"
                ),
                "_public_on": row["_public_on"],
                "_public_precision": str(row["_public_precision"]),
                "record_origin": "assay_csv",
                "bioactivity_id": bio_id,
                "aid": aid,
                "version": version,
                "revision": revision,
                "result_tag": result_tag,
                "sid": sid,
                "cid": cid,
                "source_name": source_name,
                "source_dsn": source_dsn,
                "assay_name": row.get("assay_name"),
                "assay_source_id": row.get("assay_source_id"),
                "assay_method": row.get("assay_method"),
                "assay_description": row.get("assay_description"),
                "assay_protocol": row.get("assay_protocol"),
                "assay_comment": assay_comment,
                "activity_outcome": row.get("activity_outcome"),
                "activity_score": row.get("activity_score"),
                "activity_type": extracted.activity_type,
                "activity_relation": extracted.activity_relation,
                "activity_value": extracted.activity_value,
                "activity_unit": extracted.activity_unit,
                "activity_value_um": extracted.activity_value_um,
                "p_activity": extracted.p_activity,
                "target_accession": target_acc,
                "target_name": target_name,
                "target_gene_id": None,
                "target_tax_id": None,
                "target_chembl_id": extracted.target_chembl_id,
                "target_type": extracted.target_type,
                "target_confidence": extracted.target_confidence,
                "target_count": target_count,
                "target_resolution": target_resolution,
                "pmid": extracted.pmid,
                "pdb_id": extracted.pdb_id,
                "data_validity_comment": extracted.data_validity_comment,
                "comment": row.get("comment"),
                "activity_url": row.get("activity_url"),
                "depositor_smiles": row.get("depositor_smiles"),
                "is_chembl_duplicate": is_chembl,
                **_compound_bio_fields(comp),
                "_license": str(row["_license"]),
                "_license_rule": row["_license_rule"],
            }
        )
    return rows


def _bioactivity_summary_to_analysis_row(
    row: Mapping[str, object],
    *,
    comp_by_cid: Mapping[str, Mapping[str, object]],
    chembl_aids: frozenset[str],
) -> dict[str, object]:
    bio_id = str(row["_id"])
    aid = str(row["aid"])
    sid = str(row["sid"])
    row_index = int(str(row["row_index"]))
    raw_cid = row.get("cid")
    cid = None if raw_cid is None else str(raw_cid)
    source_name = str(row["source_name"])
    raw_dsn = row.get("source_dsn")
    source_dsn = None if raw_dsn is None else str(raw_dsn)
    assay_comment = (
        None if row.get("assay_comment") is None else str(row["assay_comment"])
    )
    t_chembl, c_name, t_type, t_conf = _extract_chembl_comment_metadata(assay_comment)
    val_um = _as_float(row.get("activity_value_um"))
    unit_raw = _as_str(row.get("activity_unit"))
    unit, _ = normalize_molar_unit(unit_raw)
    if unit is None and val_um is not None:
        unit = "uM"
    raw_acc = _as_str(row.get("target_accession"))
    pdb_id = _extract_pdb_id({}, raw_acc)
    target_count = 1 if raw_acc is not None else 0
    is_chembl = _is_chembl_row(source_name, source_dsn, aid, chembl_aids)
    comp = None if cid is None else comp_by_cid.get(cid)
    return {
        "_id": f"derived.pubchem_bioaffinity:bulk:{aid}:{sid}:{row_index}",
        "_public_on": row["_public_on"],
        "_public_precision": str(row["_public_precision"]),
        "record_origin": "bulk_summary",
        "bioactivity_id": bio_id,
        "aid": aid,
        "version": None,
        "revision": None,
        "result_tag": row_index,
        "sid": sid,
        "cid": cid,
        "source_name": source_name,
        "source_dsn": source_dsn,
        "assay_name": row.get("assay_name"),
        "assay_source_id": row.get("assay_source_id"),
        "assay_method": row.get("assay_method"),
        "assay_description": row.get("assay_description"),
        "assay_protocol": row.get("assay_protocol"),
        "assay_comment": assay_comment,
        "activity_outcome": row.get("activity_outcome"),
        "activity_score": None,
        "activity_type": row.get("activity_name"),
        "activity_relation": _clean_relation(_as_str(row.get("activity_qualifier"))),
        "activity_value": val_um,
        "activity_unit": unit,
        "activity_value_um": val_um,
        "p_activity": compute_p_activity(val_um),
        "target_accession": raw_acc,
        "target_name": c_name,
        "target_gene_id": row.get("target_gene_id"),
        "target_tax_id": row.get("tax_id"),
        "target_chembl_id": t_chembl,
        "target_type": t_type,
        "target_confidence": t_conf,
        "target_count": target_count,
        "target_resolution": "bulk_row",
        "pmid": row.get("pmid"),
        "pdb_id": pdb_id,
        "data_validity_comment": None,
        "comment": None,
        "activity_url": None,
        "depositor_smiles": None,
        "is_chembl_duplicate": is_chembl,
        **_compound_bio_fields(comp),
        "_license": str(row["_license"]),
        "_license_rule": row["_license_rule"],
    }


def build_compound_annotation_rows(
    annotations: Sequence[Mapping[str, object]],
    links: Sequence[Mapping[str, object]],
    *,
    compounds: Sequence[Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Build analysis-ready `derived.pubchem_compound_annotations` rows (ADR 0104).

    Joins `pubchem.annotations` to `pubchem.annotation_compound_links`, runs
    `parse_annotation_value` (version 2), flags whether a `(Complete)` sibling exists
    for each `(cid, base_heading, heading_type)` group, and optionally attaches
    `pubchem.compounds` structure and descriptor columns.

    Args:
        annotations: Rows from `pubchem.annotations`.
        links: Rows from `pubchem.annotation_compound_links`.
        compounds: Optional rows from `pubchem.compounds`.

    Returns:
        Deterministically sorted rows ready for `derived.pubchem_compound_annotations`.
    """
    ann_by_id: dict[str, Mapping[str, object]] = {
        str(row["_id"]): row for row in annotations
    }
    comp_by_cid = _compound_lookup(compounds)

    complete_groups: set[tuple[str, str, str]] = set()
    for link in links:
        ann = ann_by_id.get(str(link["annotation_id"]))
        if ann is None:
            continue
        heading = str(ann["heading"])
        if heading.endswith(_COMPLETE_SUFFIX):
            base = heading[: -len(_COMPLETE_SUFFIX)]
            complete_groups.add((str(link["cid"]), str(ann["heading_type"]), base))

    out: list[dict[str, object]] = []
    for link in links:
        ann_id = str(link["annotation_id"])
        ann = ann_by_id.get(ann_id)
        if ann is None:
            continue
        cid = str(link["cid"])
        anid = int(str(ann["anid"]))
        heading = str(ann["heading"])
        heading_type = str(ann["heading_type"])
        is_complete = heading.endswith(_COMPLETE_SUFFIX)
        base_heading = heading[: -len(_COMPLETE_SUFFIX)] if is_complete else heading
        has_complete = (cid, heading_type, base_heading) in complete_groups
        raw_dsn = ann.get("source_dsn")
        dsn = None if raw_dsn is None else str(raw_dsn)
        value_text = str(ann["value_text"])
        parsed = parse_annotation_value(heading, value_text, source_dsn=dsn)
        comp = comp_by_cid.get(cid)
        encoded_heading = quote(heading, safe="-._~")
        out.append(
            {
                "_id": (
                    f"derived.pubchem_compound_annotation:{cid}:{anid}:"
                    f"{heading_type}:{encoded_heading}"
                ),
                "_public_on": ann["_public_on"],
                "_public_precision": str(ann["_public_precision"]),
                "cid": cid,
                "annotation_id": ann_id,
                "anid": anid,
                "heading": heading,
                "base_heading": base_heading,
                "heading_type": heading_type,
                "is_complete_variant": is_complete,
                "has_complete_sibling": has_complete,
                "source_name": str(ann["source_name"]),
                "source_dsn": dsn,
                "source_id": ann.get("source_id"),
                "annotation_name": ann.get("name"),
                "url": ann.get("url"),
                "external_table_name": ann.get("external_table_name"),
                "is_pointer": bool(ann["is_pointer"]),
                "endpoint": parsed.endpoint,
                "parsed_value": parsed.value,
                "parsed_value_high": parsed.value_high,
                "parsed_unit": parsed.unit,
                "parsed_relation": parsed.relation,
                "temperature_c": parsed.temperature_c,
                "parsed_text": parsed.text_value,
                "item_count": parsed.item_count,
                "parser_rule": parsed.parser_rule,
                "value_text": value_text,
                "smiles": None if comp is None else comp.get("smiles"),
                "connectivity_smiles": (
                    None if comp is None else comp.get("connectivity_smiles")
                ),
                "inchikey": None if comp is None else comp.get("inchikey"),
                "molecular_formula": (
                    None if comp is None else comp.get("molecular_formula")
                ),
                "molecular_weight": (
                    None if comp is None else comp.get("molecular_weight")
                ),
                "exact_mass": None if comp is None else comp.get("exact_mass"),
                "xlogp": None if comp is None else comp.get("xlogp"),
                "tpsa": None if comp is None else comp.get("tpsa"),
                "complexity": None if comp is None else comp.get("complexity"),
                "charge": None if comp is None else comp.get("charge"),
                "h_bond_donor_count": (
                    None if comp is None else comp.get("h_bond_donor_count")
                ),
                "h_bond_acceptor_count": (
                    None if comp is None else comp.get("h_bond_acceptor_count")
                ),
                "rotatable_bond_count": (
                    None if comp is None else comp.get("rotatable_bond_count")
                ),
                "heavy_atom_count": (
                    None if comp is None else comp.get("heavy_atom_count")
                ),
                "covalent_unit_count": (
                    None if comp is None else comp.get("covalent_unit_count")
                ),
                "_license": str(ann["_license"]),
                "_license_rule": ann["_license_rule"],
            }
        )
    out.sort(key=lambda item: str(item["_id"]))
    return out

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Live Python-to-GitHub source reference resolver for `provsnap inspect`.

Uses `inspect.getsourcefile` and `inspect.getsourcelines` at runtime to map
built-in transform IDs, PubChem annotation parser rules, and BioAssay field
derivation steps to their exact repository path and `#Lstart-Lend` line range
on GitHub.
"""

import inspect
from collections.abc import Mapping
from pathlib import Path
from types import FunctionType, MethodType, ModuleType
from typing import Final

import provsnap
from provsnap._core import pubchem_analysis, pubchem_parsers
from provsnap._core.inspecting import CodeRef
from provsnap._engine import deriving
from provsnap.sources.pubchem import adapter as pubchem_adapter

__all__ = [
    "DEFAULT_REPO_URL",
    "default_source_base_url",
    "resolve_code_refs",
]

DEFAULT_REPO_URL: Final = "https://github.com/scienting/provsnap"
"""Canonical GitHub repository URL for provsnap source links."""

_MODULES: Final[Mapping[str, ModuleType]] = {
    "provsnap._core.pubchem_analysis": pubchem_analysis,
    "provsnap._core.pubchem_parsers": pubchem_parsers,
    "provsnap._engine.deriving": deriving,
    "provsnap.sources.pubchem.adapter": pubchem_adapter,
}

_SPECS: Final[tuple[tuple[str, str, str, str], ...]] = (
    # Transforms
    (
        "tx:pubchem.normalize",
        "PubchemAdapter.normalize",
        "provsnap.sources.pubchem.adapter",
        "PubchemAdapter.normalize",
    ),
    (
        "tx:provsnap.pubchem_compound_annotations",
        "build_compound_annotation_rows",
        "provsnap._core.pubchem_analysis",
        "build_compound_annotation_rows",
    ),
    (
        "tx:provsnap.pubchem_bioaffinity_table",
        "build_bioaffinity_rows",
        "provsnap._core.pubchem_analysis",
        "build_bioaffinity_rows",
    ),
    (
        "tx:provsnap.pubchem_parse_annotations",
        "parse_annotation_value",
        "provsnap._core.pubchem_parsers",
        "parse_annotation_value",
    ),
    (
        "tx:provsnap.pubchem_merge_compounds",
        "merge_annotations_by_compound",
        "provsnap._core.pubchem_parsers",
        "merge_annotations_by_compound",
    ),
    (
        "tx:provsnap.chembl_pubchem_dedup",
        "flag_chembl_duplicates",
        "provsnap._core.pubchem_parsers",
        "flag_chembl_duplicates",
    ),
    (
        "tx:provsnap.license_filter",
        "_license_mask",
        "provsnap._engine.deriving",
        "_license_mask",
    ),
    (
        "tx:provsnap.date_window",
        "_window_mask",
        "provsnap._engine.deriving",
        "_window_mask",
    ),
    # BioAssay and compound-join derivation helpers
    (
        "step:bio.activity",
        "extract_bioaffinity_from_assay_row",
        "provsnap._core.pubchem_analysis",
        "extract_bioaffinity_from_assay_row",
    ),
    (
        "step:bio.p_activity",
        "compute_p_activity",
        "provsnap._core.pubchem_analysis",
        "compute_p_activity",
    ),
    (
        "step:bio.target",
        "_resolve_targets",
        "provsnap._core.pubchem_analysis",
        "_resolve_targets",
    ),
    (
        "step:bio.compound",
        "_compound_bio_fields",
        "provsnap._core.pubchem_analysis",
        "_compound_bio_fields",
    ),
    (
        "step:ann.compound",
        "build_compound_annotation_rows",
        "provsnap._core.pubchem_analysis",
        "build_compound_annotation_rows",
    ),
    # Annotation parser rules (exact or prefix match)
    (
        "rule:solubility",
        "_parse_solubility",
        "provsnap._core.pubchem_parsers",
        "_parse_solubility",
    ),
    ("rule:logp", "_parse_logp", "provsnap._core.pubchem_parsers", "_parse_logp"),
    ("rule:logs", "_parse_logs", "provsnap._core.pubchem_parsers", "_parse_logs"),
    (
        "rule:hydrophobicity",
        "_parse_hydrophobicity",
        "provsnap._core.pubchem_parsers",
        "_parse_hydrophobicity",
    ),
    ("rule:pka", "_parse_pka", "provsnap._core.pubchem_parsers", "_parse_pka"),
    ("rule:caco2", "_parse_caco2", "provsnap._core.pubchem_parsers", "_parse_caco2"),
    (
        "rule:temperature",
        "_parse_temperature_heading",
        "provsnap._core.pubchem_parsers",
        "_parse_temperature_heading",
    ),
    (
        "rule:density",
        "_parse_density",
        "provsnap._core.pubchem_parsers",
        "_parse_density",
    ),
    (
        "rule:vapor_pressure",
        "_parse_vapor_pressure",
        "provsnap._core.pubchem_parsers",
        "_parse_vapor_pressure",
    ),
    (
        "rule:refractive_index",
        "_parse_refractive_index",
        "provsnap._core.pubchem_parsers",
        "_parse_refractive_index",
    ),
    (
        "rule:vapor_density",
        "_parse_vapor_density",
        "provsnap._core.pubchem_parsers",
        "_parse_vapor_density",
    ),
    ("rule:henry", "_parse_henry", "provsnap._core.pubchem_parsers", "_parse_henry"),
    (
        "rule:surface_tension",
        "_parse_surface_tension",
        "provsnap._core.pubchem_parsers",
        "_parse_surface_tension",
    ),
    (
        "rule:viscosity",
        "_parse_viscosity",
        "provsnap._core.pubchem_parsers",
        "_parse_viscosity",
    ),
    (
        "rule:optical_rotation",
        "_parse_optical_rotation",
        "provsnap._core.pubchem_parsers",
        "_parse_optical_rotation",
    ),
    ("rule:ph", "_parse_ph", "provsnap._core.pubchem_parsers", "_parse_ph"),
    (
        "rule:ionization_potential",
        "_parse_ionization_potential",
        "provsnap._core.pubchem_parsers",
        "_parse_ionization_potential",
    ),
    (
        "rule:ionization_efficiency",
        "_parse_ionization_efficiency",
        "provsnap._core.pubchem_parsers",
        "_parse_ionization_efficiency",
    ),
    ("rule:heat", "_parse_heat", "provsnap._core.pubchem_parsers", "_parse_heat"),
    (
        "rule:acid_value",
        "_parse_acid_value",
        "provsnap._core.pubchem_parsers",
        "_parse_acid_value",
    ),
    (
        "rule:evaporation_rate",
        "_parse_evaporation_rate",
        "provsnap._core.pubchem_parsers",
        "_parse_evaporation_rate",
    ),
    (
        "rule:explosive_limit",
        "_parse_explosive_limit",
        "provsnap._core.pubchem_parsers",
        "_parse_explosive_limit",
    ),
    ("rule:ccs", "_parse_ccs", "provsnap._core.pubchem_parsers", "_parse_ccs"),
    ("rule:kovats", "_parse_kovats", "provsnap._core.pubchem_parsers", "_parse_kovats"),
    (
        "rule:odor_threshold",
        "_parse_odor_threshold",
        "provsnap._core.pubchem_parsers",
        "_parse_odor_threshold",
    ),
    (
        "rule:protein_binding",
        "_parse_protein_binding",
        "provsnap._core.pubchem_parsers",
        "_parse_protein_binding",
    ),
    (
        "rule:half_life",
        "_parse_half_life",
        "provsnap._core.pubchem_parsers",
        "_parse_half_life",
    ),
    ("rule:ade", "_parse_ade", "provsnap._core.pubchem_parsers", "_parse_ade"),
    ("rule:bcf", "_parse_bcf", "provsnap._core.pubchem_parsers", "_parse_bcf"),
    ("rule:koc", "_parse_koc", "provsnap._core.pubchem_parsers", "_parse_koc"),
    (
        "rule:toxicity.dilirank",
        "_parse_dili",
        "provsnap._core.pubchem_parsers",
        "_parse_dili",
    ),
    (
        "rule:toxicity.black_box",
        "_parse_black_box",
        "provsnap._core.pubchem_parsers",
        "_parse_black_box",
    ),
    (
        "rule:toxicity.carcinogen",
        "_parse_carcinogen",
        "provsnap._core.pubchem_parsers",
        "_parse_carcinogen",
    ),
    (
        "rule:toxicity.nfpa",
        "_parse_nfpa",
        "provsnap._core.pubchem_parsers",
        "_parse_nfpa",
    ),
    ("rule:toxicity.oel", "_parse_oel", "provsnap._core.pubchem_parsers", "_parse_oel"),
    (
        "rule:toxicity.epa_benchmark",
        "_parse_epa_benchmark",
        "provsnap._core.pubchem_parsers",
        "_parse_epa_benchmark",
    ),
    (
        "rule:toxicity",
        "_parse_toxicity",
        "provsnap._core.pubchem_parsers",
        "_parse_toxicity",
    ),
    (
        "rule:clinical.max_phase",
        "_parse_max_phase",
        "provsnap._core.pubchem_parsers",
        "_parse_max_phase",
    ),
    (
        "rule:identifier.pdb_id",
        "_parse_pdbe_structure",
        "provsnap._core.pubchem_parsers",
        "_parse_pdbe_structure",
    ),
    (
        "rule:identifier.pdb_ligand",
        "_parse_pdbe_ligand",
        "provsnap._core.pubchem_parsers",
        "_parse_pdbe_ligand",
    ),
    (
        "rule:identifier.atc",
        "_parse_atc",
        "provsnap._core.pubchem_parsers",
        "_parse_atc",
    ),
    (
        "rule:identifier.drugbank",
        "_parse_drugbank_id",
        "provsnap._core.pubchem_parsers",
        "_parse_drugbank_id",
    ),
    (
        "rule:identifier.pharmgkb",
        "_parse_pharmgkb_id",
        "provsnap._core.pubchem_parsers",
        "_parse_pharmgkb_id",
    ),
    (
        "rule:identifier.drugcentral",
        "_parse_drugcentral_id",
        "provsnap._core.pubchem_parsers",
        "_parse_drugcentral_id",
    ),
    (
        "rule:identifier",
        "_parse_identifier",
        "provsnap._core.pubchem_parsers",
        "_parse_identifier",
    ),
    (
        "rule:categorical",
        "_parse_categorical",
        "provsnap._core.pubchem_parsers",
        "_parse_categorical",
    ),
    (
        "rule:pointer.external_table",
        "parse_annotation_value",
        "provsnap._core.pubchem_parsers",
        "parse_annotation_value",
    ),
    (
        "rule:unparsed",
        "parse_annotation_value",
        "provsnap._core.pubchem_parsers",
        "parse_annotation_value",
    ),
)


def _package_root() -> Path:
    return Path(provsnap.__file__).resolve().parent


def default_source_base_url() -> str:
    """Return the GitHub blob base URL for the active git ref or `main`."""
    ref = "main"
    repo_root = _package_root().parent.parent
    git_head = repo_root / ".git" / "HEAD"
    if git_head.is_file():
        head_text = git_head.read_text(encoding="utf-8").strip()
        if head_text.startswith("ref: refs/heads/"):
            branch = head_text.removeprefix("ref: refs/heads/").strip()
            if branch:
                ref = branch
    return f"{DEFAULT_REPO_URL}/blob/{ref}"


def _resolve_attr(module_name: str, attr_path: str) -> object | None:
    obj: object | None = _MODULES.get(module_name)
    if obj is None:
        return None
    for part in attr_path.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def _code_ref_for(
    label: str, obj: object, pkg_root: Path, base_url: str
) -> CodeRef | None:
    if not isinstance(obj, FunctionType | MethodType):
        return None
    try:
        src_file = inspect.getsourcefile(obj)
        lines, start = inspect.getsourcelines(obj)
    except (OSError, TypeError):
        return None
    if src_file is None:
        return None
    try:
        rel_pkg = Path(src_file).resolve().relative_to(pkg_root).as_posix()
    except ValueError:
        return None
    repo_path = f"src/provsnap/{rel_pkg}"
    end = start + len(lines) - 1
    url = f"{base_url.rstrip('/')}/{repo_path}#L{start}-L{end}"
    return CodeRef(
        label=label,
        path=repo_path,
        start_line=start,
        end_line=end,
        url=url,
    )


def resolve_code_refs(source_url: str | None = None) -> Mapping[str, CodeRef]:
    """Resolve live GitHub source links for transforms, rules, and steps."""
    base_url = source_url if source_url is not None else default_source_base_url()
    pkg_root = _package_root()
    refs: dict[str, CodeRef] = {}
    for key, label, module_name, attr_path in _SPECS:
        obj = _resolve_attr(module_name, attr_path)
        if obj is None:
            continue
        ref = _code_ref_for(label, obj, pkg_root, base_url)
        if ref is not None:
            refs[key] = ref
    return refs

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The docs site covers every page once, and the docs speak as "we".

Zensical builds a page that the navigation leaves out without a warning, so
these tests make an orphan page, or an ADR missing from its index, fail. The
documentation speaks for the project in the first person plural, so a phrase
that names the project or its owner in the third person fails too.
"""

import importlib.util
import io
import json
import re
import tomllib
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pyarrow.parquet as pq
import pytest

import provsnap
from provsnap._core.licensing import read_registry
from provsnap._core.recipe import (
    AdapterDeclarations,
    AnnotationLabels,
    Listed,
    SourceRow,
    annotation_labels,
    normalize_recipe,
    parse_recipe,
)
from provsnap.cli.app import run as cli_run
from provsnap.cli.output import Printer
from provsnap.sources.chembl import ChemblAdapter
from provsnap.sources.fixture import FixtureAdapter
from provsnap.sources.huggingface import HuggingfaceAdapter
from provsnap.sources.pubchem import PubchemAdapter
from provsnap.sources.rcsb import RcsbAdapter

ROOT = Path(__file__).resolve().parents[2]
"""The repository root."""

DOCS = ROOT / "docs"
"""The docs directory."""

_ADR = re.compile(r"[0-9]{4}-[a-z0-9-]+\.md")
_INDEX_ROW = re.compile(
    r"\| \[([0-9]{4})\]\(([^)]+)\) \| ([^|]+) \| ([^|]+) \| ([^|]+) \|"
)
_THIRD_PERSON = re.compile(
    r"(?<!\")\b(?:the project's owner|the owner"
    r"|the project (?:chose|decided|has chosen))\b",
    re.IGNORECASE,
)


def _entries(nav: list[object]) -> Iterator[str]:
    """Yield every page path in a navigation tree, in order."""
    for entry in nav:
        if isinstance(entry, str):
            yield entry
        elif isinstance(entry, dict):
            for value in entry.values():
                yield from _entries(value if isinstance(value, list) else [value])


def _navigation() -> list[str]:
    config = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))
    return list(_entries(config["project"]["nav"]))


def _adrs() -> list[Path]:
    return sorted(
        path for path in (DOCS / "adr").iterdir() if _ADR.fullmatch(path.name)
    )


def _title(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("\n", 1)[0]


def test_the_navigation_lists_every_page_once() -> None:
    """Each Markdown file under `docs/` is in the navigation exactly once."""
    navigation = _navigation()
    pages = sorted(path.relative_to(DOCS).as_posix() for path in DOCS.rglob("*.md"))
    assert sorted(navigation) == pages


def test_the_navigation_lists_each_record_once_in_number_order_within_its_area() -> (
    None
):
    """Every record is listed once, in number order within its area, template last.

    A record added after the first series takes the next unused number, so an
    area's records need not be contiguous, and only their order within the area
    is fixed.
    """
    config = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))
    section = next(
        entry["Architecture Decisions"]
        for entry in config["project"]["nav"]
        if isinstance(entry, dict) and "Architecture Decisions" in entry
    )
    areas = [next(iter(item.values())) for item in section if isinstance(item, dict)]
    for area in areas:
        assert area == sorted(area), area
    records = [entry for entry in _navigation() if _ADR.fullmatch(entry[4:])]
    names = [path.name for path in _adrs() if not path.name.startswith("0000")]
    assert records[-1] == "adr/0000-template.md"
    assert sorted(records[:-1]) == [f"adr/{name}" for name in names]


def test_every_record_is_titled_by_its_number() -> None:
    """A record's first line is `# ADR NNNN: ...`, with its file's number."""
    for path in _adrs():
        if path.name != "0000-template.md":
            assert _title(path).startswith(f"# ADR {path.name[:4]}: "), path.name


def test_the_index_lists_every_record_with_its_title() -> None:
    """The ADR index has one row per record, in order, with its title and area."""
    index = (DOCS / "adr" / "index.md").read_text(encoding="utf-8")
    rows = [match.groups() for match in _INDEX_ROW.finditer(index)]
    records = [path for path in _adrs() if not path.name.startswith("0000")]
    assert [(number, link) for number, link, *_ in rows] == [
        (path.name[:4], path.name) for path in records
    ]
    for (_, _, title, area, _), path in zip(rows, records, strict=True):
        assert _title(path) == f"# ADR {path.name[:4]}: {title}", path.name
        assert area.strip(), path.name


def _markdown() -> Iterator[Path]:
    yield ROOT / "README.md"
    yield ROOT / "CONTRIBUTING.md"
    yield from DOCS.rglob("*.md")
    yield from (ROOT / "tests").rglob("README.md")


def test_the_documentation_speaks_as_we() -> None:
    """No Markdown file names the project or its owner in the third person."""
    found = [
        f"{path.relative_to(ROOT)}: {match.group()}"
        for path in _markdown()
        for match in _THIRD_PERSON.finditer(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def _shipped_annotation_labels() -> AnnotationLabels:
    reg_bytes = (ROOT / "src" / "provsnap" / "licenses" / "registry.toml").read_bytes()
    registry, reference = read_registry(reg_bytes)
    return annotation_labels(registry, reference)


def test_every_recipe_example_in_user_guides_normalizes() -> None:
    """Every TOML recipe block in user guides parses and normalizes cleanly."""
    declared = {}
    for cls in (RcsbAdapter, PubchemAdapter, ChemblAdapter, HuggingfaceAdapter):
        inst = cls()
        declared[inst.id] = AdapterDeclarations(
            id=inst.id,
            hosts=inst.hosts,
            ceilings=inst.ceilings,
            normalize_version=inst.normalize_version,
            record_sets=inst.record_sets,
            selection=inst.selection,
        )
    listed = Listed(
        chembl_src_ids=("1", "37"),
        pubchem_sources=(
            SourceRow(dsn="11933", name="Hazardous Substances Data Bank (HSDB)"),
            SourceRow(dsn="30850", name="SangsterLogP"),
            SourceRow(dsn="ChEMBL", name="ChEMBL"),
            SourceRow(dsn="15308", name="DrugCentral"),
            SourceRow(dsn="23819", name="NORMAN Suspect List Exchange"),
            SourceRow(dsn="24584", name="FDA Liver Toxicity Knowledge Base (LTKB)"),
            SourceRow(dsn="BindingDB", name="BindingDB"),
            SourceRow(dsn="12011", name="Protein Data Bank in Europe (PDBe)"),
        ),
    )
    labels = _shipped_annotation_labels()
    guides = [DOCS / "quickstart.md", *sorted((DOCS / "guides").glob("*.md"))]
    toml_block = re.compile(r"```toml\n(.*?)```", re.DOTALL)
    checked = 0
    for guide in guides:
        for match in toml_block.finditer(guide.read_text(encoding="utf-8")):
            recipe = parse_recipe(match.group(1).encode("utf-8"))
            normalize_recipe(
                recipe, {}, labels=labels, declared=declared, listed=listed
            )
            checked += 1
    assert checked >= 5


def test_every_starter_recipe_in_examples_normalizes_and_fixture_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every `examples/*.toml` normalizes cleanly, and `fixture-offline.toml` runs."""
    declared = {}
    for cls in (
        RcsbAdapter,
        PubchemAdapter,
        ChemblAdapter,
        HuggingfaceAdapter,
        FixtureAdapter,
    ):
        inst = cls()
        declared[inst.id] = AdapterDeclarations(
            id=inst.id,
            hosts=inst.hosts,
            ceilings=inst.ceilings,
            normalize_version=inst.normalize_version,
            record_sets=inst.record_sets,
            selection=inst.selection,
        )
    listed = Listed(
        chembl_src_ids=("1", "37"),
        pubchem_sources=(
            SourceRow(dsn="11933", name="Hazardous Substances Data Bank (HSDB)"),
            SourceRow(dsn="30850", name="SangsterLogP"),
            SourceRow(dsn="ChEMBL", name="ChEMBL"),
            SourceRow(dsn="15308", name="DrugCentral"),
            SourceRow(dsn="23819", name="NORMAN Suspect List Exchange"),
            SourceRow(dsn="24584", name="FDA Liver Toxicity Knowledge Base (LTKB)"),
            SourceRow(dsn="BindingDB", name="BindingDB"),
            SourceRow(dsn="12011", name="Protein Data Bank in Europe (PDBe)"),
        ),
    )
    labels = _shipped_annotation_labels()
    examples_dir = ROOT / "examples"
    recipes = sorted(examples_dir.glob("*.toml"))
    assert len(recipes) >= 6
    for recipe_path in recipes:
        recipe = parse_recipe(recipe_path.read_bytes())
        normalize_recipe(recipe, {}, labels=labels, declared=declared, listed=listed)

    monkeypatch.setenv("PROVSNAP_HOME", str(tmp_path / "store"))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    lock_path = tmp_path / "fixture.lock"
    locked = provsnap.lock(examples_dir / "fixture-offline.toml", output=lock_path)
    assert provsnap.verify(lock_path, expect_id=locked.snapshot_id).ok
    report = provsnap.licenses(lock_path)
    assert report.snapshot_id == locked.snapshot_id
    out_dir = tmp_path / "export"
    exported = provsnap.export(lock_path, out_dir, paper_kit=True)
    assert exported.references_path == out_dir / "references.bib"
    assert exported.data_availability_path == out_dir / "data_availability.md"

    spec = importlib.util.spec_from_file_location(
        "walkthrough_offline", examples_dir / "walkthrough_offline.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary = module.run_walkthrough(tmp_path / "walkthrough")
    assert summary["snapshot_id"] == locked.snapshot_id
    assert summary["synced_source"] == "bundle"


def test_offline_pubchem_example_bundle_syncs_derives_and_inspects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Committed `examples/offline-pubchem/` is strictly public-domain and runnable."""
    demo_dir = ROOT / "examples" / "offline-pubchem"
    recipe_path = demo_dir / "recipe.toml"
    raw_lock = demo_dir / "raw.lock"
    bundle_zip = demo_dir / "raw.bundle.zip"

    # 1. Recipe normalizes cleanly using license labels (no depositor hardcoding).
    recipe = parse_recipe(recipe_path.read_bytes())
    normalize_recipe(recipe, {}, labels=_shipped_annotation_labels())

    # 2. Bundle holds zero raw HTTP blobs and strictly public-domain Parquet rows.
    allowed = {"CC0-1.0", "LicenseRef-us-government-public-domain"}
    with zipfile.ZipFile(bundle_zip) as zf:
        names = zf.namelist()
        assert not any(name.startswith("blobs/") for name in names)
        for name in names:
            if name.endswith(".parquet"):
                pf = pq.ParquetFile(
                    io.BytesIO(zf.read(name)),
                    pre_buffer=False,
                    page_checksum_verification=True,
                )
                for batch in pf.iter_batches(use_threads=False):
                    assert set(batch.column("_license").to_pylist()).issubset(allowed)

    # 3. Sync, verify, derive, inspect with HTML output, and export offline.
    monkeypatch.setenv("PROVSNAP_HOME", str(tmp_path / "store"))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))

    synced = provsnap.sync(raw_lock, from_bundle=bundle_zip)
    assert synced.source == "bundle"
    assert provsnap.verify(raw_lock).ok
    assert provsnap.licenses(raw_lock).verdict == "ok"

    ann_lock = tmp_path / "ann.lock"
    provsnap.derive(
        raw_lock,
        transform="pubchem_compound_annotations",
        output=ann_lock,
    )
    bio_lock = tmp_path / "bio.lock"
    provsnap.derive(
        raw_lock,
        transform="pubchem_bioaffinity_table",
        output=bio_lock,
    )

    env = {
        "PROVSNAP_HOME": str(tmp_path / "store"),
        "PROVSNAP_HOST_LOCKS": str(tmp_path / "host-locks"),
    }
    ann_html = tmp_path / "ann.html"
    out_ann, err_ann = io.StringIO(), io.StringIO()
    code_ann = cli_run(
        [
            "inspect",
            str(ann_lock),
            "--all",
            "--report-html",
            str(ann_html),
            "--json",
        ],
        printer=Printer(out_ann, err_ann),
        environ=env,
    )
    assert code_ann == 0, err_ann.getvalue()
    ann_payload = json.loads(out_ann.getvalue())["result"]
    assert ann_payload["verdict"] == "ok"
    assert ann_payload["parse_audits"][0]["parsed_rows"] > 0
    assert ann_payload["parse_audits"][0]["unparsed_rows"] > 0
    assert "<svg " in ann_html.read_text(encoding="utf-8")

    bio_html = tmp_path / "bio.html"
    out_bio, err_bio = io.StringIO(), io.StringIO()
    code_bio = cli_run(
        [
            "inspect",
            str(bio_lock),
            "--all",
            "--report-html",
            str(bio_html),
            "--json",
        ],
        printer=Printer(out_bio, err_bio),
        environ=env,
    )
    assert code_bio == 0, err_bio.getvalue()
    bio_payload = json.loads(out_bio.getvalue())["result"]
    assert bio_payload["verdict"] == "ok"
    assert bio_payload["bioaffinity_audits"][0]["with_p_activity"] > 0
    assert "<svg " in bio_html.read_text(encoding="utf-8")

    export_dir = tmp_path / "bio-parquet"
    exported = provsnap.export(bio_lock, export_dir, croissant=True, paper_kit=True)
    assert exported.croissant_path == export_dir / "croissant.json"
    assert exported.references_path == export_dir / "references.bib"

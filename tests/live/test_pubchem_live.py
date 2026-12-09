# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Live PubChem API tests exercising Spring 2027 benchmark recipes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import provsnap
from provsnap._core.reader import read_lock
from provsnap._core.selection import PubchemSource

COMPOUNDS_AND_ANNOTATIONS_RECIPE = """\
name = "spring2027-pubchem-license-box"
version = "1"

[[source]]
id = "pubchem"

[source.select]
headings = [
  { heading = "Caco2 Permeability", labels = ["CC-BY-NC-4.0"] },
]
linked_compounds = false

[source.select.compounds]
ids = ["2244", "3672"]
[[source.select.compounds.headings]]
heading = "LogP"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }
"""

ASSAYS_RECIPE = """\
name = "spring2027-pubchem-assays"
version = "1"

[[source]]
id = "pubchem"

[source.select.assays]
ids = ["1000", "66438"]
"""


def _run_witnesses(store: Path, lock_path: Path) -> None:
    tests_dir = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": tests_dir}
    storecheck = subprocess.run(  # noqa: S603 - fixed witness command
        [sys.executable, "-m", "storecheck", str(store)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert storecheck.returncode == 0, storecheck.stderr + storecheck.stdout
    tablecheck = subprocess.run(  # noqa: S603 - fixed witness command
        [sys.executable, "-m", "tablecheck", str(lock_path), str(store)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert tablecheck.returncode == 0, tablecheck.stderr + tablecheck.stdout


def test_live_pubchem_named_compounds_and_source_filtered_annotations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock, verify, and read real PubChem compounds and HSDB LogP annotations."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "compounds.toml"
    recipe.write_text(COMPOUNDS_AND_ANNOTATIONS_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "compounds.lock"

    result = provsnap.lock(recipe, output=lock_path)
    assert result.verdict == "ok-with-obligations"
    assert "attribution_required" in result.reason_codes

    report = provsnap.verify(lock_path, expect_id=result.snapshot_id)
    assert report.ok

    compounds = provsnap.read_table(result, "pubchem.compounds")
    assert compounds.column("cid").to_pylist() == ["2244", "3672"]
    assert set(compounds.column("_license").to_pylist()) == {
        "LicenseRef-us-government-public-domain"
    }
    # CSV preserves fractional Complexity (ADR 0035).
    complexities = compounds.column("complexity").to_pylist()
    assert all(isinstance(val, float) and val > 0 for val in complexities)

    annotations = provsnap.read_table(result, "pubchem.annotations")
    assert annotations.num_rows >= 2
    assert set(annotations.column("source_dsn").to_pylist()) == {"11933", "DrugBank"}
    assert set(annotations.column("_license").to_pylist()) == {
        "CC-BY-NC-4.0",
        "LicenseRef-us-government-public-domain",
    }

    links = provsnap.read_table(result, "pubchem.annotation_compound_links")
    assert links.num_rows >= 2

    parsed = read_lock(lock_path.read_bytes())
    src = parsed.content.sources[0]
    assert isinstance(src, PubchemSource)
    assert src.pin.kind == "rolling"

    _run_witnesses(store, lock_path)


def test_live_pubchem_version_pinned_bioassays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock, verify, and read version-pinned BioAssay CSV rows and links."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "assays.toml"
    recipe.write_text(ASSAYS_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "assays.lock"

    result = provsnap.lock(recipe, output=lock_path)
    report = provsnap.verify(lock_path, expect_id=result.snapshot_id)
    assert report.ok

    parsed = read_lock(lock_path.read_bytes())
    src = parsed.content.sources[0]
    assert isinstance(src, PubchemSource)
    assert src.select.options.assays is not None
    entries = src.select.options.assays.entries
    assert {e.aid for e in entries} == {"1000", "66438"}
    assert all(e.version >= 1 and e.revision >= 1 for e in entries)

    bioactivities = provsnap.read_table(result, "pubchem.bioactivities")
    assert bioactivities.num_rows >= 1
    assert set(bioactivities.column("aid").to_pylist()) <= {"1000", "66438"}

    comp_links = provsnap.read_table(result, "pubchem.bioactivity_compound_links")
    assert comp_links.num_rows >= 1

    _run_witnesses(store, lock_path)

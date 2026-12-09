# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Live RCSB PDB tests exercising Spring 2027 benchmark recipes."""

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import pytest

import provsnap
from provsnap._core.reader import read_lock

CURATED_RECIPE = """\
name = "spring2027-cadd-curated"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
ids = ["1HHB", "3HTB", "4HHB", "9ZPA"]
record_sets = ["entries", "polymer_entities", "ligands", "files"]
files = ["mmcif", "bcif"]
"""

WINDOW_RECIPE = """\
name = "spring2027-cadd-holdout"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries", "polymer_entities", "ligands"]

[source.select.public]
since = 2026-06-03
before = 2026-06-04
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


def test_live_rcsb_curated_cadd_complexes_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock, verify, and read curated entries with `mmcif` and `bcif` files."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "curated.toml"
    recipe.write_text(CURATED_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "curated.lock"

    result = provsnap.lock(recipe, output=lock_path)
    assert result.verdict == "ok"
    assert result.reason_codes == ()

    report = provsnap.verify(lock_path, expect_id=result.snapshot_id)
    assert report.ok

    entries = provsnap.read_table(result, "rcsb.entries")
    assert entries.column("pdb_id").to_pylist() == [
        "pdb_00003htb",
        "pdb_00004hhb",
        "pdb_00009zpa",
    ]
    assert set(entries.column("_license").to_pylist()) == {"CC0-1.0"}

    polymers = provsnap.read_table(result, "rcsb.polymer_entities")
    assert polymers.num_rows >= 4

    ligands = provsnap.read_table(result, "rcsb.ligands")
    comp_ids = set(ligands.column("comp_id").to_pylist())
    assert {"HEM", "JZ4", "A1C3N"} <= comp_ids

    files = provsnap.read_table(result, "rcsb.files")
    assert files.num_rows == 6
    assert set(files.column("file_kind").to_pylist()) == {"bcif", "mmcif"}

    parsed = read_lock(lock_path.read_bytes())
    assert parsed.content.sources[0].select.missing[0].id == "pdb_00001hhb"
    assert parsed.content.sources[0].select.missing[0].reason == "removed"

    _run_witnesses(store, lock_path)


def test_live_rcsb_post_cutoff_public_date_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discover real structures in a half-open public date window via Search API."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "window.toml"
    recipe.write_text(WINDOW_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "window.lock"

    result = provsnap.lock(recipe, output=lock_path)
    assert result.verdict == "ok"
    assert provsnap.verify(lock_path, expect_id=result.snapshot_id).ok

    parsed = read_lock(lock_path.read_bytes())
    window = parsed.content.sources[0].select.window
    assert window is not None
    assert window.closed is True
    assert window.since == "2026-06-03"
    assert window.before == "2026-06-04"

    entries = provsnap.read_table(result, "rcsb.entries")
    assert entries.num_rows >= 1
    assert "pdb_00009zpa" in entries.column("pdb_id").to_pylist()
    for pub_day in entries.column("_public_on").to_pylist():
        assert pub_day == dt.date(2026, 6, 3)

    _run_witnesses(store, lock_path)

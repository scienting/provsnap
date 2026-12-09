# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Live Hugging Face Hub tests exercising pinned dataset and model repos (ADR 0097)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import provsnap
from provsnap._core.reader import read_lock
from provsnap._core.selection import OtherSource

IRIS_SHA = "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d"
TINY_GPT2_SHA = "71034c5d8bde858ff824298bdedc65515b97d2b9"

IRIS_RECIPE = f"""\
name = "live-huggingface-iris"
version = "1"

[[source]]
id = "huggingface"
release = "{IRIS_SHA}"

[source.select]
ids = ["dataset:scikit-learn/iris"]
record_sets = ["repositories", "files"]
"""

TINY_GPT2_REPO_RECIPE = f"""\
name = "live-huggingface-tiny-gpt2"
version = "1"

[[source]]
id = "huggingface"
release = "{TINY_GPT2_SHA}"

[source.select]
ids = ["model:hf-internal-testing/tiny-random-gpt2"]
record_sets = ["repositories"]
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


def test_live_huggingface_pinned_dataset_files_and_witnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock, verify, read, and blind-check a pinned CC0-1.0 Hugging Face dataset."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "iris.toml"
    recipe.write_text(IRIS_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "iris.lock"

    result = provsnap.lock(recipe, output=lock_path)
    assert result.verdict == "ok"
    assert result.reason_codes == ()

    report = provsnap.verify(lock_path, expect_id=result.snapshot_id)
    assert report.ok

    repos = provsnap.read_table(result, "huggingface.repositories")
    assert repos.column("repo_id").to_pylist() == ["dataset:scikit-learn/iris"]
    assert repos.column("revision").to_pylist() == [IRIS_SHA]
    assert repos.column("license_key").to_pylist() == ["CC0-1.0"]
    assert repos.column("_license").to_pylist() == ["CC0-1.0"]
    assert repos.column("file_count").to_pylist() == [4]

    files = provsnap.read_table(result, "huggingface.files")
    assert files.num_rows == 4
    assert files.column("path").to_pylist() == [
        ".gitattributes",
        "Iris.csv",
        "README.md",
        "database.sqlite",
    ]
    assert set(files.column("_license").to_pylist()) == {"CC0-1.0"}

    parsed = read_lock(lock_path.read_bytes())
    src = parsed.content.sources[0]
    assert isinstance(src, OtherSource)
    assert src.pin.kind == "release"
    assert src.pin.release == IRIS_SHA

    _run_witnesses(store, lock_path)


def test_live_huggingface_pinned_model_unverified_license(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlicensed model repository falls safely to `LicenseRef-provsnap-unverified`."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(tmp_path / "host-locks"))
    recipe = tmp_path / "model.toml"
    recipe.write_text(TINY_GPT2_REPO_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "model.lock"

    result = provsnap.lock(recipe, output=lock_path)
    assert result.verdict == "blocked"
    assert provsnap.verify(lock_path, expect_id=result.snapshot_id).ok

    repos = provsnap.read_table(result, "huggingface.repositories")
    assert repos.column("repo_id").to_pylist() == [
        "model:hf-internal-testing/tiny-random-gpt2"
    ]
    assert repos.column("license_key").to_pylist() == [None]
    assert repos.column("_license").to_pylist() == ["LicenseRef-provsnap-unverified"]

    _run_witnesses(store, lock_path)

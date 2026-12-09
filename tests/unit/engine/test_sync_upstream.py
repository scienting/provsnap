# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for upstream-rebuilding `provsnap sync` without `--from` (ADR 0026)."""

import dataclasses
import gzip
import json
import shutil
from pathlib import Path

import pytest
from golden.builder import build as build_golden

import provsnap
from provsnap._core.errors import (
    DriftDetectedError,
    IntegrityError,
    UnexpectedSnapshotIdError,
    UpstreamError,
    VerifyAbsentError,
)
from provsnap._core.model import thaw_object
from provsnap._core.reader import read_lock
from provsnap._engine.fixture_server import FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.locking import FIXTURE_DATA, system_parts
from provsnap._engine.settings import read_settings
from provsnap._engine.syncing import normalized_recipe_from_lock, sync_run
from provsnap._store.layout import SNAPSHOTS, TABLE_NAME, TABLES
from provsnap.cli.failures import failure_of

FIXTURE_RECIPE = """\
name = "sync-upstream"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids = ["a001", "a002"]
"""


def _env_for(tmp_path: Path, name: str) -> dict[str, str]:
    store = tmp_path / name
    store.mkdir(parents=True, exist_ok=True)
    home = tmp_path / f"{name}_home"
    home.mkdir(parents=True, exist_ok=True)
    return {
        "HOME": str(home),
        "XDG_STATE_HOME": str(home / "state"),
        "PROVSNAP_HOME": str(store),
    }


def _make_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    store_a = tmp_path / "store_a"
    store_a.mkdir()
    monkeypatch.setenv("PROVSNAP_HOME", str(store_a))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    provsnap.lock(recipe, output=lock_path)
    return lock_path, store_a


@pytest.mark.anyio
async def test_sync_rebuilds_from_upstream_into_empty_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty store rebuilds from upstream, verifies roots, and admits snapshot."""
    lock_path, _ = _make_lock(tmp_path, monkeypatch)
    env_b = _env_for(tmp_path, "store_b")

    res = await sync_run(lock_path, environ=env_b)
    assert res.source == "upstream"
    assert res.partial is False
    assert res.admitted_tables == 2
    assert res.admitted_blobs > 0
    assert [rs.name for rs in res.record_sets] == ["fixture.items", "fixture.notes"]

    # A second sync now verifies directly against the local store.
    second = await sync_run(lock_path, environ=env_b)
    assert second.source == "store"

    # `verify` and `read_table` succeed against the newly populated store.
    monkeypatch.setenv("PROVSNAP_HOME", env_b["PROVSNAP_HOME"])
    report = provsnap.verify(lock_path)
    assert report.ok is True
    table = provsnap.read_table(lock_path, "fixture.items")
    assert table.num_rows == 2


@pytest.mark.anyio
async def test_sync_detects_forward_tier_drift_as_exit_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutating a `forward` record set upstream raises `DriftDetectedError` (exit 5)."""
    lock_path, _ = _make_lock(tmp_path, monkeypatch)
    env_b = _env_for(tmp_path, "store_b")

    mutated = tmp_path / "fixture_drift"
    shutil.copytree(FIXTURE_DATA, mutated)
    notes_path = mutated / "notes.json"
    notes_doc = json.loads(notes_path.read_text(encoding="utf-8"))
    notes_doc["notes"][0]["text"] = "drifted note text"
    notes_path.write_text(json.dumps(notes_doc), encoding="utf-8")

    settings = read_settings(env_b)
    base_parts = system_parts(env_b, settings)
    parts = dataclasses.replace(
        base_parts, local={FIXTURE_ORIGIN: FixtureServer(mutated)}
    )

    with pytest.raises(DriftDetectedError) as caught:
        await sync_run(lock_path, environ=env_b, parts=parts)
    assert failure_of(caught.value).exit_status == 5
    assert "fixture.notes" in str(caught.value)
    # Nothing was registered under the snapshot ID.
    snapshots_dir = Path(env_b["PROVSNAP_HOME"]) / SNAPSHOTS
    assert not snapshots_dir.exists() or list(snapshots_dir.iterdir()) == []


@pytest.mark.anyio
async def test_sync_detects_exact_tier_mismatch_as_exit_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutating an `exact` record set upstream raises `IntegrityError` (exit 4)."""
    lock_path, _ = _make_lock(tmp_path, monkeypatch)
    env_b = _env_for(tmp_path, "store_b")

    mutated = tmp_path / "fixture_exact_bad"
    shutil.copytree(FIXTURE_DATA, mutated)
    items_path = mutated / "items-2026.1.jsonl.gz"
    raw_lines = gzip.decompress(items_path.read_bytes()).decode("utf-8").splitlines()
    first = json.loads(raw_lines[0])
    first["mass"] = 999.0
    raw_lines[0] = json.dumps(first)
    unpacked = ("\n".join(raw_lines) + "\n").encode("utf-8")
    repacked = gzip.compress(unpacked)
    items_path.write_bytes(repacked)
    index_path = mutated / "index-2026.1.json"
    index_doc = json.loads(index_path.read_text(encoding="utf-8"))
    index_doc["items"]["size"] = len(repacked)
    index_doc["items"]["unpacked"] = len(unpacked)
    index_path.write_text(json.dumps(index_doc), encoding="utf-8")

    settings = read_settings(env_b)
    base_parts = system_parts(env_b, settings)
    parts = dataclasses.replace(
        base_parts, local={FIXTURE_ORIGIN: FixtureServer(mutated)}
    )

    with pytest.raises(IntegrityError) as caught:
        await sync_run(lock_path, environ=env_b, parts=parts)
    assert failure_of(caught.value).exit_status == 4
    assert "fixture.items" in str(caught.value)
    snapshots_dir = Path(env_b["PROVSNAP_HOME"]) / SNAPSHOTS
    assert not snapshots_dir.exists() or list(snapshots_dir.iterdir()) == []


@pytest.mark.anyio
async def test_sync_propagates_upstream_failure_as_exit_6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing upstream resource during rebuild raises `UpstreamError` (exit 6)."""
    lock_path, _ = _make_lock(tmp_path, monkeypatch)
    env_b = _env_for(tmp_path, "store_b")

    broken = tmp_path / "fixture_missing"
    shutil.copytree(FIXTURE_DATA, broken)
    (broken / "notes.json").unlink()

    settings = read_settings(env_b)
    base_parts = system_parts(env_b, settings)
    parts = dataclasses.replace(
        base_parts, local={FIXTURE_ORIGIN: FixtureServer(broken)}
    )

    with pytest.raises(UpstreamError) as caught:
        await sync_run(lock_path, environ=env_b, parts=parts)
    assert failure_of(caught.value).exit_status == 6


@pytest.mark.anyio
async def test_sync_never_masks_local_store_corruption_with_upstream_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupted local bytes fail with `IntegrityError` (exit 4), never re-fetching."""
    lock_path, store_a = _make_lock(tmp_path, monkeypatch)
    table_file = next((store_a / TABLES).glob(f"*/{TABLE_NAME}"))
    table_file.chmod(0o600)
    table_file.write_bytes(b"corrupted-parquet")

    env_a = _env_for(tmp_path, "store_a")
    with pytest.raises(IntegrityError) as caught:
        await sync_run(lock_path, environ=env_a)
    assert failure_of(caught.value).exit_status == 4


@pytest.mark.anyio
async def test_sync_fails_on_expect_id_mismatch_and_derived_lock_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`expect_id` fails before network; absent derived locks raise absent error."""
    lock_path, _ = _make_lock(tmp_path, monkeypatch)
    env_b = _env_for(tmp_path, "store_b")

    with pytest.raises(UnexpectedSnapshotIdError) as bad_id:
        await sync_run(lock_path, expect_id="sha256:" + "0" * 64, environ=env_b)
    assert failure_of(bad_id.value).exit_status == 4

    derived_path = tmp_path / "derived.lock"
    provsnap.derive(
        lock_path,
        transform="license_filter",
        output=derived_path,
        params={"allowed_licenses": ["CC0-1.0"]},
    )
    with pytest.raises(VerifyAbsentError) as missing_derived:
        await sync_run(derived_path, environ=env_b)
    assert failure_of(missing_derived.value).exit_status == 5


def test_normalized_recipe_from_lock_round_trips_golden_multi_source_lock() -> None:
    """`normalized_recipe_from_lock` reconstructs `chembl`, `pubchem`, and `rcsb`."""
    built = build_golden()
    parsed = read_lock(built.lock)
    reconstructed = normalized_recipe_from_lock(parsed)
    assert reconstructed.name == parsed.content.name
    assert reconstructed.version == parsed.content.version
    by_id = {src.id: src for src in reconstructed.sources}
    assert set(by_id) == {"chembl", "pubchem", "rcsb"}

    assert thaw_object(by_id["rcsb"].options) == {"files": ["mmcif"]}
    pub_opts = thaw_object(by_id["pubchem"].options)
    assert isinstance(pub_opts["headings"], dict)
    assert "missing" not in pub_opts["headings"]
    assert isinstance(pub_opts["assays"], dict)
    assert "requested" in pub_opts["assays"]
    assert "entries" not in pub_opts["assays"]
    chem_opts = thaw_object(by_id["chembl"].options)
    assert isinstance(chem_opts["queries"], list)
    assert len(chem_opts["queries"]) >= 1

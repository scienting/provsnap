# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit and integration tests for `diff`, `derive`, and `export` (ADR 0100)."""

import csv
import datetime as dt
import json
import os
import random
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from anyio import to_thread
from exact_errors import untyped

import provsnap
import provsnap.aio
from oracle.lockv1 import read_lock as oracle_read_lock
from provsnap._clock import SystemClock
from provsnap._core.adapters import ContentEncoding
from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    licensing_id,
    snapshot_id,
)
from provsnap._core.croissant import CROISSANT_CONFORMS_TO
from provsnap._core.diffing import RecordSetChange, SnapshotChange
from provsnap._core.errors import (
    InvalidWindowError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.licensing import UNVERIFIED, Mode, compute_verdict, read_registry
from provsnap._core.merkle import data_root, license_root
from provsnap._core.reader import read_lock
from provsnap._core.records import record_sha256
from provsnap._core.schema import Schema, parse_schema
from provsnap._engine.deriving import derive_run
from provsnap._engine.diffing import diff_run
from provsnap._engine.exporting import export_run
from provsnap._store.disk import Access
from provsnap._store.store import open_run
from provsnap._store.tables import ParquetTableStore, table_schema
from storecheck import check_store
from tablecheck import check_tables

ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = ROOT / "src" / "provsnap" / "licenses" / "registry.toml"

FIXTURE_RECIPE_A = """\
name = "m8-demo"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items", "notes"]
"""

FIXTURE_RECIPE_B = """\
name = "m8-demo"
version = "2"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a003"]
record_sets = ["items"]
"""


def _read_parquet_safely(path: Path) -> pa.Table:
    """Read a Parquet file in the one guarded read mode (ADR 0086)."""
    pf = pq.ParquetFile(path, pre_buffer=False, page_checksum_verification=True)
    batches = list(pf.iter_batches(use_threads=False))
    return pa.Table.from_batches(batches, schema=pf.schema_arrow)


def _rich_schema() -> Schema:
    return parse_schema(
        {
            "fields": [
                {
                    "name": "_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": "key",
                },
                {
                    "name": "_public_on",
                    "type": "date32",
                    "nullable": True,
                    "hashed": True,
                    "role": "date.public",
                    "basis": "synthetic",
                    "bound": "exact",
                    "accession": False,
                },
                {
                    "name": "_public_precision",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "active",
                    "type": "bool",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "label",
                    "type": "string",
                    "nullable": True,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "tags",
                    "type": "list<string>",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
            ]
        }
    )


async def _write_synthetic_snapshot(  # noqa: PLR0913 - test helper options
    store_dir: Path,
    lock_path: Path,
    rows_spec: list[dict[str, Any]],
    *,
    name: str = "synthetic",
    version_str: str = "1",
    record_set: str = "fixture.items",
    extra_empty_set: str | None = None,
) -> Path:
    """Create a real verified snapshot in `store_dir` and write its lockfile."""
    description = _rich_schema()
    built_rows: list[dict[str, object]] = []
    for item in rows_spec:
        core_row: dict[str, object] = {
            "_id": item["_id"],
            "_public_on": item.get("_public_on"),
            "_public_precision": item.get("_public_precision", "unknown"),
            "active": item.get("active", True),
            "label": item.get("label"),
            "tags": item.get("tags", []),
        }
        rhash = record_sha256(description, core_row)
        built_rows.append(
            {
                **core_row,
                "_source": "fixture",
                "_release": "2026.1",
                "_artifact": digest(b"synthetic"),
                "_license": item["_license"],
                "_license_rule": item.get("_license_rule", []),
                "_record_sha256": rhash,
            }
        )

    reg_bytes = REGISTRY_PATH.read_bytes()
    registry, reg_ref = read_registry(reg_bytes)
    environ = {"PROVSNAP_HOME": str(store_dir)}

    async with open_run(
        environ,
        platform=sys.platform,
        home=store_dir.parent,
        access=Access(user=os.geteuid(), shared=False),
        clock=SystemClock(),
        source=random.SystemRandom(),
        notice=lambda _msg: None,
    ) as store:
        tables = ParquetTableStore(store.files)
        arrow_schema = table_schema(description)
        async with tables.open_table(record_set, description) as writer:
            if built_rows:
                batch = pa.RecordBatch.from_pylist(built_rows, schema=arrow_schema)
                await writer.add(batch)
            rec_main = await writer.finish()
        await store.catalog.add_record_set(rec_main)

        content_sets: list[JsonValue] = [
            {
                "name": record_set,
                "tier": "exact",
                "records": rec_main.records,
                "schema_sha256": rec_main.schema_sha256,
                "root_sha256": rec_main.root_sha256,
                "inputs": "observed",
                "derived_from": [],
                "transform": {
                    "id": "fixture.normalize",
                    "version": 1,
                    "params": {},
                    "seed": None,
                    "tools": [],
                },
                "recompute": "exact",
                "excluded": None,
            }
        ]
        counts_main = Counter(str(r["_license"]) for r in built_rows)
        licensing_sets: list[JsonValue] = [
            {
                "name": record_set,
                "license_root_sha256": rec_main.license_root_sha256,
                "licenses": dict(sorted(counts_main.items())),
            }
        ]
        short_names = [record_set.split(".", 1)[1]]

        if extra_empty_set is not None:
            async with tables.open_table(extra_empty_set, description) as writer2:
                rec_extra = await writer2.finish()
            await store.catalog.add_record_set(rec_extra)
            content_sets.append(
                {
                    "name": extra_empty_set,
                    "tier": "forward",
                    "records": 0,
                    "schema_sha256": rec_extra.schema_sha256,
                    "root_sha256": rec_extra.root_sha256,
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "fixture.normalize",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            )
            licensing_sets.append(
                {
                    "name": extra_empty_set,
                    "license_root_sha256": rec_extra.license_root_sha256,
                    "licenses": {},
                }
            )
            short_names.append(extra_empty_set.split(".", 1)[1])

        content: dict[str, Any] = {
            "name": name,
            "version": version_str,
            "parents": [],
            "sources": [
                {
                    "id": "fixture",
                    "pin": {"kind": "release", "as_of": None, "release": "2026.1"},
                    "select": {
                        "ids": None,
                        "missing": [],
                        "window": None,
                        "record_sets": sorted(short_names),
                        "options": {},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": sorted(
                content_sets, key=lambda item: str(untyped(item)["name"])
            ),
        }
        licensing: dict[str, Any] = {
            "registry": reg_ref.model_dump(),
            "record_sets": sorted(
                licensing_sets,
                key=lambda item: str(untyped(item)["name"]),
            ),
            "verdict": compute_verdict(
                sorted(counts_main.keys()), registry, mode=Mode.REDISTRIBUTION
            ).model_dump(mode="json"),
        }
        doc: dict[str, Any] = {
            "lock_version": 1,
            "snapshot_id": snapshot_id(content),
            "licensing_id": licensing_id(licensing),
            "content": content,
            "licensing": licensing,
            "context": {
                "created_at": "2026-12-08T00:00:00Z",
                "tool": {"name": "provsnap", "version": provsnap.__version__},
                "adapters": [
                    {
                        "id": "fixture",
                        "distribution": "provsnap",
                        "version": provsnap.__version__,
                    }
                ],
                "environment": {
                    "python": "3.14.0",
                    "pyarrow": "23.0.0",
                    "sqlite": "3.51.0",
                    "platform": "linux-64",
                },
                "retrieval_manifest": None,
                "retrievals": [
                    {
                        "source": "fixture",
                        "started_at": "2026-12-08T00:00:00Z",
                        "finished_at": "2026-12-08T00:00:01Z",
                        "upstream_state": None,
                    }
                ],
            },
        }
        lock_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
        read_lock(lock_bytes)
        await store.write_snapshot(lock_bytes, manifest=None)

    await to_thread.run_sync(lock_path.write_bytes, lock_bytes)
    return lock_path


def _lock_recipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recipe_text: str,
    lock_name: str,
) -> tuple[Path, Path, provsnap.LockResult]:
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))
    recipe = tmp_path / f"{lock_name}.toml"
    recipe.write_text(recipe_text, encoding="utf-8")
    lock_path = tmp_path / f"{lock_name}.lock"
    res = provsnap.lock(recipe, output=lock_path)
    return store, lock_path, res


def _run_cli(
    tmp_path: Path, args: list[str], env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PROVSNAP_HOME": str(tmp_path / "store"),
        "PROVSNAP_HOST_LOCKS": str(tmp_path / "host-locks"),
        **(env_extra or {}),
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    return subprocess.run(  # noqa: S603 - invokes current test interpreter
        [sys.executable, "-m", "provsnap", *args],
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# Diff Tests
# ---------------------------------------------------------------------------


def test_diff_bare_locks_without_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bare-lock diff compares identical and changed locks without a store."""
    _, lock_a, res_a = _lock_recipe(tmp_path, monkeypatch, FIXTURE_RECIPE_A, "a")
    _, _lock_b, res_b = _lock_recipe(tmp_path, monkeypatch, FIXTURE_RECIPE_B, "b")

    # Point `PROVSNAP_HOME` to a nonexistent store: bare diff must still work.
    missing_store = tmp_path / "no-such-store"
    monkeypatch.setenv("PROVSNAP_HOME", str(missing_store))

    same = provsnap.diff(lock_a, lock_a)
    assert same.equal is True
    assert same.change is SnapshotChange.EQUAL
    assert same.snapshot_id_a == res_a.snapshot_id
    assert same.added_record_sets == ()
    assert same.removed_record_sets == ()
    assert same.changed_record_sets == ()
    assert [rs.name for rs in same.unchanged_record_sets] == [
        "fixture.items",
        "fixture.notes",
    ]
    assert not missing_store.exists()

    diffed = provsnap.diff(res_a, res_b)
    assert diffed.equal is False
    assert diffed.change is SnapshotChange.CONTENT
    assert diffed.added_record_sets == ()
    assert diffed.removed_record_sets == ("fixture.notes",)
    assert len(diffed.changed_record_sets) == 1
    changed_rs = diffed.changed_record_sets[0]
    assert changed_rs.name == "fixture.items"
    assert changed_rs.change is RecordSetChange.DATA
    assert changed_rs.root_changed is True
    assert changed_rs.license_root_changed is True
    assert changed_rs.schema_changed is False
    assert changed_rs.records_compared is False
    assert not missing_store.exists()


@pytest.mark.anyio
async def test_diff_records_reports_added_removed_changed_and_license_changed(
    tmp_path: Path,
) -> None:
    """Record-level diff verifies both tables and reports exact `_id` lists."""
    store = tmp_path / "store"
    rows_a = [
        {"_id": "fixture.item:r001", "label": "same", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r002", "label": "old-val", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r003", "label": "relicensed", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r004", "label": "removed", "_license": "CC-BY-4.0"},
    ]
    rows_b = [
        {"_id": "fixture.item:r001", "label": "same", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r002", "label": "new-val", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r003", "label": "relicensed", "_license": "CC-BY-4.0"},
        {"_id": "fixture.item:r005", "label": "added", "_license": "MIT"},
    ]
    lock_a = await _write_synthetic_snapshot(store, tmp_path / "a.lock", rows_a)
    lock_b = await _write_synthetic_snapshot(store, tmp_path / "b.lock", rows_b)

    notices: list[str] = []
    report = await diff_run(
        lock_a,
        lock_b,
        records=True,
        environ={"PROVSNAP_HOME": str(store)},
        notice=notices.append,
    )
    assert report.change is SnapshotChange.CONTENT
    assert len(report.changed_record_sets) == 1
    rs = report.changed_record_sets[0]
    assert rs.records_compared is True
    assert rs.records_a == 4
    assert rs.records_b == 4
    assert rs.added == ("fixture.item:r005",)
    assert rs.removed == ("fixture.item:r004",)
    assert rs.changed == ("fixture.item:r002",)
    assert rs.license_changed == ("fixture.item:r003",)

    # Identical locks with records=True reuse the verified cache entry.
    same = await diff_run(
        lock_a, lock_a, records=True, environ={"PROVSNAP_HOME": str(store)}
    )
    assert same.equal is True
    assert same.unchanged_record_sets[0].records_compared is True
    assert same.unchanged_record_sets[0].added == ()


@pytest.mark.anyio
async def test_diff_error_cases(tmp_path: Path) -> None:
    """Invalid `records` flag, missing store, and missing table raise typed errors."""
    store = tmp_path / "store"
    lock_a = await _write_synthetic_snapshot(
        store,
        tmp_path / "a.lock",
        [{"_id": "fixture.item:r001", "label": "x", "_license": "CC0-1.0"}],
    )
    with pytest.raises(UsageError):
        await diff_run(
            lock_a,
            lock_a,
            records=untyped("yes"),
            environ={"PROVSNAP_HOME": str(store)},
        )
    with pytest.raises(VerifyAbsentError):
        await diff_run(
            lock_a,
            lock_a,
            records=True,
            environ={"PROVSNAP_HOME": str(tmp_path / "absent-store")},
        )
    # Remove the table file from the store so load_verified returns None.
    for parquet_file in (store / "tables").rglob("records.parquet"):
        parquet_file.unlink()
    with pytest.raises(VerifyAbsentError):
        await diff_run(
            lock_a, lock_a, records=True, environ={"PROVSNAP_HOME": str(store)}
        )


# ---------------------------------------------------------------------------
# Derive Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_derive_license_filter_explicit_and_modes_and_determinism(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`license_filter` derives deterministically and passes every verifier."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    rows = [
        {"_id": "fixture.item:r001", "label": "cc0", "_license": "CC0-1.0"},
        {"_id": "fixture.item:r002", "label": "ccby", "_license": "CC-BY-4.0"},
        {"_id": "fixture.item:r003", "label": "nc", "_license": "CC-BY-NC-4.0"},
        {"_id": "fixture.item:r004", "label": "unv", "_license": UNVERIFIED},
    ]
    parent_lock = await _write_synthetic_snapshot(
        store,
        tmp_path / "parent.lock",
        rows,
        extra_empty_set="fixture.notes",
    )

    out_explicit = tmp_path / "derived_cc0.lock"
    res1 = await provsnap.aio.derive(
        parent_lock,
        transform="license_filter",
        record_set="fixture.items",
        output=out_explicit,
        params={"allowed_licenses": ["CC0-1.0"]},
    )
    # Determinism: rerunning yields the exact same `snapshot_id`.
    out_explicit_2 = tmp_path / "derived_cc0_repeat.lock"
    res2 = await provsnap.aio.derive(
        parent_lock,
        transform="license_filter",
        record_set="fixture.items",
        output=out_explicit_2,
        params={"allowed_licenses": ["CC0-1.0"]},
    )
    assert res1.snapshot_id == res2.snapshot_id
    assert res1.verdict == "ok"

    # Must pass our strict reader and the blind oracle verifier.
    parsed = read_lock(out_explicit.read_bytes())
    oracle_parsed = oracle_read_lock(out_explicit.read_bytes())
    assert oracle_parsed["snapshot_id"] == res1.snapshot_id
    assert parsed.content.parents == (read_lock(parent_lock.read_bytes()).snapshot_id,)
    assert parsed.content.sources == ()
    assert len(parsed.content.record_sets) == 1
    rs_entry = parsed.content.record_sets[0]
    assert rs_entry.records == 1
    assert rs_entry.tier == "exact"
    assert rs_entry.inputs == "listed"
    assert rs_entry.recompute == "exact"
    assert rs_entry.excluded is None
    assert [ref.kind for ref in rs_entry.derived_from] == ["license_map", "record_set"]

    # Must pass `verify`, `read_table`, `bundle`, `storecheck`, and `tablecheck`.
    vreport = await provsnap.aio.verify(out_explicit)
    assert vreport.ok is True
    tbl = await provsnap.aio.read_table(out_explicit, "fixture.items")
    assert tbl.column("_id").to_pylist() == ["fixture.item:r001"]
    b_res = await provsnap.aio.bundle(out_explicit, tmp_path / "derived.zip")
    assert b_res.complete is True
    assert check_store(store) == []
    assert check_tables(out_explicit, store) == []

    # Mode `commercial` keeps `CC0-1.0` and `CC-BY-4.0` across all record sets.
    out_comm = tmp_path / "derived_commercial.lock"
    await provsnap.aio.derive(
        parent_lock,
        transform="license_filter",
        output=out_comm,
        params={"mode": "commercial"},
    )
    comm_tbl = await provsnap.aio.read_table(out_comm, "fixture.items")
    assert comm_tbl.column("_id").to_pylist() == [
        "fixture.item:r001",
        "fixture.item:r002",
    ]
    comm_lock = read_lock(out_comm.read_bytes())
    assert [rs.name for rs in comm_lock.content.record_sets] == [
        "fixture.items",
        "fixture.notes",
    ]
    assert (
        oracle_read_lock(out_comm.read_bytes())["snapshot_id"] == comm_lock.snapshot_id
    )

    # Mode `academic` includes `CC-BY-NC-4.0` while still omitting unverified.
    out_acad = tmp_path / "derived_academic.lock"
    await provsnap.aio.derive(
        parent_lock,
        transform="license_filter",
        record_set="fixture.items",
        output=out_acad,
        params={"mode": "academic"},
    )
    acad_tbl = await provsnap.aio.read_table(out_acad, "fixture.items")
    assert acad_tbl.column("_id").to_pylist() == [
        "fixture.item:r001",
        "fixture.item:r002",
        "fixture.item:r003",
    ]


@pytest.mark.anyio
async def test_derive_date_window_filters_and_counts_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`date_window` keeps PASS rows, counts imprecise/undated, and verifies."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    rows = [
        {
            "_id": "fixture.item:r001",
            "_public_on": dt.date(2020, 6, 15),
            "_public_precision": "day",
            "_license": "CC0-1.0",
        },
        {
            "_id": "fixture.item:r002",
            "_public_on": dt.date(2018, 1, 1),
            "_public_precision": "day",
            "_license": "CC0-1.0",
        },
        {
            "_id": "fixture.item:r003",
            "_public_on": dt.date(2021, 1, 1),
            "_public_precision": "year",  # overlaps before=2021-07-01 -> IMPRECISE
            "_license": "CC0-1.0",
        },
        {
            "_id": "fixture.item:r004",
            "_public_on": None,
            "_public_precision": "unknown",  # UNDATED
            "_license": "CC0-1.0",
        },
    ]
    parent_lock = await _write_synthetic_snapshot(store, tmp_path / "parent.lock", rows)
    out_win = tmp_path / "derived_window.lock"
    res = await provsnap.aio.derive(
        parent_lock,
        transform="date_window",
        record_set="fixture.items",
        output=out_win,
        params={"since": "2019-01-01", "before": "2021-07-01"},
    )
    parsed = read_lock(out_win.read_bytes())
    assert oracle_read_lock(out_win.read_bytes())["snapshot_id"] == res.snapshot_id
    rs = parsed.content.record_sets[0]
    assert rs.records == 1
    assert rs.transform.id == "provsnap.window"
    assert rs.excluded is not None
    assert rs.excluded.imprecise == 1
    assert rs.excluded.undated == 1
    assert [ref.kind for ref in rs.derived_from] == ["record_set"]

    tbl = await provsnap.aio.read_table(out_win, "fixture.items")
    assert tbl.column("_id").to_pylist() == ["fixture.item:r001"]
    assert (await provsnap.aio.verify(out_win)).ok is True
    assert check_store(store) == []
    assert check_tables(out_win, store) == []

    # Empty result window (0 surviving rows) still produces a valid lock and table.
    out_empty = tmp_path / "derived_empty.lock"
    await provsnap.aio.derive(
        parent_lock,
        transform="date_window",
        record_set="fixture.items",
        output=out_empty,
        params={"since": "2025-01-01"},
    )
    empty_tbl = await provsnap.aio.read_table(out_empty, "fixture.items")
    assert empty_tbl.num_rows == 0
    assert (await provsnap.aio.verify(out_empty)).ok is True


@pytest.mark.anyio
async def test_derive_error_cases(tmp_path: Path) -> None:
    """Invalid options, parameters, and missing record sets or tables fail."""
    store = tmp_path / "store"
    parent_lock = await _write_synthetic_snapshot(
        store,
        tmp_path / "parent.lock",
        [{"_id": "fixture.item:r001", "label": "x", "_license": "CC0-1.0"}],
    )
    env = {"PROVSNAP_HOME": str(store)}
    out = tmp_path / "out.lock"

    # Bad output paths
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            output=tmp_path,
            params={"mode": "commercial"},
            environ=env,
        )
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            output=Path(),
            params={"mode": "commercial"},
            environ=env,
        )
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            output=tmp_path / "missing-dir" / "out.lock",
            params={"mode": "commercial"},
            environ=env,
        )
    # Unknown transform, bad `record_set`, or bad `params` type.
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform=untyped("bogus"),
            output=out,
            params={},
            environ=env,
        )
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            record_set=untyped(123),
            output=out,
            params={"mode": "commercial"},
            environ=env,
        )
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            output=out,
            params=untyped(["not-a-mapping"]),
            environ=env,
        )
    # `license_filter` parameter errors.
    for bad_params in (
        {"unknown": 1},
        {},
        {"allowed_licenses": ["CC0-1.0"], "mode": "commercial"},
        {"allowed_licenses": []},
        {"allowed_licenses": ["bad license!"]},
        {"mode": "enterprise"},
    ):
        with pytest.raises(UsageError):
            await derive_run(
                parent_lock,
                transform="license_filter",
                output=out,
                params=bad_params,
                environ=env,
            )
    # `date_window` parameter errors.
    for bad_win in (
        {"unknown": "2020-01-01"},
        {"since": 2020},
        {"before": 2020},
    ):
        with pytest.raises(UsageError):
            await derive_run(
                parent_lock,
                transform="date_window",
                output=out,
                params=bad_win,
                environ=env,
            )
    with pytest.raises(InvalidWindowError):
        await derive_run(
            parent_lock,
            transform="date_window",
            output=out,
            params={"since": "2022-01-01", "before": "2021-01-01"},
            environ=env,
        )
    # Unknown record set in parent
    with pytest.raises(UsageError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            record_set="fixture.unknown",
            output=out,
            params={"mode": "commercial"},
            environ=env,
        )
    # Missing table in store
    with pytest.raises(VerifyAbsentError):
        await derive_run(
            parent_lock,
            transform="license_filter",
            output=out,
            params={"mode": "commercial"},
            environ={"PROVSNAP_HOME": str(tmp_path / "empty-store")},
        )


# ---------------------------------------------------------------------------
# Export Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_export_parquet_and_csv_with_license_gate_and_croissant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Export gates unverified and NC rows and emits Parquet, CSV, and Croissant."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    rows = [
        {
            "_id": "fixture.item:r001",
            "_public_on": dt.date(2020, 5, 1),
            "_public_precision": "day",
            "active": True,
            "label": "open",
            "tags": ["a", "b"],
            "_license": "CC0-1.0",
        },
        {
            "_id": "fixture.item:r002",
            "_public_on": None,
            "_public_precision": "unknown",
            "active": False,
            "label": None,
            "tags": [],
            "_license": "CC-BY-NC-4.0",
        },
        {
            "_id": "fixture.item:r003",
            "_public_on": dt.date(2021, 1, 1),
            "_public_precision": "year",
            "active": True,
            "label": "unverified",
            "tags": ["c"],
            "_license": UNVERIFIED,
        },
    ]
    lock_path = await _write_synthetic_snapshot(store, tmp_path / "snap.lock", rows)

    # Default Parquet export omits NC and unverified rows.
    out_pq = tmp_path / "export_pq"
    res_pq = await provsnap.aio.export(lock_path, out_pq)
    assert res_pq.format == "parquet"
    assert res_pq.croissant_path == out_pq / "croissant.json"
    assert len(res_pq.files) == 1
    assert res_pq.files[0].rows == 1
    assert res_pq.files[0].licenses == ("CC0-1.0",)
    assert [(o.license, o.count, o.reason) for o in res_pq.omissions] == [
        ("CC-BY-NC-4.0", 1, "non_commercial"),
        (UNVERIFIED, 1, "unverified"),
    ]
    exported_tbl = _read_parquet_safely(out_pq / "fixture.items.parquet")
    assert exported_tbl.column("_id").to_pylist() == ["fixture.item:r001"]
    assert (out_pq / "snapshot.lock").read_bytes() == lock_path.read_bytes()
    attribution = (out_pq / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert LEGAL_DISCLAIMER in attribution
    assert "CC-BY-NC-4.0" in attribution

    croissant_bytes = (out_pq / "croissant.json").read_bytes()
    croissant_doc = json.loads(croissant_bytes)
    assert croissant_bytes == canonical_json(croissant_doc) + b"\n"
    assert croissant_doc["conformsTo"] == CROISSANT_CONFORMS_TO
    assert croissant_doc["license"] == ["https://spdx.org/licenses/CC0-1.0"]
    assert "prov:wasDerivedFrom" not in croissant_doc

    # CSV export with `allow_noncommercial=True` includes allowed rows only.
    out_csv = tmp_path / "export_csv"
    res_csv = await provsnap.aio.export(
        lock_path, out_csv, fmt="csv", allow_noncommercial=True, croissant=True
    )
    assert res_csv.files[0].rows == 2
    assert [(o.license, o.count, o.reason) for o in res_csv.omissions] == [
        (UNVERIFIED, 1, "unverified")
    ]
    with (out_csv / "fixture.items.csv").open("r", encoding="utf-8", newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert [r["_id"] for r in csv_rows] == ["fixture.item:r001", "fixture.item:r002"]
    assert csv_rows[0]["active"] == "true"
    assert csv_rows[0]["_public_on"] == "2020-05-01"
    assert csv_rows[0]["tags"] == '["a","b"]'
    assert csv_rows[1]["active"] == "false"
    assert csv_rows[1]["label"] == ""


@pytest.mark.anyio
async def test_export_derived_was_derived_from_and_no_croissant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Derived exports emit `prov:wasDerivedFrom`; `croissant=False` skips JSON-LD."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    lock_path = await _write_synthetic_snapshot(
        store,
        tmp_path / "snap.lock",
        [
            {"_id": "fixture.item:r001", "label": "open", "_license": "CC0-1.0"},
            {"_id": "fixture.item:r002", "label": "unv", "_license": UNVERIFIED},
        ],
    )
    derived_lock = tmp_path / "derived.lock"
    await provsnap.aio.derive(
        lock_path,
        transform="license_filter",
        record_set="fixture.items",
        output=derived_lock,
        params={"allowed_licenses": ["CC0-1.0"]},
    )
    out_derived = tmp_path / "export_derived"
    res_derived = await provsnap.aio.export(derived_lock, out_derived)
    assert res_derived.omissions == ()
    derived_croissant = json.loads(
        (out_derived / "croissant.json").read_text(encoding="utf-8")
    )
    assert derived_croissant["prov:wasDerivedFrom"] == [
        read_lock(lock_path.read_bytes()).snapshot_id
    ]

    all_unv_lock = await _write_synthetic_snapshot(
        store,
        tmp_path / "unv.lock",
        [{"_id": "fixture.item:r009", "label": "nope", "_license": UNVERIFIED}],
    )
    out_nocro = tmp_path / "export_no_croissant"
    res_nocro = await provsnap.aio.export(all_unv_lock, out_nocro, croissant=False)
    assert res_nocro.croissant_path is None
    assert not (out_nocro / "croissant.json").exists()
    assert res_nocro.files[0].rows == 0
    assert res_nocro.omissions[0].reason == "unverified"


@pytest.mark.anyio
async def test_export_error_cases(tmp_path: Path) -> None:
    """Invalid options, file as output directory, missing store, and missing table."""
    store = tmp_path / "store"
    lock_path = await _write_synthetic_snapshot(
        store,
        tmp_path / "snap.lock",
        [{"_id": "fixture.item:r001", "label": "x", "_license": "CC0-1.0"}],
    )
    env = {"PROVSNAP_HOME": str(store)}
    out_dir = tmp_path / "out"

    with pytest.raises(UsageError):
        await export_run(lock_path, out_dir, fmt=untyped("json"), environ=env)
    with pytest.raises(UsageError):
        await export_run(
            lock_path, out_dir, allow_noncommercial=untyped(1), environ=env
        )
    with pytest.raises(UsageError):
        await export_run(lock_path, out_dir, croissant=untyped(0), environ=env)
    with pytest.raises(UsageError):
        await export_run(lock_path, lock_path, environ=env)
    with pytest.raises(VerifyAbsentError):
        await export_run(
            lock_path,
            out_dir,
            environ={"PROVSNAP_HOME": str(tmp_path / "no-store")},
        )
    for parquet_file in (store / "tables").rglob("records.parquet"):
        parquet_file.unlink()
    with pytest.raises(VerifyAbsentError):
        await export_run(lock_path, out_dir, environ=env)


# ---------------------------------------------------------------------------
# Sync API, Async, and CLI Tests
# ---------------------------------------------------------------------------


def test_sync_public_api_diff_derive_export_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synchronous `provsnap.diff`, `derive`, and `export` work end to end."""
    store, lock_a, _ = _lock_recipe(tmp_path, monkeypatch, FIXTURE_RECIPE_A, "a")
    derived_path = tmp_path / "derived.lock"
    derived_res = provsnap.derive(
        lock_a,
        transform="license_filter",
        record_set="fixture.items",
        output=derived_path,
        params={"mode": "commercial"},
    )
    diff_rep = provsnap.diff(lock_a, derived_res, records=True)
    assert diff_rep.removed_record_sets == ("fixture.notes",)
    assert len(diff_rep.unchanged_record_sets) == 1
    assert diff_rep.unchanged_record_sets[0].records_compared is True

    exp_res = provsnap.export(derived_res, tmp_path / "exported", fmt="parquet")
    assert exp_res.croissant_path is not None
    assert exp_res.croissant_path.is_file()
    assert check_store(store) == []
    assert check_tables(derived_path, store) == []


@pytest.mark.anyio
async def test_aio_diff_derive_export_runs_on_asyncio_and_trio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.aio.{diff,derive,export}` work under both asyncio and trio."""
    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    parent_lock = await _write_synthetic_snapshot(
        store,
        tmp_path / "parent.lock",
        [
            {
                "_id": "fixture.item:r001",
                "_public_on": dt.date(2020, 2, 2),
                "_public_precision": "day",
                "_license": "CC0-1.0",
            }
        ],
    )
    derived_path = tmp_path / "derived.lock"
    d_res = await provsnap.aio.derive(
        parent_lock,
        transform="date_window",
        record_set="fixture.items",
        output=derived_path,
        params={"since": "2020-01-01"},
    )
    rep = await provsnap.aio.diff(parent_lock, d_res, records=True)
    assert rep.change is SnapshotChange.CONTENT
    exp = await provsnap.aio.export(d_res, tmp_path / "out_aio", fmt="csv")
    assert exp.files[0].rows == 1
    assert await to_thread.run_sync((tmp_path / "out_aio" / "croissant.json").is_file)


def test_cli_diff_derive_export_text_and_json(tmp_path: Path) -> None:
    """CLI `diff`, `derive`, and `export` produce valid text and JSON outputs."""
    recipe_a = tmp_path / "a.toml"
    recipe_b = tmp_path / "b.toml"
    recipe_a.write_text(FIXTURE_RECIPE_A, encoding="utf-8")
    recipe_b.write_text(FIXTURE_RECIPE_B, encoding="utf-8")
    lock_a = tmp_path / "a.lock"
    lock_b = tmp_path / "b.lock"

    assert (
        _run_cli(tmp_path, ["lock", str(recipe_a), "--output", str(lock_a)]).returncode
        == 0
    )
    assert (
        _run_cli(tmp_path, ["lock", str(recipe_b), "--output", str(lock_b)]).returncode
        == 0
    )

    # Text and JSON diff output.
    diff_txt = _run_cli(tmp_path, ["diff", str(lock_a), str(lock_b), "--records"])
    assert diff_txt.returncode == 0, diff_txt.stderr
    assert "change content" in diff_txt.stdout
    assert "removed_record_set fixture.notes" in diff_txt.stdout
    assert "changed fixture.items" in diff_txt.stdout

    diff_js = _run_cli(
        tmp_path, ["diff", str(lock_a), str(lock_b), "--records", "--json"]
    )
    assert diff_js.returncode == 0, diff_js.stderr
    diff_obj = json.loads(diff_js.stdout)
    assert diff_obj["command"] == "diff"
    assert diff_obj["ok"] is True
    assert diff_obj["result"]["removed_record_sets"] == ["fixture.notes"]
    assert diff_obj["result"]["changed_record_sets"][0]["records_compared"] is True

    # Text and JSON derive output for `license_filter` and `date_window`.
    derived_lic = tmp_path / "derived_lic.lock"
    der_txt = _run_cli(
        tmp_path,
        [
            "derive",
            str(lock_a),
            "--transform",
            "license_filter",
            "--record-set",
            "fixture.items",
            "--allow-license",
            "CC0-1.0",
            "--output",
            str(derived_lic),
        ],
    )
    assert der_txt.returncode == 0, der_txt.stderr
    assert "snapshot sha256:" in der_txt.stdout

    derived_win = tmp_path / "derived_win.lock"
    der_js = _run_cli(
        tmp_path,
        [
            "derive",
            str(lock_a),
            "--transform",
            "date_window",
            "--record-set",
            "fixture.items",
            "--since",
            "2020-01-01",
            "--before",
            "2030-01-01",
            "--output",
            str(derived_win),
            "--json",
        ],
    )
    assert der_js.returncode == 0, der_js.stderr
    der_obj = json.loads(der_js.stdout)
    assert der_obj["command"] == "derive"
    assert der_obj["ok"] is True

    # Text and JSON export output for Parquet, CSV, `--no-croissant`, and `--paper-kit`.
    exp_dir = tmp_path / "cli_export"
    exp_txt = _run_cli(
        tmp_path, ["export", str(derived_lic), str(exp_dir), "--paper-kit"]
    )
    assert exp_txt.returncode == 0, exp_txt.stderr
    assert "exported fixture.items fixture.items.parquet" in exp_txt.stdout
    assert "croissant " in exp_txt.stdout
    assert "references " in exp_txt.stdout
    assert "data_availability " in exp_txt.stdout
    assert (exp_dir / "references.bib").is_file()
    assert (exp_dir / "data_availability.md").is_file()

    exp_dir_csv = tmp_path / "cli_export_csv"
    exp_js = _run_cli(
        tmp_path,
        [
            "export",
            str(derived_lic),
            str(exp_dir_csv),
            "--format",
            "csv",
            "--allow-noncommercial",
            "--no-croissant",
            "--json",
        ],
    )
    assert exp_js.returncode == 0, exp_js.stderr
    exp_obj = json.loads(exp_js.stdout)
    assert exp_obj["command"] == "export"
    assert exp_obj["ok"] is True
    assert exp_obj["result"]["format"] == "csv"
    assert exp_obj["result"]["croissant_path"] is None
    assert exp_obj["result"]["references_path"] is None
    assert exp_obj["result"]["data_availability_path"] is None


def test_cli_derive_and_export_usage_errors(tmp_path: Path) -> None:
    """CLI `derive` and `export` exit 2 on mismatched flags or invalid options."""
    recipe_a = tmp_path / "a.toml"
    recipe_a.write_text(FIXTURE_RECIPE_A, encoding="utf-8")
    lock_a = tmp_path / "a.lock"
    assert (
        _run_cli(tmp_path, ["lock", str(recipe_a), "--output", str(lock_a)]).returncode
        == 0
    )

    for args in (
        [
            "derive",
            str(lock_a),
            "--transform",
            "license_filter",
            "--since",
            "2020-01-01",
            "--output",
            str(tmp_path / "bad.lock"),
        ],
        [
            "derive",
            str(lock_a),
            "--transform",
            "date_window",
            "--mode",
            "commercial",
            "--output",
            str(tmp_path / "bad.lock"),
        ],
        [
            "derive",
            str(lock_a),
            "--transform",
            "nope",
            "--output",
            str(tmp_path / "bad.lock"),
        ],
        ["export", str(lock_a), str(tmp_path / "x"), "--format", "xml"],
    ):
        assert _run_cli(tmp_path, args).returncode == 2


@pytest.mark.anyio
async def test_export_include_files_materializes_rcsb_structures_and_pinned_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`include_files=True` materializes `rcsb.files` and pinned artifacts."""
    # 1. Fixture lock carries a pinned artifact (`fixture.items`).
    _, lock_a, _ = _lock_recipe(tmp_path, monkeypatch, FIXTURE_RECIPE_A, "art")
    art_out = tmp_path / "export-art"
    art_res = provsnap.export(
        lock_a, art_out, allow_noncommercial=True, include_files=True
    )
    assert len(art_res.materialized_files) >= 1
    for path in art_res.materialized_files:
        assert path.is_file()
        assert path.is_relative_to(art_out / "files")

    # 2. Synthetic `rcsb.files` snapshot materializes `<pdb_id>.cif.gz` under `files/`.
    store = tmp_path / "rcsb-store"
    cif_bytes = b"data_1TUP\n_entry.id 1TUP\n#\n"
    raw_digest = digest(cif_bytes)
    content_digest = digest(cif_bytes)
    rcsb_schema = parse_schema(
        {
            "fields": [
                {
                    "name": "_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": "key",
                },
                {
                    "name": "_public_on",
                    "type": "date32",
                    "nullable": True,
                    "hashed": True,
                    "role": "date.public",
                    "basis": "initial_release_date",
                    "bound": "exact",
                    "accession": True,
                },
                {
                    "name": "_public_precision",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "pdb_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "file_kind",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "raw_sha256",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "content_sha256",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": "structure.file",
                },
            ]
        }
    )
    row = {
        "_id": "pdb.file:pdb_00001tup:mmcif",
        "_public_on": dt.date(2020, 1, 1),
        "_public_precision": "day",
        "pdb_id": "pdb_00001tup",
        "file_kind": "mmcif",
        "raw_sha256": raw_digest,
        "content_sha256": content_digest,
        "_license": "CC0-1.0",
        "_license_rule": ["rcsb"],
        "_source": "rcsb",
        "_release": "2026-01-15",
        "_artifact": raw_digest,
    }
    rec_hash = record_sha256(rcsb_schema, row)
    row["_record_sha256"] = rec_hash
    d_root = data_root([(str(row["_id"]), rec_hash)])
    l_root = license_root([(str(row["_id"]), "CC0-1.0")])

    env = {"PROVSNAP_HOME": str(store)}
    registry, reg_ref = read_registry(REGISTRY_PATH.read_bytes())
    async with open_run(
        env,
        platform=sys.platform,
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
        clock=SystemClock(),
        source=random.SystemRandom(),
        notice=lambda _msg: None,
    ) as open_store:
        await open_store.blobs.put_body(cif_bytes, ContentEncoding.IDENTITY)
        table_store = ParquetTableStore(open_store.files)
        async with table_store.open_table("rcsb.files", rcsb_schema) as writer:
            batch = pa.RecordBatch.from_pylist([row], schema=table_schema(rcsb_schema))
            await writer.add(batch)
            rec = await writer.finish()
        await open_store.catalog.add_record_set(rec)
        content: dict[str, Any] = {
            "name": "rcsb-pymol-demo",
            "version": "1",
            "parents": [],
            "sources": [
                {
                    "id": "rcsb",
                    "pin": {
                        "kind": "as_of",
                        "as_of": "2026-01-15",
                        "release": "2026-01-15",
                    },
                    "select": {
                        "ids": ["pdb_00001tup"],
                        "missing": [],
                        "window": None,
                        "record_sets": ["files"],
                        "options": {"files": ["mmcif"]},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "rcsb.files",
                    "tier": "membership",
                    "records": 1,
                    "schema_sha256": rcsb_schema.sha256,
                    "root_sha256": d_root,
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "rcsb.normalize",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            ],
        }
        licensing: dict[str, Any] = {
            "registry": reg_ref.model_dump(),
            "record_sets": [
                {
                    "name": "rcsb.files",
                    "license_root_sha256": l_root,
                    "licenses": {"CC0-1.0": 1},
                }
            ],
            "verdict": compute_verdict(
                ["CC0-1.0"], registry, mode=Mode.REDISTRIBUTION
            ).model_dump(mode="json"),
        }
        doc = {
            "lock_version": 1,
            "snapshot_id": snapshot_id(content),
            "licensing_id": licensing_id(licensing),
            "content": content,
            "licensing": licensing,
            "context": {
                "created_at": "2026-12-08T00:00:00Z",
                "tool": {"name": "provsnap", "version": provsnap.__version__},
                "adapters": [
                    {
                        "id": "rcsb",
                        "distribution": "provsnap",
                        "version": provsnap.__version__,
                    }
                ],
                "environment": {
                    "python": "3.14.0",
                    "pyarrow": "26.0.0",
                    "sqlite": "3.51.0",
                    "platform": "linux-64",
                },
                "retrieval_manifest": None,
                "retrievals": [
                    {
                        "source": "rcsb",
                        "started_at": "2026-12-08T00:00:00Z",
                        "finished_at": "2026-12-08T00:00:01Z",
                        "upstream_state": None,
                    }
                ],
            },
        }
        lock_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
        read_lock(lock_bytes)
        await open_store.write_snapshot(lock_bytes, manifest=None)

    rcsb_lock = tmp_path / "rcsb.lock"
    rcsb_lock.write_bytes(lock_bytes)
    out_dir = tmp_path / "rcsb-export"
    res = await export_run(rcsb_lock, out_dir, include_files=True, environ=env)
    expected_cif = out_dir / "files" / "pdb_00001tup.cif.gz"
    assert res.materialized_files == (expected_cif,)
    assert expected_cif.read_bytes() == cif_bytes

    # CLI `--include-files --json` reports `materialized_files`.
    cli_out = tmp_path / "cli-rcsb-export"
    proc = _run_cli(
        tmp_path,
        ["export", str(rcsb_lock), str(cli_out), "--include-files", "--json"],
        env_extra={"PROVSNAP_HOME": str(store)},
    )
    assert proc.returncode == 0, proc.stderr
    cli_obj = json.loads(proc.stdout)
    assert cli_obj["result"]["materialized_files"] == [
        str(cli_out / "files" / "pdb_00001tup.cif.gz")
    ]


@pytest.mark.anyio
async def test_export_include_files_materializes_huggingface_files(
    tmp_path: Path,
) -> None:
    """`include_files=True` materializes verified `huggingface.files` blobs safely."""
    store = tmp_path / "hf-store"
    csv_bytes = b"sepal_length,species\n5.1,setosa\n"
    raw_digest = digest(csv_bytes)
    hf_schema = parse_schema(
        {
            "fields": [
                {
                    "name": "_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": "key",
                },
                {
                    "name": "_public_on",
                    "type": "date32",
                    "nullable": True,
                    "hashed": True,
                    "role": "date.public",
                    "basis": "created_at",
                    "bound": "exact",
                    "accession": True,
                },
                {
                    "name": "_public_precision",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "repo_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "path",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "raw_sha256",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
            ]
        }
    )
    row = {
        "_id": "hf.file:dataset:scikit-learn/iris:data/Iris.csv",
        "_public_on": dt.date(2024, 1, 1),
        "_public_precision": "day",
        "repo_id": "dataset:scikit-learn/iris",
        "path": "data/Iris.csv",
        "raw_sha256": raw_digest,
        "_license": "CC0-1.0",
        "_license_rule": ["huggingface"],
        "_source": "huggingface",
        "_release": "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d",
        "_artifact": raw_digest,
    }
    rec_hash = record_sha256(hf_schema, row)
    row["_record_sha256"] = rec_hash
    d_root = data_root([(str(row["_id"]), rec_hash)])
    l_root = license_root([(str(row["_id"]), "CC0-1.0")])

    env = {"PROVSNAP_HOME": str(store)}
    registry, reg_ref = read_registry(REGISTRY_PATH.read_bytes())
    async with open_run(
        env,
        platform=sys.platform,
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
        clock=SystemClock(),
        source=random.SystemRandom(),
        notice=lambda _msg: None,
    ) as open_store:
        await open_store.blobs.put_body(csv_bytes, ContentEncoding.IDENTITY)
        table_store = ParquetTableStore(open_store.files)
        async with table_store.open_table("huggingface.files", hf_schema) as writer:
            batch = pa.RecordBatch.from_pylist([row], schema=table_schema(hf_schema))
            await writer.add(batch)
            rec = await writer.finish()
        await open_store.catalog.add_record_set(rec)
        content: dict[str, Any] = {
            "name": "hf-export-demo",
            "version": "1",
            "parents": [],
            "sources": [
                {
                    "id": "huggingface",
                    "pin": {
                        "kind": "release",
                        "as_of": None,
                        "release": "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d",
                    },
                    "select": {
                        "ids": ["dataset:scikit-learn/iris"],
                        "missing": [],
                        "window": None,
                        "record_sets": ["files"],
                        "options": {},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "huggingface.files",
                    "tier": "exact",
                    "records": 1,
                    "schema_sha256": hf_schema.sha256,
                    "root_sha256": d_root,
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "huggingface.normalize",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            ],
        }
        licensing: dict[str, Any] = {
            "registry": reg_ref.model_dump(),
            "record_sets": [
                {
                    "name": "huggingface.files",
                    "license_root_sha256": l_root,
                    "licenses": {"CC0-1.0": 1},
                }
            ],
            "verdict": compute_verdict(
                ["CC0-1.0"], registry, mode=Mode.REDISTRIBUTION
            ).model_dump(mode="json"),
        }
        doc = {
            "lock_version": 1,
            "snapshot_id": snapshot_id(content),
            "licensing_id": licensing_id(licensing),
            "content": content,
            "licensing": licensing,
            "context": {
                "created_at": "2026-12-08T00:00:00Z",
                "tool": {"name": "provsnap", "version": provsnap.__version__},
                "adapters": [
                    {
                        "id": "huggingface",
                        "distribution": "provsnap",
                        "version": provsnap.__version__,
                    }
                ],
                "environment": {
                    "python": "3.14.0",
                    "pyarrow": "26.0.0",
                    "sqlite": "3.51.0",
                    "platform": "linux-64",
                },
                "retrieval_manifest": None,
                "retrievals": [
                    {
                        "source": "huggingface",
                        "started_at": "2026-12-08T00:00:00Z",
                        "finished_at": "2026-12-08T00:00:01Z",
                        "upstream_state": None,
                    }
                ],
            },
        }
        lock_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
        read_lock(lock_bytes)
        await open_store.write_snapshot(lock_bytes, manifest=None)

    hf_lock = tmp_path / "hf.lock"
    hf_lock.write_bytes(lock_bytes)
    out_dir = tmp_path / "hf-export"
    res = await export_run(hf_lock, out_dir, include_files=True, environ=env)
    expected_csv = (
        out_dir
        / "files"
        / "huggingface"
        / "dataset"
        / "scikit-learn"
        / "iris"
        / "data"
        / "Iris.csv"
    )
    assert res.materialized_files == (expected_csv,)
    assert expected_csv.read_bytes() == csv_bytes

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""End-to-end unit and integration tests for `bundle` and `sync` (ADR 0098)."""

import json
import os
import random
import stat
import subprocess
import sys
import warnings
import zipfile
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pytest
from anyio import to_thread
from exact_errors import untyped

import provsnap
import provsnap.aio
from provsnap._clock import SystemClock
from provsnap._core.bundles import (
    BUNDLE_VERSION,
    BundledRecordSet,
    BundleManifest,
    OmissionEntry,
    manifest_to_bytes,
)
from provsnap._core.canonical import DIGEST_PREFIX, JsonValue, canonical_json, digest
from provsnap._core.errors import (
    DriftDetectedError,
    InputFileRefusedError,
    IntegrityError,
    LicenseBlockedError,
    UnexpectedSnapshotIdError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.licensing import UNVERIFIED, Mode, compute_verdict, read_registry
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._core.records import record_sha256
from provsnap._core.schema import Schema, parse_schema
from provsnap._engine.bundling import BUNDLE_TIMESTAMP, bundle_run
from provsnap._engine.syncing import sync_result_of, sync_run
from provsnap._store.disk import Access
from provsnap._store.errors import ManifestMismatchError
from provsnap._store.layout import TABLE_NAME, TABLES, table_path
from provsnap._store.store import open_run
from provsnap._store.tables import ParquetTableStore, write_table_bytes
from storecheck import check_store
from tablecheck import check_tables

ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = ROOT / "src" / "provsnap" / "licenses" / "registry.toml"

FIXTURE_RECIPE = """\
name = "bundle-demo"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items", "notes"]
"""


def _lock_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, provsnap.LockResult]:
    store = tmp_path / "store_a"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    result = provsnap.lock(recipe, output=lock_path)
    return store, lock_path, result


async def _build_mixed_snapshot(
    store_dir: Path,
    lock_path: Path,
    licenses: list[str],
) -> tuple[Path, pa.Table, Schema]:
    """Create a real stored snapshot with caller-chosen per-row licenses."""
    description = parse_schema(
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
                    "name": "label",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
            ]
        }
    )
    rows: list[dict[str, object]] = []
    for idx, lic in enumerate(licenses, start=1):
        row_data: dict[str, object] = {
            "_id": f"fixture.item:r{idx:03d}",
            "_public_on": None,
            "_public_precision": "unknown",
            "label": f"val-{idx}",
        }
        rhash = record_sha256(description, row_data)
        rows.append(
            {
                **row_data,
                "_source": "fixture",
                "_release": "2026.1",
                "_artifact": digest(b"synthetic"),
                "_license": lic,
                "_license_rule": [],
                "_record_sha256": rhash,
            }
        )

    batch = pa.RecordBatch.from_pylist(
        rows,
        schema=pa.schema(
            [
                pa.field("_id", pa.string(), nullable=False),
                pa.field("_public_on", pa.date32(), nullable=True),
                pa.field("_public_precision", pa.string(), nullable=False),
                pa.field("label", pa.string(), nullable=False),
                pa.field("_source", pa.string(), nullable=False),
                pa.field("_release", pa.string(), nullable=True),
                pa.field("_artifact", pa.string(), nullable=False),
                pa.field("_license", pa.string(), nullable=False),
                pa.field("_license_rule", pa.list_(pa.string()), nullable=False),
                pa.field("_record_sha256", pa.string(), nullable=False),
            ]
        ),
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
        source=random.Random(7),  # noqa: S311 - deterministic test run
        notice=lambda _: None,
    ) as run_store:
        tables = ParquetTableStore(run_store.files)
        async with tables.open_table("fixture.items", description) as writer:
            await writer.add(batch)
            table_rec = await writer.finish()
        await run_store.catalog.add_record_set(table_rec)

        counts: dict[str, JsonValue] = dict(sorted(Counter(licenses).items()))
        verdict = compute_verdict(licenses, registry, mode=Mode.REDISTRIBUTION)
        content: dict[str, JsonValue] = {
            "name": "mixed-demo",
            "version": "1",
            "parents": [],
            "sources": [
                {
                    "id": "fixture",
                    "pin": {"kind": "release", "as_of": None, "release": "2026.1"},
                    "select": {
                        "ids": (
                            [f"r{i:03d}" for i in range(1, len(licenses) + 1)]
                            if licenses
                            else None
                        ),
                        "missing": [],
                        "record_sets": ["items"],
                        "window": None,
                        "options": {},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "fixture.items",
                    "tier": "exact",
                    "records": table_rec.records,
                    "schema_sha256": table_rec.schema_sha256,
                    "root_sha256": table_rec.root_sha256,
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "fixture.items",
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
        licensing: dict[str, JsonValue] = {
            "registry": {"version": reg_ref.version, "sha256": reg_ref.sha256},
            "record_sets": [
                {
                    "name": "fixture.items",
                    "license_root_sha256": table_rec.license_root_sha256,
                    "licenses": counts,
                }
            ],
            "verdict": verdict.model_dump(mode="json"),
        }
        doc: dict[str, JsonValue] = {
            "lock_version": 1,
            "snapshot_id": digest(canonical_json(content)),
            "licensing_id": digest(canonical_json(licensing)),
            "content": content,
            "licensing": licensing,
            "context": {
                "created_at": "2026-12-08T00:00:00Z",
                "tool": {"name": "provsnap", "version": "0.1.0"},
                "adapters": [],
                "environment": {
                    "python": "3.14.0",
                    "pyarrow": "26.0.0",
                    "sqlite": "3.46.0",
                    "platform": "linux-64",
                },
                "retrievals": [],
                "retrieval_manifest": None,
            },
        }
        lock_bytes = canonical_json(doc) + b"\n"
        await run_store.write_snapshot(lock_bytes, manifest=None)
        await to_thread.run_sync(lambda: lock_path.write_bytes(lock_bytes))

    return lock_path, pa.Table.from_batches([batch]), description


def _rewrite_zip(
    src: Path,
    dst: Path,
    *,
    replace: dict[str, bytes] | None = None,
    add: list[tuple[str, bytes, int | None]] | None = None,
    drop: set[str] | None = None,
) -> Path:
    replace = replace or {}
    drop = drop or set()
    with (
        zipfile.ZipFile(src, "r") as zin,
        zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout,
    ):
        for info in zin.infolist():
            if info.filename in drop:
                continue
            payload = replace.get(info.filename, zin.read(info.filename))
            new_info = zipfile.ZipInfo(
                filename=info.filename, date_time=BUNDLE_TIMESTAMP
            )
            new_info.compress_type = zipfile.ZIP_DEFLATED
            new_info.external_attr = info.external_attr
            zout.writestr(new_info, payload)
        for name, payload, mode in add or []:
            extra = zipfile.ZipInfo(filename=name, date_time=BUNDLE_TIMESTAMP)
            extra.compress_type = zipfile.ZIP_DEFLATED
            extra.external_attr = (0o100644 if mode is None else mode) << 16
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                zout.writestr(extra, payload)
    return dst


def test_complete_fixture_round_trip_bundle_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Complete snapshot bundles deterministically and syncs into a clean store."""
    _store_a, lock_path, lock_res = _lock_fixture(tmp_path, monkeypatch)
    orig_items = provsnap.read_table(lock_path, "fixture.items")
    orig_notes = provsnap.read_table(lock_path, "fixture.notes")

    bundle_one = tmp_path / "bundle1.zip"
    bundle_two = tmp_path / "bundle2.zip"
    res1 = provsnap.bundle(lock_res, bundle_one)
    res2 = provsnap.bundle(lock_path, bundle_two)

    assert res1.complete is True
    assert res1.manifest == res2.manifest
    assert res1.snapshot_id == lock_res.snapshot_id
    assert bundle_one.read_bytes() == bundle_two.read_bytes()

    with zipfile.ZipFile(bundle_one, "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert "snapshot.lock" in names
        assert "bundle.json" in names
        assert "ATTRIBUTION.md" in names
        assert "LICENSES/CC0-1.0.txt" in names
        assert any(n.startswith("blobs/sha256/") for n in names)
        assert any(n.startswith("manifests/") for n in names)

    # Sync into a fresh store_b
    store_b = tmp_path / "store_b"
    monkeypatch.setenv("PROVSNAP_HOME", str(store_b))
    sync_res = provsnap.sync(
        lock_path, from_bundle=bundle_one, expect_id=lock_res.snapshot_id
    )
    assert sync_res.partial is False
    assert sync_res.source == "bundle"
    assert sync_res.admitted_tables == 2
    assert sync_res.admitted_blobs > 0

    # Local verify, `read_table`, `storecheck`, and `tablecheck` all pass cleanly.
    report = provsnap.verify(lock_path)
    assert report.ok is True
    assert provsnap.read_table(lock_path, "fixture.items").equals(orig_items)
    assert provsnap.read_table(lock_path, "fixture.notes").equals(orig_notes)
    assert check_store(store_b) == []
    assert check_tables(lock_path, store_b) == []

    # Re-syncing a second time hits the reusable table path.
    sync_again = provsnap.sync(lock_path, from_bundle=bundle_one)
    assert sync_again.partial is False

    # Local-store sync without `--from` succeeds.
    local_sync = provsnap.sync(lock_path)
    assert local_sync.source == "store"
    assert local_sync.partial is False


@pytest.mark.anyio
async def test_aio_bundle_and_sync_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.aio.bundle` and `provsnap.aio.sync` work asynchronously."""
    _store_a, lock_path, _res = _lock_fixture(tmp_path, monkeypatch)
    bundle_path = tmp_path / "aio.zip"
    bres = await provsnap.aio.bundle(lock_path, bundle_path, include_blobs=False)
    assert bres.complete is True
    assert bres.manifest.blobs == ()

    store_b = tmp_path / "store_b"
    monkeypatch.setenv("PROVSNAP_HOME", str(store_b))
    sres = await provsnap.aio.sync(lock_path, from_bundle=bundle_path)
    assert sres.partial is False
    assert sres.admitted_tables == 2
    assert sres.admitted_blobs == 0
    assert check_store(store_b) == []


@pytest.mark.anyio
async def test_mixed_license_partial_and_by_reference_bundles(
    tmp_path: Path,
) -> None:
    """Mixed licenses produce `rows_only`, respect flags, and honor exit codes."""
    store_a = tmp_path / "store_a"
    lock_path = tmp_path / "mixed.lock"
    await _build_mixed_snapshot(
        store_a, lock_path, ["CC0-1.0", "CC-BY-NC-4.0", UNVERIFIED]
    )
    env_a = {"PROVSNAP_HOME": str(store_a)}

    # `--require-complete` exits 3 (`LicenseBlockedError`) and writes no bundle.
    blocked_zip = tmp_path / "blocked.zip"
    with pytest.raises(LicenseBlockedError, match="omitted 2 row"):
        await bundle_run(lock_path, blocked_zip, environ=env_a, require_complete=True)
    assert not blocked_zip.exists()

    # Default bundle omits CC-BY-NC-4.0 and unverified -> 1 of 3 rows
    partial_zip = tmp_path / "partial.zip"
    res = await bundle_run(lock_path, partial_zip, environ=env_a)
    assert res.complete is False
    rs = res.manifest.record_sets[0]
    assert (rs.mode, rs.bundled_rows, rs.total_rows) == ("rows_only", 1, 3)
    assert rs.omissions == (
        OmissionEntry(license="CC-BY-NC-4.0", count=1, reason="non_commercial"),
        OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
    )

    # With allow_noncommercial=True -> 2 of 3 rows (unverified still never travels!)
    nc_zip = tmp_path / "nc.zip"
    res_nc = await bundle_run(
        lock_path, nc_zip, environ=env_a, allow_noncommercial=True
    )
    assert res_nc.manifest.record_sets[0].bundled_rows == 2
    assert res_nc.manifest.record_sets[0].omissions == (
        OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
    )

    # Sync partial bundle into fresh store_b WITHOUT allow_partial -> exit 5
    store_b = tmp_path / "store_b"
    env_b = {"PROVSNAP_HOME": str(store_b)}
    with pytest.raises(DriftDetectedError, match="verified, partial: 1 of 3 rows") as e:
        await sync_run(lock_path, from_bundle=partial_zip, environ=env_b)
    attached = sync_result_of(e.value)
    assert attached is not None
    assert attached.partial is True
    assert attached.admitted_tables == 0
    assert not list((store_b / TABLES).glob(f"*/{TABLE_NAME}"))
    assert check_store(store_b) == []

    # Sync WITH allow_partial=True -> exit 0, store remains consistent
    sres = await sync_run(
        lock_path, from_bundle=partial_zip, allow_partial=True, environ=env_b
    )
    assert sres.partial is True
    assert sres.record_sets[0].synced_rows == 1
    assert sres.admitted_tables == 0
    assert check_store(store_b) == []

    # All-unverified snapshot produces `mode="by_reference"` with zero Parquet files.
    store_ref = tmp_path / "store_ref"
    lock_ref = tmp_path / "ref.lock"
    await _build_mixed_snapshot(store_ref, lock_ref, [UNVERIFIED, UNVERIFIED])
    ref_zip = tmp_path / "ref.zip"
    ref_res = await bundle_run(
        lock_ref, ref_zip, environ={"PROVSNAP_HOME": str(store_ref)}
    )
    assert ref_res.manifest.record_sets[0].mode == "by_reference"
    assert ref_res.manifest.record_sets[0].bundled_rows == 0
    with zipfile.ZipFile(ref_zip, "r") as zf:
        assert not any(n.endswith(".parquet") for n in zf.namelist())

    store_c = tmp_path / "store_c"
    with pytest.raises(DriftDetectedError, match="verified, partial: 0 of 2 rows"):
        await sync_run(
            lock_ref, from_bundle=ref_zip, environ={"PROVSNAP_HOME": str(store_c)}
        )
    ref_sync = await sync_run(
        lock_ref,
        from_bundle=ref_zip,
        allow_partial=True,
        environ={"PROVSNAP_HOME": str(store_c)},
    )
    assert ref_sync.partial is True
    assert check_store(store_c) == []


@pytest.mark.anyio
async def test_tampered_partial_bundles_rejected_with_zero_admitted(
    tmp_path: Path,
) -> None:
    """Fabricated, dropped, and altered rows in `rows_only` bundles all exit 4."""
    store_a = tmp_path / "store_a"
    lock_path = tmp_path / "mixed.lock"
    full_table, description = (
        await _build_mixed_snapshot(
            store_a, lock_path, ["CC0-1.0", "CC0-1.0", UNVERIFIED]
        )
    )[1:]
    bundle_zip = tmp_path / "valid_partial.zip"
    res = await bundle_run(
        lock_path, bundle_zip, environ={"PROVSNAP_HOME": str(store_a)}
    )
    rs = res.manifest.record_sets[0]
    hex_digest = rs.record_set_digest.removeprefix(DIGEST_PREFIX)
    parquet_member = f"tables/{hex_digest}.parquet"

    # 1. Fabricated row added (2 rows where one is not in the index).
    fab_row = {
        "_id": "fixture.item:r999",
        "_public_on": None,
        "_public_precision": "unknown",
        "label": "fabricated",
        "_source": "fixture",
        "_release": "2026.1",
        "_artifact": digest(b"synthetic"),
        "_license": "CC0-1.0",
        "_license_rule": [],
        "_record_sha256": record_sha256(
            description,
            {
                "_id": "fixture.item:r999",
                "_public_on": None,
                "_public_precision": "unknown",
                "label": "fabricated",
            },
        ),
    }
    fab_table = pa.concat_tables(
        [
            full_table.slice(0, 1),
            pa.Table.from_pylist([fab_row], schema=full_table.schema),
        ]
    )
    fab_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "fabricated.zip",
        replace={
            parquet_member: write_table_bytes("fixture.items", description, fab_table)
        },
    )
    store_fab = tmp_path / "store_fab"
    with pytest.raises(IntegrityError, match="fabricated"):
        await sync_run(
            lock_path,
            from_bundle=fab_zip,
            allow_partial=True,
            environ={"PROVSNAP_HOME": str(store_fab)},
        )
    assert not list((store_fab / TABLES).glob(f"*/{TABLE_NAME}"))
    assert check_store(store_fab) == []

    # 2. Dropped row (only 1 row in parquet while manifest still says 2 bundled)
    dropped_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "dropped.zip",
        replace={
            parquet_member: write_table_bytes(
                "fixture.items", description, full_table.slice(0, 1)
            )
        },
    )
    store_drop = tmp_path / "store_drop"
    with pytest.raises(IntegrityError, match="has 1 rows, not 2"):
        await sync_run(
            lock_path,
            from_bundle=dropped_zip,
            allow_partial=True,
            environ={"PROVSNAP_HOME": str(store_drop)},
        )
    assert check_store(store_drop) == []

    # Step 2b: dropped row with forged manifest claiming 1 bundled and 2 omitted.
    forged_manifest = BundleManifest(
        bundle_version=BUNDLE_VERSION,
        snapshot_id=res.snapshot_id,
        licensing_id=res.licensing_id,
        record_sets=(
            BundledRecordSet(
                name=rs.name,
                mode="rows_only",
                complete=False,
                total_rows=3,
                bundled_rows=1,
                record_set_digest=rs.record_set_digest,
                root_sha256=rs.root_sha256,
                license_root_sha256=rs.license_root_sha256,
                omissions=(
                    OmissionEntry(license=UNVERIFIED, count=2, reason="unverified"),
                ),
            ),
        ),
    )
    forged_drop_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "forged_drop.zip",
        replace={
            "bundle.json": manifest_to_bytes(forged_manifest),
            parquet_member: write_table_bytes(
                "fixture.items", description, full_table.slice(0, 1)
            ),
        },
    )
    store_fdrop = tmp_path / "store_fdrop"
    with pytest.raises(IntegrityError, match="do not reconcile"):
        await sync_run(
            lock_path,
            from_bundle=forged_drop_zip,
            allow_partial=True,
            environ={"PROVSNAP_HOME": str(store_fdrop)},
        )
    assert check_store(store_fdrop) == []

    # 3. Altered row value (keeping old hash -> caught by row hash recomputation)
    altered_rows = full_table.slice(0, 2).to_pylist()
    altered_rows[0]["label"] = "TAMPERED"
    altered_table = pa.Table.from_pylist(altered_rows, schema=full_table.schema)
    altered_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "altered.zip",
        replace={
            parquet_member: write_table_bytes(
                "fixture.items", description, altered_table
            )
        },
    )
    store_alt = tmp_path / "store_alt"
    with pytest.raises(IntegrityError):
        await sync_run(
            lock_path,
            from_bundle=altered_zip,
            allow_partial=True,
            environ={"PROVSNAP_HOME": str(store_alt)},
        )
    assert check_store(store_alt) == []

    # Step 3b: altered row value with updated `_record_sha256` fails against index.
    altered_rows[0]["_record_sha256"] = record_sha256(
        description,
        {
            "_id": altered_rows[0]["_id"],
            "_public_on": None,
            "_public_precision": "unknown",
            "label": "TAMPERED",
        },
    )
    rehashed_table = pa.Table.from_pylist(altered_rows, schema=full_table.schema)
    rehashed_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "rehashed.zip",
        replace={
            parquet_member: write_table_bytes(
                "fixture.items", description, rehashed_table
            )
        },
    )
    store_rehash = tmp_path / "store_rehash"
    with pytest.raises(IntegrityError, match="does not match the verified index"):
        await sync_run(
            lock_path,
            from_bundle=rehashed_zip,
            allow_partial=True,
            environ={"PROVSNAP_HOME": str(store_rehash)},
        )
    assert check_store(store_rehash) == []


@pytest.mark.anyio
async def test_hostile_archives_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zip Slip, duplicates, symlinks, size/member caps, and garbage zips fail."""
    _store_a, lock_path, _lock_res = _lock_fixture(tmp_path, monkeypatch)
    bundle_zip = tmp_path / "good.zip"
    provsnap.bundle(lock_path, bundle_zip)

    # 1. Zip Slip member `../../evil.txt`.
    slip_zip = _rewrite_zip(
        bundle_zip, tmp_path / "slip.zip", add=[("../../evil.txt", b"pwned", None)]
    )
    store_slip = tmp_path / "store_slip"
    with pytest.raises(IntegrityError, match="parent-directory"):
        await sync_run(
            lock_path,
            from_bundle=slip_zip,
            environ={"PROVSNAP_HOME": str(store_slip)},
        )
    assert not store_slip.exists()
    assert not (tmp_path / "evil.txt").exists()

    # 2. Duplicate zip member
    dup_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "dup.zip",
        add=[("ATTRIBUTION.md", b"duplicate", None)],
    )
    with pytest.raises(IntegrityError, match="duplicate member"):
        await sync_run(
            lock_path,
            from_bundle=dup_zip,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_dup")},
        )

    # 3. Symlink member in zip
    sym_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "sym.zip",
        add=[("LICENSES/MIT.txt", b"/etc/passwd", stat.S_IFLNK | 0o777)],
    )
    with pytest.raises(IntegrityError, match="non-regular file mode"):
        await sync_run(
            lock_path,
            from_bundle=sym_zip,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_sym")},
        )

    # 4. Member count cap and uncompressed size cap
    with pytest.raises(IntegrityError, match="exceeding the cap"):
        await sync_run(
            lock_path,
            from_bundle=bundle_zip,
            max_members=2,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_cap1")},
        )
    with pytest.raises(IntegrityError, match="exceeds the cap"):
        await sync_run(
            lock_path,
            from_bundle=bundle_zip,
            max_uncompressed_bytes=64,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_cap2")},
        )

    # 5. Non-zip file raises `IntegrityError`.
    not_zip = tmp_path / "garbage.zip"
    await to_thread.run_sync(lambda: not_zip.write_bytes(b"not a zip"))
    with pytest.raises(IntegrityError, match="not a valid zip"):
        await sync_run(
            lock_path,
            from_bundle=not_zip,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_nz")},
        )

    # 6. Symlink bundle path raises `InputFileRefusedError` (exit 2).
    link_bundle = tmp_path / "link.zip"
    await to_thread.run_sync(lambda: link_bundle.symlink_to(bundle_zip))
    with pytest.raises(InputFileRefusedError, match="is a link"):
        await sync_run(
            lock_path,
            from_bundle=link_bundle,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_lnk")},
        )


@pytest.mark.anyio
async def test_tampered_complete_bundles_and_usage_errors_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tampered blobs/tables, bad options, and missing store items fail cleanly."""
    store_a, lock_path, lock_res = _lock_fixture(tmp_path, monkeypatch)
    bundle_zip = tmp_path / "good.zip"
    bres = provsnap.bundle(lock_path, bundle_zip)

    # 1. Tampered blob -> exit 4, zero files admitted
    first_blob = bres.manifest.blobs[0]
    blob_member = f"blobs/sha256/{first_blob.removeprefix(DIGEST_PREFIX)}"
    bad_blob_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "bad_blob.zip",
        replace={blob_member: b"corrupted bytes"},
    )
    store_bb = tmp_path / "store_bb"
    with pytest.raises(IntegrityError, match="not its declared digest"):
        await sync_run(
            lock_path,
            from_bundle=bad_blob_zip,
            environ={"PROVSNAP_HOME": str(store_bb)},
        )
    assert not list((store_bb / TABLES).glob(f"*/{TABLE_NAME}"))
    assert check_store(store_bb) == []

    # 2. Tampered complete table -> exit 4, zero files admitted
    first_rs = bres.manifest.record_sets[0]
    tbl_member = (
        f"tables/{first_rs.record_set_digest.removeprefix(DIGEST_PREFIX)}.parquet"
    )
    bad_tbl_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "bad_tbl.zip",
        replace={tbl_member: b"not a parquet file"},
    )
    store_bt = tmp_path / "store_bt"
    with pytest.raises(IntegrityError):
        await sync_run(
            lock_path,
            from_bundle=bad_tbl_zip,
            environ={"PROVSNAP_HOME": str(store_bt)},
        )
    assert not list((store_bt / TABLES).glob(f"*/{TABLE_NAME}"))
    assert check_store(store_bt) == []

    # 3. `expect_id` mismatch raises `UnexpectedSnapshotIdError` (exit 4).
    with pytest.raises(UnexpectedSnapshotIdError):
        await sync_run(
            lock_path,
            from_bundle=bundle_zip,
            expect_id="sha256:" + "0" * 64,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_id")},
        )

    # 4. Usage errors on bad option types and missing store / table
    with pytest.raises(UsageError):
        await sync_run(
            lock_path,
            from_bundle=bundle_zip,
            allow_partial=untyped(1),
            environ={"PROVSNAP_HOME": str(tmp_path / "store_u")},
        )
    with pytest.raises(UsageError):
        await bundle_run(
            lock_path,
            tmp_path / "u.zip",
            allow_noncommercial=untyped(1),
            environ={"PROVSNAP_HOME": str(tmp_path / "store_u")},
        )
    with pytest.raises(UsageError):
        await bundle_run(
            lock_path,
            tmp_path / "u.zip",
            require_complete=untyped(1),
            environ={"PROVSNAP_HOME": str(tmp_path / "store_u")},
        )
    with pytest.raises(UsageError):
        await bundle_run(
            lock_path,
            tmp_path / "u.zip",
            include_blobs=untyped(1),
            environ={"PROVSNAP_HOME": str(tmp_path / "store_u")},
        )
    with pytest.raises(UsageError, match="is a directory"):
        await bundle_run(
            lock_path,
            tmp_path,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_u")},
        )
    with pytest.raises(VerifyAbsentError, match="no store lies"):
        await bundle_run(
            lock_path,
            tmp_path / "missing_store.zip",
            environ={"PROVSNAP_HOME": str(tmp_path / "does_not_exist")},
        )

    # Missing table in store raises `VerifyAbsentError`.
    parsed_lock = read_lock(await to_thread.run_sync(lock_path.read_bytes))
    e0 = parsed_lock.content.record_sets[0]
    l0 = parsed_lock.licensing.record_sets[0]
    d0 = record_set_digest(e0.root_sha256, e0.schema_sha256, l0.license_root_sha256)
    await to_thread.run_sync((store_a / table_path(d0)).unlink)
    with pytest.raises(VerifyAbsentError, match="lacks the table"):
        await bundle_run(
            lock_path,
            tmp_path / "missing_table.zip",
            environ={"PROVSNAP_HOME": str(store_a)},
        )
    assert lock_res.snapshot_id == parsed_lock.snapshot_id


def _run_cli(
    tmp_path: Path, store: Path, args: list[str]
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PROVSNAP_HOME": str(store),
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    return subprocess.run(  # noqa: S603 - running local interpreter on package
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


@pytest.mark.anyio
async def test_cli_bundle_and_sync_end_to_end(tmp_path: Path) -> None:
    """CLI `bundle` and `sync` cover exit codes 0, 3, 4, and 5 in text and JSON."""
    store_a = tmp_path / "cli_store_a"
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "cli.lock"

    locked = _run_cli(
        tmp_path, store_a, ["lock", str(recipe), "--output", str(lock_path)]
    )
    assert locked.returncode == 0, locked.stderr

    # `bundle --json` (exit 0) and text mode.
    bundle_zip = tmp_path / "cli.zip"
    bundled = _run_cli(
        tmp_path, store_a, ["bundle", str(lock_path), str(bundle_zip), "--json"]
    )
    assert bundled.returncode == 0, bundled.stderr
    bobj = json.loads(bundled.stdout)
    assert bobj["ok"] is True
    assert bobj["command"] == "bundle"
    assert bobj["result"]["complete"] is True

    bundled_txt = _run_cli(
        tmp_path, store_a, ["bundle", str(lock_path), str(tmp_path / "cli2.zip")]
    )
    assert bundled_txt.returncode == 0, bundled_txt.stderr
    assert "status complete" in bundled_txt.stdout

    # `sync --from` into fresh `store_b` (exit 0).
    store_b = tmp_path / "cli_store_b"
    synced = _run_cli(
        tmp_path,
        store_b,
        ["sync", str(lock_path), "--from", str(bundle_zip), "--json"],
    )
    assert synced.returncode == 0, synced.stderr
    sobj = json.loads(synced.stdout)
    assert sobj["ok"] is True
    assert sobj["result"]["partial"] is False

    # `sync` without `--from` in text mode (exit 0).
    local = _run_cli(tmp_path, store_b, ["sync", str(lock_path)])
    assert local.returncode == 0, local.stderr
    assert "verified fixture.items:" in local.stdout

    # Mixed-license CLI tests: exit 3, exit 5 (partial), and exit 0 (`--allow-partial`).
    store_m = tmp_path / "cli_store_m"
    mixed_lock = tmp_path / "cli_mixed.lock"
    await _build_mixed_snapshot(store_m, mixed_lock, ["CC0-1.0", UNVERIFIED])

    blocked = _run_cli(
        tmp_path,
        store_m,
        [
            "bundle",
            str(mixed_lock),
            str(tmp_path / "no.zip"),
            "--require-complete",
            "--json",
        ],
    )
    assert blocked.returncode == 3
    assert json.loads(blocked.stdout)["exit_code"] == 3

    partial_zip = tmp_path / "cli_partial.zip"
    partial_b = _run_cli(
        tmp_path, store_m, ["bundle", str(mixed_lock), str(partial_zip)]
    )
    assert partial_b.returncode == 0
    assert "status partial" in partial_b.stdout

    store_p = tmp_path / "cli_store_p"
    sync_refused = _run_cli(
        tmp_path,
        store_p,
        ["sync", str(mixed_lock), "--from", str(partial_zip), "--json"],
    )
    assert sync_refused.returncode == 5
    refused_obj = json.loads(sync_refused.stdout)
    assert refused_obj["exit_code"] == 5
    assert refused_obj["result"]["partial"] is True

    sync_allowed = _run_cli(
        tmp_path,
        store_p,
        ["sync", str(mixed_lock), "--from", str(partial_zip), "--allow-partial"],
    )
    assert sync_allowed.returncode == 0, sync_allowed.stderr
    assert "verified, partial: 1 of 2 rows" in sync_allowed.stdout

    # Hostile zip -> exit 4
    bad_zip = _rewrite_zip(
        bundle_zip, tmp_path / "cli_bad.zip", add=[("../../evil.txt", b"x", None)]
    )
    sync_bad = _run_cli(
        tmp_path,
        tmp_path / "cli_store_bad",
        ["sync", str(lock_path), "--from", str(bad_zip), "--json"],
    )
    assert sync_bad.returncode == 4
    assert json.loads(sync_bad.stdout)["exit_code"] == 4


@pytest.mark.anyio
async def test_bundle_edge_cases_and_store_manifest_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundling handles empty sets, missing parent paths, and corrupt manifests."""
    # Empty zero-row snapshot bundles as complete with zero blobs.
    store_empty = tmp_path / "store_empty"
    lock_empty = tmp_path / "empty.lock"
    await _build_mixed_snapshot(store_empty, lock_empty, [])
    empty_zip = tmp_path / "empty.zip"
    empty_res = await bundle_run(
        lock_empty,
        empty_zip,
        environ={"PROVSNAP_HOME": str(store_empty)},
        notice=lambda _: None,
    )
    assert empty_res.complete is True
    assert empty_res.manifest.blobs == ()
    assert empty_res.manifest.record_sets[0].total_rows == 0

    # Nonexistent output parent directory raises `UsageError`.
    with pytest.raises(UsageError, match="does not exist"):
        await bundle_run(
            lock_empty,
            tmp_path / "no-such-dir" / "out.zip",
            environ={"PROVSNAP_HOME": str(store_empty)},
        )

    # Tampered retrieval manifest in store raises `ManifestMismatchError`.
    store_a, lock_path, _res = _lock_fixture(tmp_path, monkeypatch)
    manifests = list((store_a / "snapshots").rglob("retrieval-*.jsonl"))
    assert len(manifests) == 1
    manifest_file = manifests[0]
    original_bytes = await to_thread.run_sync(manifest_file.read_bytes)
    await to_thread.run_sync(lambda: manifest_file.chmod(0o644))
    await to_thread.run_sync(lambda: manifest_file.write_bytes(b"tampered\n"))
    with pytest.raises(ManifestMismatchError, match="does not match"):
        await bundle_run(
            lock_path,
            tmp_path / "bad_manifest.zip",
            environ={"PROVSNAP_HOME": str(store_a)},
        )

    # Missing retrieval manifest in store still bundles tables and pinned blobs.
    await to_thread.run_sync(manifest_file.unlink)
    no_m_zip = tmp_path / "no_manifest.zip"
    no_m_res = await bundle_run(
        lock_path,
        no_m_zip,
        environ={"PROVSNAP_HOME": str(store_a)},
    )
    assert no_m_res.complete is True
    assert len(no_m_res.manifest.blobs) >= 1
    assert original_bytes

    # Deleting a pinned blob from the store raises `VerifyAbsentError`.
    for blob_file in (store_a / "blobs" / "sha256").rglob("*"):
        if blob_file.is_file():
            await to_thread.run_sync(blob_file.unlink)
    with pytest.raises(VerifyAbsentError, match="lacks pinned artifact"):
        await bundle_run(
            lock_path,
            tmp_path / "missing_blob.zip",
            environ={"PROVSNAP_HOME": str(store_a)},
        )


@pytest.mark.anyio
async def test_sync_manifest_membership_and_input_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sync_run` rejects malformed inputs, mismatched locks, and archive anomalies."""
    _store_a, lock_path, lock_res = _lock_fixture(tmp_path, monkeypatch)
    bundle_zip = tmp_path / "good.zip"
    bres = provsnap.bundle(lock_path, bundle_zip)
    rs0 = bres.manifest.record_sets[0]
    env_t = {"PROVSNAP_HOME": str(tmp_path / "store_err")}

    # `sync_result_of` returns `None` on unrelated errors.
    assert sync_result_of(ValueError("plain")) is None

    # Input-file checks on `from_bundle`.
    for bad_path in (
        Path("bad\x00name.zip"),
        Path(),
        tmp_path,
        tmp_path / "no-such-dir" / "missing.zip",
        tmp_path / "missing.zip",
    ):
        with pytest.raises(InputFileRefusedError):
            await sync_run(
                lock_path,
                from_bundle=bad_path,
                environ=env_t,
                notice=lambda _: None,
            )

    # Local-store sync with `expect_id` mismatch raises `UnexpectedSnapshotIdError`.
    with pytest.raises(UnexpectedSnapshotIdError):
        await sync_run(
            lock_path,
            expect_id="sha256:" + "f" * 64,
            environ={"PROVSNAP_HOME": str(tmp_path / "store_a")},
        )

    # Missing required members and corrupt `snapshot.lock`.
    for drop_name in ("snapshot.lock", "bundle.json"):
        dropped = _rewrite_zip(
            bundle_zip, tmp_path / f"drop_{drop_name}.zip", drop={drop_name}
        )
        with pytest.raises(IntegrityError, match="missing required member"):
            await sync_run(lock_path, from_bundle=dropped, environ=env_t)

    corrupt_lock = _rewrite_zip(
        bundle_zip,
        tmp_path / "corrupt_lock.zip",
        replace={"snapshot.lock": b"{bad json\n"},
    )
    with pytest.raises(IntegrityError, match=r"snapshot\.lock is invalid"):
        await sync_run(lock_path, from_bundle=corrupt_lock, environ=env_t)

    # Bundled `snapshot.lock` from a different snapshot raises `IntegrityError`.
    other_store = tmp_path / "store_other"
    other_lock = tmp_path / "other.lock"
    await _build_mixed_snapshot(other_store, other_lock, ["CC0-1.0"])
    other_lock_bytes = await to_thread.run_sync(other_lock.read_bytes)
    wrong_lock_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "wrong_lock.zip",
        replace={"snapshot.lock": other_lock_bytes},
    )
    with pytest.raises(IntegrityError, match="has snapshot_id"):
        await sync_run(lock_path, from_bundle=wrong_lock_zip, environ=env_t)

    # `bundle.json` mismatches against the target lock.
    alt_digest = "sha256:" + "a" * 64
    for label, mutated in (
        (
            "bad_snap",
            BundleManifest(
                bundle_version=BUNDLE_VERSION,
                snapshot_id=alt_digest,
                licensing_id=bres.licensing_id,
                record_sets=bres.manifest.record_sets,
                blobs=bres.manifest.blobs,
            ),
        ),
        (
            "bad_lic",
            BundleManifest(
                bundle_version=BUNDLE_VERSION,
                snapshot_id=bres.snapshot_id,
                licensing_id=alt_digest,
                record_sets=bres.manifest.record_sets,
                blobs=bres.manifest.blobs,
            ),
        ),
        (
            "bad_len",
            BundleManifest(
                bundle_version=BUNDLE_VERSION,
                snapshot_id=bres.snapshot_id,
                licensing_id=bres.licensing_id,
                record_sets=(rs0,),
                blobs=bres.manifest.blobs,
            ),
        ),
        (
            "bad_root",
            BundleManifest(
                bundle_version=BUNDLE_VERSION,
                snapshot_id=bres.snapshot_id,
                licensing_id=bres.licensing_id,
                record_sets=(
                    BundledRecordSet(
                        name=rs0.name,
                        mode=rs0.mode,
                        complete=rs0.complete,
                        total_rows=rs0.total_rows,
                        bundled_rows=rs0.bundled_rows,
                        record_set_digest=rs0.record_set_digest,
                        root_sha256=alt_digest,
                        license_root_sha256=rs0.license_root_sha256,
                    ),
                    *bres.manifest.record_sets[1:],
                ),
                blobs=bres.manifest.blobs,
            ),
        ),
    ):
        bad_manifest_zip = _rewrite_zip(
            bundle_zip,
            tmp_path / f"{label}.zip",
            replace={"bundle.json": manifest_to_bytes(mutated)},
        )
        with pytest.raises(IntegrityError):
            await sync_run(lock_path, from_bundle=bad_manifest_zip, environ=env_t)
    assert lock_res.snapshot_id == bres.snapshot_id


@pytest.mark.anyio
async def test_sync_archive_membership_and_blob_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sync_run` rejects archive membership anomalies, corrupt gzip, and bad tables."""
    _store_a, lock_path, _lock_res = _lock_fixture(tmp_path, monkeypatch)
    bundle_zip = tmp_path / "good.zip"
    bres = provsnap.bundle(lock_path, bundle_zip)
    hex0 = bres.manifest.record_sets[0].record_set_digest.removeprefix(DIGEST_PREFIX)
    manifest_member = next(
        name
        for name in zipfile.ZipFile(bundle_zip, "r").namelist()
        if name.startswith("manifests/")
    )
    env_t = {"PROVSNAP_HOME": str(tmp_path / "store_err")}

    # Archive membership anomalies: missing index, missing table, missing blob, extras.
    anomalies: list[
        tuple[
            str,
            dict[str, bytes] | None,
            list[tuple[str, bytes, int | None]] | None,
            set[str] | None,
        ]
    ] = [
        ("no_index", None, None, {f"tables/{hex0}.index.jsonl"}),
        ("no_parquet", None, None, {f"tables/{hex0}.parquet"}),
        (
            "no_blob",
            None,
            None,
            {f"blobs/sha256/{bres.manifest.blobs[0].removeprefix(DIGEST_PREFIX)}"},
        ),
        ("extra_tbl", None, [(f"tables/{'b' * 64}.parquet", b"x", None)], None),
        ("extra_blob", None, [(f"blobs/sha256/{'b' * 64}", b"x", None)], None),
        ("extra_manifest", None, [(f"manifests/{'b' * 64}.jsonl", b"x", None)], None),
        (
            "wrong_manifest_name",
            None,
            [(f"manifests/{'c' * 64}.jsonl", b"x", None)],
            {manifest_member},
        ),
        ("bad_manifest_bytes", {manifest_member: b"corrupted\n"}, None, None),
    ]
    for label, replace, add, drop in anomalies:
        bad_zip = _rewrite_zip(
            bundle_zip, tmp_path / f"{label}.zip", replace=replace, add=add, drop=drop
        )
        with pytest.raises(IntegrityError):
            await sync_run(lock_path, from_bundle=bad_zip, environ=env_t)

    # Syncing without a retrieval manifest still verifies blobs by raw digest.
    no_m_zip = _rewrite_zip(
        bundle_zip, tmp_path / "no_m_blobs.zip", drop={manifest_member}
    )
    store_nom = tmp_path / "store_nom"
    nom_res = await sync_run(
        lock_path,
        from_bundle=no_m_zip,
        environ={"PROVSNAP_HOME": str(store_nom)},
        notice=lambda _: None,
    )
    assert nom_res.admitted_blobs == len(bres.manifest.blobs)
    assert check_store(store_nom) == []

    # Same `snapshot_id` but different `licensing_id` in bundled `snapshot.lock` fails.
    raw_doc = json.loads(await to_thread.run_sync(lock_path.read_text))
    raw_doc["licensing"]["registry"]["version"] = "999"
    raw_doc["licensing_id"] = digest(canonical_json(raw_doc["licensing"]))
    re_lic_bytes = canonical_json(raw_doc) + b"\n"
    re_lic_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "wrong_lic_lock.zip",
        replace={"snapshot.lock": re_lic_bytes},
    )
    with pytest.raises(IntegrityError, match="has licensing_id"):
        await sync_run(lock_path, from_bundle=re_lic_zip, environ=env_t)

    # Corrupt gzip blob raises `IntegrityError`, and `by_reference` rejects parquet.
    corrupt_gz = b"\x1f\x8b\x08\x00corrupt-gzip-payload"
    gz_digest = digest(corrupt_gz)
    gz_hex = gz_digest.removeprefix(DIGEST_PREFIX)
    gz_manifest = BundleManifest(
        bundle_version=BUNDLE_VERSION,
        snapshot_id=bres.snapshot_id,
        licensing_id=bres.licensing_id,
        record_sets=bres.manifest.record_sets,
        blobs=(gz_digest,),
    )
    gz_zip = _rewrite_zip(
        bundle_zip,
        tmp_path / "bad_gz.zip",
        drop={
            manifest_member,
            *(
                f"blobs/sha256/{b.removeprefix(DIGEST_PREFIX)}"
                for b in bres.manifest.blobs
            ),
        },
        replace={"bundle.json": manifest_to_bytes(gz_manifest)},
        add=[(f"blobs/sha256/{gz_hex}", corrupt_gz, None)],
    )
    with pytest.raises(IntegrityError, match="corrupt gzip"):
        await sync_run(lock_path, from_bundle=gz_zip, environ=env_t)

    # `by_reference` bundle carrying an unexpected `.parquet` member fails.
    store_ref, lock_ref, ref_zip = (
        tmp_path / "store_ref2",
        tmp_path / "ref2.lock",
        tmp_path / "ref2.zip",
    )
    await _build_mixed_snapshot(store_ref, lock_ref, [UNVERIFIED])
    ref_res = await bundle_run(
        lock_ref, ref_zip, environ={"PROVSNAP_HOME": str(store_ref)}
    )
    ref_hex = ref_res.manifest.record_sets[0].record_set_digest.removeprefix(
        DIGEST_PREFIX
    )
    ref_with_pq = _rewrite_zip(
        ref_zip,
        tmp_path / "ref_with_pq.zip",
        add=[(f"tables/{ref_hex}.parquet", b"unexpected", None)],
    )
    with pytest.raises(IntegrityError, match="must not include"):
        await sync_run(lock_ref, from_bundle=ref_with_pq, environ=env_t)

    # Unexpected manifest when lock names none raises `IntegrityError`.
    ref_with_m = _rewrite_zip(
        ref_zip,
        tmp_path / "ref_with_m.zip",
        add=[(f"manifests/{'d' * 64}.jsonl", b"{}\n", None)],
    )
    with pytest.raises(IntegrityError, match="lock does not name"):
        await sync_run(lock_ref, from_bundle=ref_with_m, environ=env_t)

    # Corrupt `rows_only` parquet payload raises `IntegrityError`.
    store_p, lock_p, p_zip = (
        tmp_path / "store_p2",
        tmp_path / "p2.lock",
        tmp_path / "p2.zip",
    )
    await _build_mixed_snapshot(store_p, lock_p, ["CC0-1.0", UNVERIFIED])
    p_res = await bundle_run(lock_p, p_zip, environ={"PROVSNAP_HOME": str(store_p)})
    p_hex = p_res.manifest.record_sets[0].record_set_digest.removeprefix(DIGEST_PREFIX)
    bad_p_zip = _rewrite_zip(
        p_zip,
        tmp_path / "bad_p2.zip",
        replace={f"tables/{p_hex}.parquet": b"not parquet bytes"},
    )
    with pytest.raises(IntegrityError):
        await sync_run(lock_p, from_bundle=bad_p_zip, allow_partial=True, environ=env_t)

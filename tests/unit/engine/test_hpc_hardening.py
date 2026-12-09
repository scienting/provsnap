# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for HPC hardening: read-only stores, home-less runs, and offline imports."""

import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

import provsnap
from provsnap._core.errors import IntegrityError, UsageError
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._engine.upkeep import gc_run, rebuild_run, resolve_home_if_needed
from provsnap._store.errors import BlobMismatchError, CatalogUnusableError
from provsnap._store.layout import BLOBS, CATALOG, STORE_LOCK, table_path

FIXTURE_RECIPE = """\
name = "hpc-hardening-demo"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items"]
"""


def _chmod_tree(root: Path, *, dir_mode: int, file_mode: int) -> None:
    """Recursively set permissions on files and directories."""
    # Make directories writable first if restoring permissions, or set
    # bottom-up if removing write bits.
    dirs: list[Path] = []
    files: list[Path] = []
    for current, _subnames, filenames in os.walk(root):
        current_path = Path(current)
        dirs.append(current_path)
        files.extend(current_path / name for name in filenames)
    if dir_mode & 0o200:
        for directory in dirs:
            directory.chmod(dir_mode)
        for file in files:
            file.chmod(file_mode)
    else:
        for file in files:
            file.chmod(file_mode)
        for directory in reversed(dirs):
            directory.chmod(dir_mode)


def _make_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    provsnap.lock(recipe, output=lock_path)
    return store, lock_path, host_locks


def test_verify_and_read_table_succeed_on_read_only_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`verify` and `read_table` work on a `chmod 0555` store with `0444` files."""
    store, lock_path, _host_locks = _make_store(tmp_path, monkeypatch)
    _chmod_tree(store, dir_mode=0o555, file_mode=0o444)
    try:
        report = provsnap.verify(lock_path)
        assert report.ok
        assert any(item.kind.value == "table" for item in report.items)
        table = provsnap.read_table(lock_path, "fixture.items")
        assert table.num_rows == 2

        # Verify that a store declared shared (`PROVSNAP_STORE_SHARED=1`) works too.
        monkeypatch.setenv("PROVSNAP_STORE_SHARED", "1")
        shared_report = provsnap.verify(lock_path)
        assert shared_report.ok
        shared_table = provsnap.read_table(lock_path, "fixture.items")
        assert shared_table.num_rows == 2
    finally:
        _chmod_tree(store, dir_mode=0o700, file_mode=0o600)


def test_verify_and_read_table_succeed_on_read_only_store_without_store_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only store lacking `store.lock` still verifies and reads tables."""
    store, lock_path, _host_locks = _make_store(tmp_path, monkeypatch)
    (store / STORE_LOCK).unlink()
    _chmod_tree(store, dir_mode=0o555, file_mode=0o444)
    try:
        report = provsnap.verify(lock_path)
        assert report.ok
        table = provsnap.read_table(lock_path, "fixture.items")
        assert table.num_rows == 2
        assert not (store / STORE_LOCK).exists()
    finally:
        _chmod_tree(store, dir_mode=0o700, file_mode=0o600)


def test_read_only_store_still_detects_tampered_blob_table_and_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only fallback preserves integrity checks on blobs, tables, and catalog."""
    store, lock_path, _host_locks = _make_store(tmp_path, monkeypatch)
    parsed = read_lock(lock_path.read_bytes())

    # 1. Tamper with a stored blob, then make the store read-only.
    blob_file = next(path for path in (store / BLOBS).rglob("*") if path.is_file())
    original_blob = blob_file.read_bytes()
    blob_file.chmod(0o600)
    blob_file.write_bytes(original_blob + b"x")
    _chmod_tree(store, dir_mode=0o555, file_mode=0o444)
    try:
        with pytest.raises(BlobMismatchError):
            provsnap.verify(lock_path)
    finally:
        _chmod_tree(store, dir_mode=0o700, file_mode=0o600)
    blob_file.write_bytes(original_blob)

    # 2. Tamper with the table, then make the store read-only.
    entry = parsed.content.record_sets[0]
    licensed = parsed.licensing.record_sets[0]
    digest = record_set_digest(
        entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
    )
    table_file = store / table_path(digest)
    original_table = table_file.read_bytes()
    corrupted = bytearray(original_table)
    corrupted[-10] ^= 0xFF
    table_file.write_bytes(bytes(corrupted))
    _chmod_tree(store, dir_mode=0o555, file_mode=0o444)
    try:
        with pytest.raises(IntegrityError):
            provsnap.read_table(lock_path, "fixture.items")
    finally:
        _chmod_tree(store, dir_mode=0o700, file_mode=0o600)
    table_file.write_bytes(original_table)

    # 3. Corrupt `catalog.sqlite`, then make the store read-only.
    catalog_file = store / CATALOG
    catalog_file.write_bytes(b"not a SQLite database")
    _chmod_tree(store, dir_mode=0o555, file_mode=0o444)
    try:
        with pytest.raises(CatalogUnusableError):
            provsnap.verify(lock_path)
    finally:
        _chmod_tree(store, dir_mode=0o700, file_mode=0o600)


def test_uid_only_container_without_home_or_passwd_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `PROVSNAP_HOME` and `PROVSNAP_HOST_LOCKS` are set, `HOME` is not needed."""
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"

    def _no_passwd(_uid: int) -> object:
        raise KeyError(_uid)

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", _no_passwd)

    # Without `PROVSNAP_HOME`, resolving home still fails clearly with `UsageError`.
    with pytest.raises(UsageError, match="HOME is not set"):
        resolve_home_if_needed({}, platform="linux")

    # With PROVSNAP_HOME and PROVSNAP_HOST_LOCKS set, lock/verify/read_table succeed.
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))
    result = provsnap.lock(recipe, output=lock_path)
    assert result.snapshot_id.startswith("sha256:")
    report = provsnap.verify(lock_path)
    assert report.ok
    table = provsnap.read_table(lock_path, "fixture.items")
    assert table.num_rows == 2


@pytest.mark.anyio
async def test_gc_and_rebuild_work_without_home_when_provsnap_home_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`gc_run` and `rebuild_run` skip `pwd.getpwuid` when `PROVSNAP_HOME` is set."""
    store, _lock_path, _host_locks = _make_store(tmp_path, monkeypatch)

    def _no_passwd(_uid: int) -> object:
        raise KeyError(_uid)

    monkeypatch.setattr(pwd, "getpwuid", _no_passwd)
    env = {"PROVSNAP_HOME": str(store)}
    rebuilt = await rebuild_run(environ=env)
    assert rebuilt.snapshots == 1
    collected = await gc_run(environ=env)
    assert collected.blobs == ()


def test_offline_verify_and_read_table_do_not_import_httpx2_or_trio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline `verify` and `read_table` never import `httpx2` or `trio`."""
    store, lock_path, _host_locks = _make_store(tmp_path, monkeypatch)
    script = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            "import provsnap",
            f"report = provsnap.verify(Path({str(lock_path)!r}))",
            "assert report.ok",
            f"table = provsnap.read_table(Path({str(lock_path)!r}), 'fixture.items')",
            "assert table.num_rows == 2",
            "for mod in ('httpx2', 'httpcore2', 'trio'):",
            "    assert mod not in sys.modules, f'unexpectedly imported {mod}'",
        ]
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PROVSNAP_HOME": str(store),
    }
    completed = subprocess.run(  # noqa: S603 - runs fixed probe under current interpreter
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr

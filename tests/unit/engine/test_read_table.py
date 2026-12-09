# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `provsnap.read_table`, `provsnap.aio.read_table`, and `load_table`."""

from pathlib import Path

import pyarrow as pa
import pytest
from exact_errors import untyped

import provsnap
import provsnap.aio
from provsnap._core.errors import IntegrityError, UsageError, VerifyAbsentError
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._store.layout import table_path

FIXTURE_RECIPE = """\
name = "read-table-demo"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items", "notes"]
"""

EMPTY_RECIPE = """\
name = "read-table-empty"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["z999"]
record_sets = ["items"]
"""


def _lock_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipe_text: str = FIXTURE_RECIPE
) -> tuple[Path, Path, provsnap.LockResult]:
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(recipe_text, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    result = provsnap.lock(recipe, output=lock_path)
    return store, lock_path, result


def test_read_table_returns_verified_arrow_table_from_path_and_lock_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.read_table` loads verified tables by path or `LockResult`."""
    _store, lock_path, result = _lock_fixture(tmp_path, monkeypatch)

    from_path = provsnap.read_table(lock_path, "fixture.items")
    from_result = provsnap.read_table(result, "fixture.items")

    assert isinstance(from_path, pa.Table)
    assert from_path.equals(from_result)
    assert from_path.num_rows == 2
    assert from_path.column("_id").to_pylist() == [
        "fixture.item:a001",
        "fixture.item:a002",
    ]
    assert "_record_sha256" in from_path.column_names
    assert "_license" in from_path.column_names


@pytest.mark.anyio
async def test_aio_read_table_and_explicit_store_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.aio.read_table` works asynchronously and honors `store=`."""
    store, lock_path, result = _lock_fixture(tmp_path, monkeypatch)
    # Point PROVSNAP_HOME elsewhere so `store=` must be honored.
    monkeypatch.setenv("PROVSNAP_HOME", str(tmp_path / "other-store"))

    table = await provsnap.aio.read_table(result, "fixture.notes", store=store)
    assert isinstance(table, pa.Table)
    assert table.num_rows == 2

    with pytest.raises(VerifyAbsentError):
        await provsnap.aio.read_table(lock_path, "fixture.notes")


def test_read_table_handles_zero_row_record_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-row record set returns an empty `pyarrow.Table` with its schema."""
    _store, lock_path, _result = _lock_fixture(tmp_path, monkeypatch, EMPTY_RECIPE)

    table = provsnap.read_table(lock_path, "fixture.items")
    assert isinstance(table, pa.Table)
    assert table.num_rows == 0
    assert "_id" in table.column_names
    assert "_record_sha256" in table.column_names


def test_read_table_rejects_unknown_record_set_and_bad_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown record sets or invalid arguments raise `UsageError`."""
    _store, lock_path, _result = _lock_fixture(tmp_path, monkeypatch)

    with pytest.raises(UsageError, match="no such record set"):
        provsnap.read_table(lock_path, "fixture.nonexistent")

    with pytest.raises(UsageError, match="non-empty string"):
        provsnap.read_table(lock_path, "")

    with pytest.raises(UsageError, match="verify must be a bool"):
        provsnap.read_table(lock_path, "fixture.items", verify=untyped(1))


def test_read_table_rejects_tampered_table_and_missing_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flipping a byte in the stored Parquet file fails verification."""
    store, lock_path, _result = _lock_fixture(tmp_path, monkeypatch)
    parsed = read_lock(lock_path.read_bytes())
    entry = next(rs for rs in parsed.content.record_sets if rs.name == "fixture.items")
    lic = next(rs for rs in parsed.licensing.record_sets if rs.name == "fixture.items")
    digest = record_set_digest(
        entry.root_sha256, entry.schema_sha256, lic.license_root_sha256
    )
    parquet_file = store / table_path(digest)

    # First verify `verify=False` works on an intact table.
    unchecked = provsnap.read_table(lock_path, "fixture.items", verify=False)
    assert unchecked.num_rows == 2

    # Corrupt the stored Parquet file (make writable, flip a byte, restore mode).
    original = bytearray(parquet_file.read_bytes())
    original[-10] ^= 0xFF
    parquet_file.chmod(0o600)
    parquet_file.write_bytes(bytes(original))
    parquet_file.chmod(0o444)

    with pytest.raises(IntegrityError):
        provsnap.read_table(lock_path, "fixture.items")

    # Remove the table file and confirm `VerifyAbsentError`.
    parquet_file.unlink()
    with pytest.raises(VerifyAbsentError):
        provsnap.read_table(lock_path, "fixture.items")

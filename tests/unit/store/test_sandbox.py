# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Hostile-query and archive security tests for the SQLite sandbox (ADR 0036)."""

import datetime as dt
import io
import sqlite3
import tarfile
from pathlib import Path

import pytest

from provsnap._core.errors import (
    ColumnMismatchError,
    InvalidRecordValueError,
    InvalidSelectionError,
    StoreError,
    TypeMismatchError,
    UpstreamError,
)
from provsnap._core.queries import query_schema
from provsnap._core.schema import Schema
from provsnap._store.sandbox import extract_sqlite_archive, run_sandboxed_query


def _make_sample_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE activities (
                activity_id INTEGER PRIMARY KEY,
                molregno INTEGER NOT NULL,
                src_id INTEGER,
                year INTEGER,
                pchembl_value REAL,
                flag INTEGER,
                assay_date TEXT,
                mixed_col NUMERIC
            );
            INSERT INTO activities VALUES
                (1, 100, 1, 2020, 7.5, 1, '2020-05-01', 42),
                (2, 101, 37, 2022, 6.25, 0, '2022-08-15', 'not-an-int'),
                (3, 102, 1, NULL, NULL, NULL, NULL, 99);
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _activity_schema() -> Schema:
    return query_schema(
        [
            {
                "name": "activity_id",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "pchembl_value",
                "type": "float64",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "flag",
                "type": "bool",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "assay_date",
                "type": "date32",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
        ]
    )


def test_sandbox_runs_valid_select_with_strict_types(tmp_path: Path) -> None:
    """Valid SELECT with deterministic functions returns strictly typed rows."""
    db = _make_sample_db(tmp_path / "chembl.db")
    schema = _activity_schema()
    rows = run_sandboxed_query(
        db,
        "SELECT activity_id, round(pchembl_value, 2) AS pchembl_value, flag, assay_date"
        " FROM activities ORDER BY activity_id",
        schema,
    )
    assert len(rows) == 3
    assert rows[0] == {
        "activity_id": 1,
        "pchembl_value": 7.5,
        "flag": True,
        "assay_date": dt.date(2020, 5, 1),
    }
    assert rows[2]["flag"] is None
    assert rows[2]["assay_date"] is None


@pytest.mark.parametrize(
    "hostile_sql_template",
    [
        "ATTACH DATABASE '{escape}' AS evil",
        "VACUUM INTO '{escape}'",
        "CREATE TABLE evil (x INT)",
        "INSERT INTO activities (activity_id, molregno) VALUES (99, 1)",
        "UPDATE activities SET molregno = 0",
        "DELETE FROM activities",
        "DROP TABLE activities",
        "PRAGMA table_info(activities)",
        "SELECT random() AS activity_id FROM activities",
        "SELECT datetime('now') AS assay_date FROM activities",
        "SELECT sqlite_version() AS assay_date FROM activities",
        "SELECT activity_id FROM activities; DROP TABLE activities",
    ],
)
def test_sandbox_blocks_every_hostile_action_and_nondeterminism(
    tmp_path: Path, hostile_sql_template: str
) -> None:
    """Every write, attach, pragma, multi-statement, and nondeterministic call fails."""
    db = _make_sample_db(tmp_path / "chembl.db")
    escape_path = tmp_path / "escaped.db"
    hostile_sql = hostile_sql_template.format(escape=escape_path)
    schema = query_schema(
        [
            {
                "name": "activity_id",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(InvalidSelectionError):
        run_sandboxed_query(db, hostile_sql, schema)
    assert not escape_path.exists()


def test_sandbox_enforces_step_budget_and_cancellation(tmp_path: Path) -> None:
    """Runaway recursive queries hit the step budget; cancel_check interrupts."""
    db = _make_sample_db(tmp_path / "chembl.db")
    schema = query_schema(
        [
            {
                "name": "activity_id",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    recursive_sql = (
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt)"
        " SELECT x AS activity_id FROM cnt"
    )
    with pytest.raises(InvalidSelectionError, match="step budget"):
        run_sandboxed_query(db, recursive_sql, schema, step_budget=20_000)

    with pytest.raises(InvalidSelectionError, match="canceled"):
        run_sandboxed_query(
            db, recursive_sql, schema, step_budget=10_000_000, cancel_check=lambda: True
        )


def test_sandbox_enforces_column_and_type_contracts(tmp_path: Path) -> None:
    """Mismatched columns, mixed SQLite storage classes, and bad nulls fail cleanly."""
    db = _make_sample_db(tmp_path / "chembl.db")
    int_schema = query_schema(
        [
            {
                "name": "mixed_col",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(TypeMismatchError):
        run_sandboxed_query(db, "SELECT mixed_col FROM activities", int_schema)

    with pytest.raises(ColumnMismatchError):
        run_sandboxed_query(db, "SELECT activity_id FROM activities", int_schema)

    with pytest.raises(ColumnMismatchError):
        run_sandboxed_query(
            db,
            "SELECT activity_id AS mixed_col, molregno AS mixed_col FROM activities",
            int_schema,
        )

    non_null_year = query_schema(
        [
            {
                "name": "year",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(InvalidRecordValueError):
        run_sandboxed_query(db, "SELECT year FROM activities", non_null_year)


def test_sandbox_refuses_symlinks_and_corrupt_databases(tmp_path: Path) -> None:
    """Symlinks are refused via `O_NOFOLLOW`; corrupt bytes fail `quick_check`."""
    db = _make_sample_db(tmp_path / "real.db")
    link = tmp_path / "link.db"
    link.symlink_to(db)
    schema = _activity_schema()
    with pytest.raises(StoreError):
        run_sandboxed_query(link, "SELECT 1", schema)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a valid sqlite database file at all")
    with pytest.raises(UpstreamError):
        run_sandboxed_query(corrupt, "SELECT 1", schema)


def test_extract_sqlite_archive_happy_path_and_hostile_tarballs(tmp_path: Path) -> None:
    """Archive extraction accepts a single clean .db and rejects hostile members."""
    db = _make_sample_db(tmp_path / "chembl_37.db")
    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as tar:
        tar.add(db, arcname="chembl_37/chembl_37_sqlite/chembl_37.db")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    extracted = extract_sqlite_archive(good_tar, out_dir)
    assert extracted.is_file()
    assert extracted.read_bytes() == db.read_bytes()

    # Path traversal member is refused.
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tar:
        info = tarfile.TarInfo(name="../escape.db")
        payload = b"evil"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    with pytest.raises(UpstreamError, match="unsafe member path"):
        extract_sqlite_archive(evil_tar, tmp_path / "out2")

    # Symlink member is refused.
    sym_tar = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tar:
        info = tarfile.TarInfo(name="chembl.db")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(UpstreamError, match="link member"):
        extract_sqlite_archive(sym_tar, tmp_path / "out3")

    # Archive with no .db file is refused.
    empty_tar = tmp_path / "empty.tar.gz"
    with tarfile.open(empty_tar, "w:gz") as tar:
        info = tarfile.TarInfo(name="README.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    with pytest.raises(UpstreamError, match=r"exactly one \.db"):
        extract_sqlite_archive(empty_tar, tmp_path / "out4")

    # Archive exceeding max_bytes is refused.
    with pytest.raises(UpstreamError, match="size cap"):
        extract_sqlite_archive(good_tar, tmp_path / "out5", max_bytes=16)

    # A corrupt gzipped archive is refused.
    bad_tar = tmp_path / "bad.tar.gz"
    bad_tar.write_bytes(b"not a tar.gz file")
    with pytest.raises(UpstreamError, match="valid gzipped tar"):
        extract_sqlite_archive(bad_tar, tmp_path / "out6")


def test_sandbox_rejects_directory_non_finite_and_typed_mismatches(
    tmp_path: Path,
) -> None:
    """Directory path, range overflow, and every typed cell mismatch fail closed."""
    schema = _activity_schema()
    with pytest.raises(StoreError, match="regular file"):
        run_sandboxed_query(tmp_path, "SELECT 1", schema)

    db = _make_sample_db(tmp_path / "types.db")
    int_schema = query_schema(
        [{"name": "v", "type": "int", "nullable": False, "hashed": True, "role": None}]
    )
    with pytest.raises(InvalidRecordValueError, match="lock domain"):
        run_sandboxed_query(db, f"SELECT {1 << 55} AS v", int_schema)

    float_schema = query_schema(
        [
            {
                "name": "v",
                "type": "float64",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(TypeMismatchError, match="float64"):
        run_sandboxed_query(db, "SELECT 'abc' AS v", float_schema)
    with pytest.raises(InvalidRecordValueError, match="non-finite"):
        run_sandboxed_query(db, "SELECT 1e999 AS v", float_schema)

    str_schema = query_schema(
        [
            {
                "name": "v",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(TypeMismatchError, match="string"):
        run_sandboxed_query(db, "SELECT 42 AS v", str_schema)

    bool_schema = query_schema(
        [{"name": "v", "type": "bool", "nullable": False, "hashed": True, "role": None}]
    )
    with pytest.raises(TypeMismatchError, match="bool"):
        run_sandboxed_query(db, "SELECT 2 AS v", bool_schema)

    date_schema = query_schema(
        [
            {
                "name": "v",
                "type": "date32",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(TypeMismatchError, match=r"date32|YYYY-MM-DD"):
        run_sandboxed_query(db, "SELECT 2024 AS v", date_schema)
    with pytest.raises(InvalidRecordValueError, match="invalid ISO date"):
        run_sandboxed_query(db, "SELECT 'not-a-date' AS v", date_schema)

    list_schema = query_schema(
        [
            {
                "name": "v",
                "type": "list<int>",
                "nullable": False,
                "hashed": True,
                "role": None,
            }
        ]
    )
    with pytest.raises(InvalidSelectionError, match="unsupported declared"):
        run_sandboxed_query(db, "SELECT 1 AS v", list_schema)

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Hardened read-only SQLite query sandbox for ChEMBL releases (ADR 0036)."""

import datetime as dt
import math
import os
import sqlite3
import stat
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import IO, Final, NoReturn
from urllib.parse import quote

from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.errors import (
    ColumnMismatchError,
    InvalidRecordValueError,
    InvalidSelectionError,
    StoreError,
    TypeMismatchError,
    UpstreamError,
)
from provsnap._core.schema import Field as SchemaField
from provsnap._core.schema import Schema

__all__ = [
    "ALLOWED_FUNCTIONS",
    "DEFAULT_STEP_BUDGET",
    "extract_sqlite_archive",
    "run_sandboxed_query",
]

DEFAULT_STEP_BUDGET: Final = 100_000_000
"""Default SQLite VM step budget per ChEMBL query (ADR 0036)."""

_PROGRESS_INTERVAL: Final = 10_000
_MAX_UNPACKED_DB_BYTES: Final = 64 * 1024 * 1024 * 1024  # 64 GiB safety cap

# Deterministic SQLite built-in functions allowlisted under ADR 0036.
# Excludes nondeterministic functions (`random`, `changes`, `last_insert_rowid`,
# `sqlite_version`, wall-clock date/time functions, `load_extension`, and `fts3`).
ALLOWED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "abs",
        "avg",
        "char",
        "coalesce",
        "concat",
        "concat_ws",
        "count",
        "glob",
        "group_concat",
        "hex",
        "ifnull",
        "iif",
        "instr",
        "json_extract",
        "json_type",
        "json_valid",
        "length",
        "like",
        "lower",
        "ltrim",
        "max",
        "min",
        "nullif",
        "octet_length",
        "printf",
        "quote",
        "replace",
        "round",
        "rtrim",
        "sign",
        "substr",
        "substring",
        "sum",
        "total",
        "trim",
        "typeof",
        "unhex",
        "unicode",
        "upper",
        "zeroblob",
    }
)


def _sqlite_uri(path: Path) -> str:
    encoded = quote(os.fsdecode(path.resolve()), safe="/:")
    return f"file:{encoded}?mode=ro&immutable=1"


def _check_regular_file(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as err:
        msg = f"SQLite database cannot be opened as a regular file: {err.strerror}"
        raise StoreError(msg) from None
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode):
        msg = "SQLite database path is not a regular file"
        raise StoreError(msg)


def _harden_connection(conn: sqlite3.Connection) -> None:
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)  # noqa: FBT003 - SQLite API
    if hasattr(sqlite3, "SQLITE_DBCONFIG_TRUSTED_SCHEMA"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)  # noqa: FBT003 - SQLite API
    if hasattr(sqlite3, "SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)  # noqa: FBT003 - SQLite API
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA mmap_size = 0")
    conn.execute("PRAGMA temp_store = MEMORY")
    rows = conn.execute("PRAGMA quick_check(1)").fetchall()
    if rows != [("ok",)]:
        msg = "SQLite database failed PRAGMA quick_check(1)"
        raise UpstreamError(msg)


def _authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger: str | None,
) -> int:
    _ = (arg1, trigger)
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        if db_name in {"main", "", None}:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        if arg2 is not None and arg2.lower() in ALLOWED_FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def _convert_int(value: object, name: str) -> int:
    if type(value) is not int:
        msg = f"column {name!r} expects int, got SQLite {type(value).__name__}"
        raise TypeMismatchError(msg)
    if not -MAX_INTEGER <= value <= MAX_INTEGER:
        msg = f"column {name!r} holds an integer outside the lock domain"
        raise InvalidRecordValueError(msg)
    return value


def _convert_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"column {name!r} expects float64, got SQLite {type(value).__name__}"
        raise TypeMismatchError(msg)
    as_float = float(value)
    if not math.isfinite(as_float):
        msg = f"column {name!r} holds a non-finite float"
        raise InvalidRecordValueError(msg)
    return as_float


def _convert_string(value: object, name: str) -> str:
    if type(value) is not str:
        msg = f"column {name!r} expects string, got SQLite {type(value).__name__}"
        raise TypeMismatchError(msg)
    return value


def _convert_bool(value: object, name: str) -> bool:
    if type(value) is int and value in {0, 1}:
        return bool(value)
    msg = f"column {name!r} expects bool (SQLite 0 or 1), got {type(value).__name__}"
    raise TypeMismatchError(msg)


def _convert_date(value: object, name: str) -> dt.date:
    if type(value) is not str:
        msg = (
            f"column {name!r} expects YYYY-MM-DD date string,"
            f" got SQLite {type(value).__name__}"
        )
        raise TypeMismatchError(msg)
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        msg = f"column {name!r} holds an invalid ISO date string"
        raise InvalidRecordValueError(msg) from None


_CELL_CONVERTERS: Final[dict[str, Callable[[object, str], object]]] = {
    "int": _convert_int,
    "float64": _convert_float,
    "string": _convert_string,
    "bool": _convert_bool,
    "date32": _convert_date,
}


def _convert_cell(value: object, field: SchemaField) -> object:
    if value is None:
        if not field.nullable:
            msg = f"column {field.name!r} is not nullable, but SQLite returned NULL"
            raise InvalidRecordValueError(msg)
        return None
    converter = _CELL_CONVERTERS.get(field.type_name)
    if converter is None:
        msg = f"unsupported declared ChEMBL column type: {field.type_name!r}"
        raise InvalidSelectionError(msg)
    return converter(value, field.name)


def _fetch_typed_rows(
    cursor: sqlite3.Cursor, declared_by_name: dict[str, SchemaField]
) -> list[dict[str, object]]:
    desc = cursor.description
    if desc is None:
        msg = "ChEMBL query must return rows from a SELECT statement"
        raise InvalidSelectionError(msg)
    col_names = [col[0] for col in desc]
    if len(set(col_names)) != len(col_names):
        msg = "ChEMBL query returned duplicate output column names"
        raise ColumnMismatchError(msg)
    if set(col_names) != set(declared_by_name):
        msg = "ChEMBL query output columns do not match the declared recipe columns"
        raise ColumnMismatchError(msg)
    ordered_fields = [declared_by_name[name] for name in col_names]
    results: list[dict[str, object]] = []
    while True:
        chunk = cursor.fetchmany(1024)
        if not chunk:
            break
        results.extend(
            {
                field.name: _convert_cell(val, field)
                for field, val in zip(ordered_fields, raw_row, strict=True)
            }
            for raw_row in chunk
        )
    return results


def run_sandboxed_query(
    db_path: Path,
    sql: str,
    schema: Schema,
    *,
    step_budget: int = DEFAULT_STEP_BUDGET,
    cancel_check: Callable[[], bool] | None = None,
) -> list[dict[str, object]]:
    """Run one read-only SQL query under ADR 0036 sandbox controls.

    Opens `db_path` as an immutable regular file after `quick_check(1)`,
    installs the strict authorizer allowlist and step-budget progress handler,
    verifies output column names against `schema`, and validates every cell
    against its declared type without silent coercion.

    Args:
        db_path: Path to the unpacked SQLite database file.
        sql: Single SQL `SELECT` statement from the recipe.
        schema: Checked `Schema` of the query record set (the three reserved
            columns are skipped when matching query output columns).
        step_budget: Maximum SQLite VM ticks before interrupting the query.
        cancel_check: Optional zero-argument callback returning `True` when
            the caller has been canceled.

    Returns:
        List of typed row dictionaries keyed by declared column name.

    Raises:
        InvalidSelectionError: If the query is denied by the authorizer,
            contains multiple statements, exceeds the step budget, or has a
            SQL syntax error.
        ColumnMismatchError: If query output columns do not match the declared
            schema columns.
        TypeMismatchError: If a cell's SQLite storage class does not fit its
            declared type.
        InvalidRecordValueError: If a cell violates nullability or range rules.
        UpstreamError: If the database fails `PRAGMA quick_check(1)`.
        StoreError: If `db_path` cannot be opened as a regular file.
    """
    _check_regular_file(db_path)
    declared_by_name = {f.name: f for f in schema.fields if not f.name.startswith("_")}
    steps = 0
    interrupted_reason: str | None = None

    def _progress() -> int:
        nonlocal steps, interrupted_reason
        steps += _PROGRESS_INTERVAL
        if cancel_check is not None and cancel_check():
            interrupted_reason = "canceled"
            return 1
        if steps > step_budget:
            interrupted_reason = "budget"
            return 1
        return 0

    conn = sqlite3.connect(_sqlite_uri(db_path), uri=True, check_same_thread=False)
    try:
        try:
            _harden_connection(conn)
        except sqlite3.DatabaseError as err:
            msg = f"SQLite database could not be opened safely: {err}"
            raise UpstreamError(msg) from None
        conn.set_authorizer(_authorizer)
        conn.set_progress_handler(_progress, _PROGRESS_INTERVAL)
        try:
            cursor = conn.execute(sql)
            rows = _fetch_typed_rows(cursor, declared_by_name)
        except sqlite3.OperationalError as err:
            _raise_operational(err, interrupted_reason, step_budget)
        except sqlite3.ProgrammingError as err:
            msg = f"ChEMBL query must be a single valid SELECT statement: {err}"
            raise InvalidSelectionError(msg) from None
        except sqlite3.DatabaseError as err:
            if (
                getattr(err, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH
                or "not authorized" in str(err).lower()
            ):
                msg = f"ChEMBL query denied by the SQL sandbox authorizer: {err}"
                raise InvalidSelectionError(msg) from None
            msg = f"ChEMBL SQLite database raised an error during query: {err}"
            raise UpstreamError(msg) from None
        else:
            return rows
    finally:
        conn.close()


def _raise_operational(
    err: sqlite3.OperationalError, reason: str | None, step_budget: int
) -> NoReturn:
    if reason == "budget":
        msg = f"ChEMBL query exceeded the step budget of {step_budget} steps"
        raise InvalidSelectionError(msg) from None
    if reason == "canceled":
        msg = "ChEMBL query was canceled"
        raise InvalidSelectionError(msg) from None
    msg = f"ChEMBL query failed under the SQL sandbox: {err}"
    raise InvalidSelectionError(msg) from None


def _safe_tar_member_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return False
    parts = name.split("/")
    return ".." not in parts


def _select_db_member(tar: tarfile.TarFile, max_bytes: int) -> tarfile.TarInfo:
    db_members: list[tarfile.TarInfo] = []
    for member in tar.getmembers():
        if not _safe_tar_member_name(member.name):
            msg = "ChEMBL archive holds an unsafe member path"
            raise UpstreamError(msg)
        if member.issym() or member.islnk():
            msg = "ChEMBL archive holds a link member, which is refused"
            raise UpstreamError(msg)
        if member.isfile() and member.name.endswith(".db"):
            db_members.append(member)
    if len(db_members) != 1:
        msg = (
            f"ChEMBL archive must contain exactly one .db file, found {len(db_members)}"
        )
        raise UpstreamError(msg)
    target = db_members[0]
    if target.size > max_bytes:
        msg = "ChEMBL SQLite file exceeds the maximum unpacked size cap"
        raise UpstreamError(msg)
    return target


def _stream_bounded(source: IO[bytes], out_path: Path, max_bytes: int) -> None:
    written = 0
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as sink:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                msg = "ChEMBL SQLite stream exceeded the unpacked size cap"
                raise UpstreamError(msg)
            sink.write(chunk)


def extract_sqlite_archive(
    archive_path: Path, dest_dir: Path, *, max_bytes: int = _MAX_UNPACKED_DB_BYTES
) -> Path:
    """Safely extract the `.db` SQLite file from a ChEMBL `.tar.gz` archive.

    Rejects symlinks, hard links, path traversal members, archives with zero or
    multiple `.db` files, and `.db` members exceeding `max_bytes`.

    Args:
        archive_path: Path to the downloaded `.tar.gz` archive.
        dest_dir: Staging directory owned by the caller.
        max_bytes: Maximum allowed extracted `.db` size in bytes.

    Returns:
        Path to the extracted regular `.db` file inside `dest_dir`.

    Raises:
        UpstreamError: If the archive is corrupt, contains unsafe members, or
            does not contain exactly one regular `.db` file.
    """
    _check_regular_file(archive_path)
    try:
        with tarfile.open(archive_path, mode="r:gz") as tar:
            target = _select_db_member(tar, max_bytes)
            extracted = tar.extractfile(target)
            if extracted is None:  # pragma: no cover - `isfile()` checked above
                msg = "ChEMBL archive .db member could not be read"
                raise UpstreamError(msg)
            out_path = dest_dir / "chembl.db"
            try:
                _stream_bounded(extracted, out_path, max_bytes)
            except BaseException:
                out_path.unlink(missing_ok=True)
                raise
            return out_path
    except tarfile.TarError as err:
        msg = f"ChEMBL archive is not a valid gzipped tar file: {err}"
        raise UpstreamError(msg) from None

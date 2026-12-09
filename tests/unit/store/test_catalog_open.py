# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the catalog's checked open, `provsnap._store.catalog`.

SQLite opens its file by path, so these tests run on a temporary directory
through the system's own calls, wrapped where a test injects a change
between two calls. Each test makes its store in a fresh directory.
"""

import errno
import os
import sqlite3
import stat
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import override

import pytest
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from fakes.disk import Fail, Run, ScriptedDisk, Step
from provsnap._core.errors import InternalError
from provsnap._ports import BlobRecord, ContentEncoding
from provsnap._store.catalog import (
    BUSY_BOUND,
    BUSY_RETRY,
    HARDENING,
    HISTORY,
    PROGRESS_STEPS,
    SCHEMA,
    SNAPSHOT_SCHEMA,
    SQLITE_FLOOR,
    SYNCHRONOUS,
    CatalogSettings,
    SqliteBuild,
    SqliteCatalog,
)
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import (
    CatalogUnusableError,
    IoFailedError,
    StoreUnusableError,
)

DIGEST = "sha256:" + "ab" * 32
CONTENT = "sha256:" + "cd" * 32
BLOB = BlobRecord(raw_sha256=DIGEST, size=5, content_sha256=CONTENT)
NOTES = ("CREATE TABLE notes (raw_sha256 CHECK (typeof(raw_sha256) = 'text'))",)
"""A synthetic second version of the schema, which adds a table."""
LABELS = ("CREATE INDEX notes_by_blob ON notes (raw_sha256)",)
"""A synthetic third version, which adds an index."""
CATALOG_FILE = "catalog.sqlite"
LEGACY = b"\x01\x01"
"""Bytes 18 and 19 of a database's header in the rollback-journal mode."""
WAL = b"\x02\x02"
"""Bytes 18 and 19 of a database's header in WAL mode."""

VERSION_1_ROWS = {
    (
        "table",
        "blobs",
        "blobs",
        (
            "CREATE TABLE blobs (\n"
            "    raw_sha256 PRIMARY KEY CHECK (\n"
            "        typeof(raw_sha256) = 'text'\n"
            "        AND length(raw_sha256) = 71\n"
            "        AND substr(raw_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    size CHECK (typeof(size) = 'integer' AND size >= 0),\n"
            "    content_sha256 CHECK (\n"
            "        typeof(content_sha256) = 'text'\n"
            "        AND length(content_sha256) = 71\n"
            "        AND substr(content_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(content_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    )\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_blobs_1", "blobs", None),
    (
        "index",
        "blobs_by_content",
        "blobs",
        "CREATE INDEX blobs_by_content ON blobs (content_sha256)",
    ),
    (
        "table",
        "encodings",
        "encodings",
        (
            "CREATE TABLE encodings (\n"
            "    raw_sha256 CHECK (\n"
            "        typeof(raw_sha256) = 'text'\n"
            "        AND length(raw_sha256) = 71\n"
            "        AND substr(raw_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    encoding CHECK (\n"
            "        typeof(encoding) = 'text' AND encoding IN ('identity', 'gzip')\n"
            "    ),\n"
            "    PRIMARY KEY (raw_sha256, encoding)\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_encodings_1", "encodings", None),
    (
        "table",
        "partials",
        "partials",
        (
            "CREATE TABLE partials (\n"
            "    name PRIMARY KEY CHECK (\n"
            "        typeof(name) = 'text'\n"
            "        AND length(name) = 40\n"
            "        AND substr(name, 1, 8) = 'partial-'\n"
            "        AND substr(name, 9) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    request_key CHECK (\n"
            "        typeof(request_key) = 'text'\n"
            "        AND length(request_key) = 71\n"
            "        AND substr(request_key, 1, 7) = 'sha256:'\n"
            "        AND substr(request_key, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    length CHECK (typeof(length) = 'integer' AND length >= 0),\n"
            "    etag CHECK (etag IS NULL OR typeof(etag) = 'text'),\n"
            "    last_modified CHECK (last_modified IS NULL OR typeof(last_modified)"
            " = 'text'),\n"
            "    final_url_key CHECK (\n"
            "        typeof(final_url_key) = 'text'\n"
            "        AND length(final_url_key) = 71\n"
            "        AND substr(final_url_key, 1, 7) = 'sha256:'\n"
            "        AND substr(final_url_key, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    created CHECK (typeof(created) = 'integer')\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_partials_1", "partials", None),
    (
        "index",
        "partials_by_request",
        "partials",
        "CREATE INDEX partials_by_request ON partials (request_key)",
    ),
    (
        "table",
        "revalidations",
        "revalidations",
        (
            "CREATE TABLE revalidations (\n"
            "    request_key PRIMARY KEY CHECK (\n"
            "        typeof(request_key) = 'text'\n"
            "        AND length(request_key) = 71\n"
            "        AND substr(request_key, 1, 7) = 'sha256:'\n"
            "        AND substr(request_key, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    raw_sha256 CHECK (\n"
            "        typeof(raw_sha256) = 'text'\n"
            "        AND length(raw_sha256) = 71\n"
            "        AND substr(raw_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    etag CHECK (typeof(etag) = 'text')\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_revalidations_1", "revalidations", None),
    (
        "index",
        "revalidations_by_blob",
        "revalidations",
        "CREATE INDEX revalidations_by_blob ON revalidations (raw_sha256)",
    ),
}
"""The rows of a version-1 catalog's `sqlite_master`, each its type, its name,
its table, and its text, which pin the schema of version 1."""

VERSION_2_ROWS = {
    (
        "table",
        "record_sets",
        "record_sets",
        (
            "CREATE TABLE record_sets (\n"
            "    digest PRIMARY KEY CHECK (\n"
            "        typeof(digest) = 'text'\n"
            "        AND length(digest) = 71\n"
            "        AND substr(digest, 1, 7) = 'sha256:'\n"
            "        AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    name CHECK (\n"
            "        typeof(name) = 'text'\n"
            "        AND name NOT GLOB '*[^a-z0-9_.]*'\n"
            "        AND substr(name, 1, 1) GLOB '[a-z]'\n"
            "        AND instr(name, '.') BETWEEN 2 AND 33\n"
            "        AND substr(name, instr(name, '.') + 1, 1) GLOB '[a-z]'\n"
            "        AND instr(substr(name, instr(name, '.') + 1), '.') = 0\n"
            "        AND length(name) - instr(name, '.') <= 64\n"
            "    ),\n"
            "    records CHECK (\n"
            "        typeof(records) = 'integer' AND records BETWEEN 0 AND"
            " 9007199254740991\n"
            "    ),\n"
            "    root_sha256 CHECK (\n"
            "        typeof(root_sha256) = 'text'\n"
            "        AND length(root_sha256) = 71\n"
            "        AND substr(root_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(root_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    license_root_sha256 CHECK (\n"
            "        typeof(license_root_sha256) = 'text'\n"
            "        AND length(license_root_sha256) = 71\n"
            "        AND substr(license_root_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(license_root_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    schema_sha256 CHECK (\n"
            "        typeof(schema_sha256) = 'text'\n"
            "        AND length(schema_sha256) = 71\n"
            "        AND substr(schema_sha256, 1, 7) = 'sha256:'\n"
            "        AND substr(schema_sha256, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    )\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_record_sets_1", "record_sets", None),
    (
        "table",
        "snapshots",
        "snapshots",
        (
            "CREATE TABLE snapshots (\n"
            "    snapshot_id PRIMARY KEY CHECK (\n"
            "        typeof(snapshot_id) = 'text'\n"
            "        AND length(snapshot_id) = 71\n"
            "        AND substr(snapshot_id, 1, 7) = 'sha256:'\n"
            "        AND substr(snapshot_id, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    )\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_snapshots_1", "snapshots", None),
    (
        "table",
        "snapshot_record_sets",
        "snapshot_record_sets",
        (
            "CREATE TABLE snapshot_record_sets (\n"
            "    snapshot_id CHECK (\n"
            "        typeof(snapshot_id) = 'text'\n"
            "        AND length(snapshot_id) = 71\n"
            "        AND substr(snapshot_id, 1, 7) = 'sha256:'\n"
            "        AND substr(snapshot_id, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    digest CHECK (\n"
            "        typeof(digest) = 'text'\n"
            "        AND length(digest) = 71\n"
            "        AND substr(digest, 1, 7) = 'sha256:'\n"
            "        AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'\n"
            "    ),\n"
            "    PRIMARY KEY (snapshot_id, digest)\n"
            ")"
        ),
    ),
    ("index", "sqlite_autoindex_snapshot_record_sets_1", "snapshot_record_sets", None),
}
"""The rows that the schema's second step adds to `sqlite_master`, which pin
the second version's tables of record sets and snapshots."""

PINNED_ROWS = VERSION_1_ROWS | VERSION_2_ROWS
"""The rows of a new catalog's `sqlite_master`, which pin the schema of the
current version, 2."""


@dataclass(frozen=True, slots=True)
class Store:
    """A store's open root, with its location."""

    root: StoreRoot
    location: Path

    @property
    def catalog(self) -> Path:
        """The catalog's file."""
        return self.location / CATALOG_FILE


@contextmanager
def store(
    tmp_path: Path, *, shared: bool = False, disk: Disk | None = None
) -> Generator[Store]:
    """Open a store in a fresh directory, and close its root afterward.

    Args:
        tmp_path: The test's temporary directory.
        shared: Whether the store is declared shared.
        disk: The disk, or `None` for the system's.

    Yields:
        The store.
    """
    location = tmp_path / "store"
    access = Access(user=os.geteuid(), shared=shared)
    root = StoreRoot.open(disk or SystemDisk(), location, access)
    try:
        yield Store(root, location)
    finally:
        root.close()


@asynccontextmanager
async def opened(
    found: Store, settings: CatalogSettings | None = None
) -> AsyncGenerator[SqliteCatalog]:
    """Open a store's catalog, and close it afterward.

    Args:
        found: The store.
        settings: How to open it.

    Yields:
        The open catalog.
    """
    catalog = await SqliteCatalog.open(
        found.root, found.location, clock=FakeClock(), settings=settings
    )
    async with catalog:
        yield catalog


@pytest.fixture
def umask_022() -> Iterator[None]:
    """Run the test with the umask 022, the most common one.

    Yields:
        Nothing; the test runs under the umask.
    """
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def mode(path: Path) -> int:
    """Read a file's permission bits.

    Args:
        path: The file.

    Returns:
        Its mode, without its kind.
    """
    return stat.S_IMODE(path.lstat().st_mode)


def header(path: Path) -> bytes:
    """Read the bytes of a database's header that name its journal mode.

    Args:
        path: The database.

    Returns:
        Bytes 18 and 19 of its header.
    """
    return path.read_bytes()[18:20]


def raw(path: Path) -> closing[sqlite3.Connection]:
    """Open a database directly, as another program would, closed afterward.

    Args:
        path: The database.

    Returns:
        A context that holds the connection and closes it.
    """
    return closing(sqlite3.connect(path, autocommit=True, timeout=0))


def schema_rows(path: Path) -> set[tuple[object, ...]]:
    """Read the rows of a database's `sqlite_master`.

    Args:
        path: The database.

    Returns:
        Each row's type, name, table, and text.
    """
    with raw(path) as connection:
        rows = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master"
        ).fetchall()
    return {tuple(row) for row in rows}


def user_version(path: Path) -> int:
    """Read a database's `user_version`.

    Args:
        path: The database.

    Returns:
        The version.
    """
    with raw(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert isinstance(version, int)
    return version


def make_empty(path: Path) -> None:
    """Make an empty file that the store accepts as a catalog.

    Args:
        path: Where.
    """
    path.write_bytes(b"")
    path.chmod(0o600)


def keeping(
    kept: list[sqlite3.Connection], *, hook: list[object] | None = None
) -> type[sqlite3.Connection]:
    """Make a connection class whose close is left to the test.

    The catalog closes its connection when it refuses a file, so a test that
    reads what the hardening did after a refusal keeps the connection open
    and closes it itself. The catalog installs its progress handler right
    after it connects, before any statement, which is where the class keeps
    the connection.

    Args:
        kept: Where each connection made is kept.
        hook: Where to record each call of an application function,
            `app_hook`, that the connection then registers, or `None` to
            register none.

    Returns:
        The class.
    """

    class Kept(sqlite3.Connection):
        @override
        def set_progress_handler(
            self, progress_handler: Callable[[], int | None] | None, n: int
        ) -> None:
            kept.append(self)
            if hook is not None:
                self.create_function(
                    "app_hook", 1, lambda value: hook.append(value) or 1
                )
            super().set_progress_handler(progress_handler, n)

        @override
        def close(self) -> None:
            pass

    return Kept


def lying(name: str) -> type[sqlite3.Connection]:
    """Make a connection class that reads one setting back as it was not set.

    Args:
        name: The setting's constant's name.

    Returns:
        The class.
    """
    op = getattr(sqlite3, name)

    class Lying(sqlite3.Connection):
        @override
        def getconfig(self, op_: int, /) -> bool:
            held = super().getconfig(op_)
            return not held if op_ == op else held

    return Lying


def failing_to_connect() -> type[sqlite3.Connection]:
    """Make a connection class whose open fails as SQLite's cannot-open does.

    Returns:
        The class.
    """

    class Failing(sqlite3.Connection):
        def __init__(self, *_: object, **__: object) -> None:
            error = sqlite3.OperationalError("unable to open database file")
            error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
            error.sqlite_errorname = "SQLITE_CANTOPEN"
            raise error

    return Failing


def craft(path: Path, *, guarded: bool = False) -> None:
    """Write a crafted database, at version 1, with a trigger and a view.

    Its trigger writes a row into `side`, and its view reads `blobs`. With
    `guarded`, its table `guarded` also has a `CHECK` that calls an
    application function.

    Args:
        path: Where.
        guarded: Whether to add the table `guarded`.
    """
    with raw(path) as maker:
        maker.create_function("app_hook", 1, lambda _: 1)
        maker.execute("CREATE TABLE blobs (raw TEXT, size INTEGER)")
        maker.execute("CREATE TABLE side (note TEXT)")
        if guarded:
            maker.execute("CREATE TABLE guarded (x TEXT, CHECK (app_hook(x) = 1))")
        maker.execute(
            "CREATE TRIGGER noted AFTER INSERT ON blobs"
            " BEGIN INSERT INTO side VALUES ('fired'); END"
        )
        maker.execute("CREATE VIEW everything AS SELECT * FROM blobs")
        maker.execute("PRAGMA user_version = 1")
    path.chmod(0o600)


def assert_sqlite_error(
    caught: pytest.ExceptionInfo[sqlite3.Error], kind: type[sqlite3.Error], message: str
) -> None:
    """Check that SQLite raised one exact class with one exact message.

    Args:
        caught: What was raised.
        kind: The class expected.
        message: The whole message expected.
    """
    assert type(caught.value) is kind
    assert str(caught.value) == message


# The numbers, each from its one place.


def test_the_catalog_has_the_numbers_of_its_record() -> None:
    """The floor, the busy rule, the progress handler, and `synchronous`."""
    assert SQLITE_FLOOR == (3, 31, 0)
    assert BUSY_RETRY == 0.05
    assert BUSY_BOUND == 60.0
    assert PROGRESS_STEPS == 10_000
    assert SYNCHRONOUS == "NORMAL"
    assert HISTORY == (SCHEMA, SNAPSHOT_SCHEMA)


def test_the_hardening_turns_defensive_mode_on_and_the_rest_off() -> None:
    """Defensive mode on; `trusted_schema`, triggers, views, extensions off."""
    assert HARDENING == (
        ("SQLITE_DBCONFIG_DEFENSIVE", True),
        ("SQLITE_DBCONFIG_TRUSTED_SCHEMA", False),
        ("SQLITE_DBCONFIG_ENABLE_TRIGGER", False),
        ("SQLITE_DBCONFIG_ENABLE_VIEW", False),
        ("SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION", False),
    )


def test_the_linked_sqlite_has_every_constant_of_the_hardening() -> None:
    """This Python's `sqlite3` has each constant, and SQLite is above the floor."""
    build = SqliteBuild.linked()
    assert build.version == sqlite3.sqlite_version_info
    assert build.version >= SQLITE_FLOOR
    assert build.constants == {name: getattr(sqlite3, name) for name, _ in HARDENING}


# The floor and the protections.


@pytest.mark.anyio
async def test_an_sqlite_below_the_floor_is_refused_by_its_version(
    tmp_path: Path,
) -> None:
    """SQLite 3.30.0 is refused with `store.catalog_unusable`, naming it."""
    old = replace(SqliteBuild.linked(), version=(3, 30, 0))
    with store(tmp_path) as found:
        with raises_exactly(
            CatalogUnusableError,
            "the catalog needs SQLite 3.31.0 or later, and provsnap runs with"
            " SQLite 3.30.0",
        ):
            await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=CatalogSettings(sqlite=old),
            )
        assert not found.catalog.exists()


@pytest.mark.anyio
async def test_an_sqlite_at_the_floor_is_accepted(tmp_path: Path) -> None:
    """The floor itself is enough."""
    floor = replace(SqliteBuild.linked(), version=(3, 31, 0))
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(sqlite=floor)) as catalog:
            assert await catalog.blob(DIGEST) is None


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "_value"), HARDENING)
async def test_a_python_that_lacks_a_protection_is_refused(
    tmp_path: Path, *, name: str, _value: bool
) -> None:
    """A `sqlite3` module without one of the constants refuses the catalog."""
    linked = SqliteBuild.linked()
    lacking = replace(
        linked,
        constants={
            key: value for key, value in linked.constants.items() if key != name
        },
    )
    with store(tmp_path) as found:
        with raises_exactly(
            CatalogUnusableError,
            f"the catalog needs SQLite's protection {name}, which this Python's"
            " sqlite3 module lacks",
        ):
            await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=CatalogSettings(sqlite=lacking),
            )
        assert not found.catalog.exists()


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "value"), HARDENING)
async def test_a_protection_that_does_not_hold_refuses_the_catalog(
    tmp_path: Path, *, name: str, value: bool
) -> None:
    """A setting that SQLite reads back as not made refuses the catalog."""
    state = "on" if value else "off"
    with (
        store(tmp_path) as found,
        raises_exactly(
            CatalogUnusableError,
            f"the catalog's protection {name} could not be turned {state}",
        ),
    ):
        await SqliteCatalog.open(
            found.root,
            found.location,
            clock=FakeClock(),
            settings=CatalogSettings(factory=lying(name)),
        )


@pytest.mark.anyio
async def test_a_protection_that_sqlite_does_not_know_refuses_the_catalog(
    tmp_path: Path,
) -> None:
    """A constant that the linked SQLite refuses counts as a setting not made."""
    linked = SqliteBuild.linked()
    unknown = replace(
        linked, constants={**linked.constants, "SQLITE_DBCONFIG_ENABLE_VIEW": 999_999}
    )
    with (
        store(tmp_path) as found,
        raises_exactly(
            CatalogUnusableError,
            "the catalog's protection SQLITE_DBCONFIG_ENABLE_VIEW could not be"
            " turned off",
        ),
    ):
        await SqliteCatalog.open(
            found.root,
            found.location,
            clock=FakeClock(),
            settings=CatalogSettings(sqlite=unknown),
        )


# The file: created by the store, with its mode, and checked.


@pytest.mark.anyio
@pytest.mark.usefixtures("umask_022")
async def test_a_missing_catalog_is_created_empty_with_the_private_mode(
    tmp_path: Path,
) -> None:
    """With the umask 022, the catalog and its side files are 0600."""
    with store(tmp_path) as found:
        async with opened(found) as catalog:
            assert await catalog.blob(DIGEST) is None
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
            for name in (CATALOG_FILE, f"{CATALOG_FILE}-wal", f"{CATALOG_FILE}-shm"):
                assert mode(found.location / name) == 0o600
        assert user_version(found.catalog) == 2


@pytest.mark.anyio
@pytest.mark.usefixtures("umask_022")
async def test_a_shared_store_creates_its_catalog_with_the_shared_mode(
    tmp_path: Path,
) -> None:
    """With the umask 022, a shared store's catalog and side files are 0660."""
    with store(tmp_path, shared=True) as found:
        async with opened(found) as catalog:
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
            for name in (CATALOG_FILE, f"{CATALOG_FILE}-wal", f"{CATALOG_FILE}-shm"):
                assert mode(found.location / name) == 0o660


@pytest.mark.anyio
async def test_a_new_catalog_has_the_pinned_schema_in_wal_mode(tmp_path: Path) -> None:
    """The schema's exact text, version 2, WAL, and `synchronous` `NORMAL`."""
    kept: list[sqlite3.Connection] = []
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(factory=keeping(kept))):
            (connection,) = kept
            assert connection.execute("PRAGMA synchronous").fetchone() == (1,)
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert connection.execute("PRAGMA busy_timeout").fetchone() == (0,)
        sqlite3.Connection.close(connection)
        assert schema_rows(found.catalog) == PINNED_ROWS
        assert user_version(found.catalog) == 2
        assert header(found.catalog) == WAL


@pytest.mark.anyio
async def test_the_progress_handler_lets_a_statement_outside_a_call_run(
    tmp_path: Path,
) -> None:
    """Between calls, the handler ends nothing, even polled at every step."""
    kept: list[sqlite3.Connection] = []
    settings = CatalogSettings(factory=keeping(kept), progress_steps=1)
    with store(tmp_path) as found:
        async with opened(found, settings) as catalog:
            await catalog.add_blob(BLOB, ContentEncoding.GZIP)
            (connection,) = kept
            rows = connection.execute("SELECT raw_sha256 FROM blobs").fetchall()
            assert rows == [(DIGEST,)]
        sqlite3.Connection.close(connection)


@pytest.mark.anyio
async def test_an_existing_catalog_is_opened_as_it_is(tmp_path: Path) -> None:
    """A catalog opened again keeps its rows."""
    with store(tmp_path) as found:
        async with opened(found) as catalog:
            await catalog.add_blob(BLOB, ContentEncoding.GZIP)
        async with opened(found) as catalog:
            assert await catalog.blob(DIGEST) == BLOB
            assert await catalog.encodings(DIGEST) == {ContentEncoding.GZIP}


@pytest.mark.anyio
async def test_an_empty_file_opens_as_a_new_catalog(tmp_path: Path) -> None:
    """A zero-length file is a new catalog, whose schema is created."""
    with store(tmp_path) as found:
        make_empty(found.catalog)
        async with opened(found) as catalog:
            assert await catalog.blob(DIGEST) is None
        assert schema_rows(found.catalog) == PINNED_ROWS


@pytest.mark.anyio
async def test_a_link_planted_at_the_catalog_is_refused_and_its_target_kept(
    tmp_path: Path,
) -> None:
    """SQLite never follows a link at `catalog.sqlite`, nor writes its target."""
    target = tmp_path / "target"
    target.write_bytes(b"precious")
    with store(tmp_path) as found:
        found.catalog.symlink_to(target)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite is a link, which the store never follows",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
    assert target.read_bytes() == b"precious"


@pytest.mark.anyio
async def test_a_directory_in_place_of_the_catalog_is_refused(tmp_path: Path) -> None:
    """The catalog must be a regular file."""
    with store(tmp_path) as found:
        found.catalog.mkdir()
        with raises_exactly(
            StoreUnusableError, "the store's catalog.sqlite is not a regular file"
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_fifo_in_place_of_the_catalog_is_refused(tmp_path: Path) -> None:
    """A FIFO is refused at once, without waiting for a writer."""
    with store(tmp_path) as found:
        os.mkfifo(found.catalog)
        with raises_exactly(
            StoreUnusableError, "the store's catalog.sqlite is not a regular file"
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_private_store_refuses_a_catalog_that_others_can_write(
    tmp_path: Path,
) -> None:
    """In a private store, group or others may not write the catalog."""
    with store(tmp_path) as found:
        make_empty(found.catalog)
        found.catalog.chmod(0o620)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite can be written by users other than its"
            " owner, and the store is not declared shared: its mode is 0620",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_shared_store_accepts_a_catalog_that_its_group_can_write(
    tmp_path: Path,
) -> None:
    """In a store declared shared, the shared mode's write bits pass."""
    with store(tmp_path, shared=True) as found:
        make_empty(found.catalog)
        found.catalog.chmod(0o666)
        async with opened(found) as catalog:
            assert await catalog.blob(DIGEST) is None


@pytest.mark.anyio
async def test_a_catalog_replaced_between_its_check_and_its_connection_is_refused(
    tmp_path: Path,
) -> None:
    """The comparison after the connection sees the file that SQLite opened."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        swapped = tmp_path / "swapped"
        make_empty(swapped)

        def swap() -> None:
            swapped.replace(found.catalog)

        disk.on(Step.STATUS, Run(swap), match=CATALOG_FILE, after=True)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite changed between its check and its connection",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_catalog_removed_after_its_connection_is_refused(
    tmp_path: Path,
) -> None:
    """A path that leads to nothing after the connection is a changed file."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        # The first look at the name is the check's, the second the
        # comparison's, after the connection.
        disk.on(Step.STATUS_AT, Fail(errno.ENOENT), match=CATALOG_FILE, nth=2)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite changed between its check and its connection",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_failed_comparison_is_an_io_failure(tmp_path: Path) -> None:
    """A path that cannot be examined after the connection fails the open."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        disk.on(Step.STATUS_AT, Fail(errno.EIO), match=CATALOG_FILE, nth=2)
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be examined (EIO)"
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_catalog_removed_as_it_was_created_is_refused(tmp_path: Path) -> None:
    """A file that disappears between its creation and its check is refused."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        disk.on(
            Step.CREATE_FILE, Run(found.catalog.unlink), match=CATALOG_FILE, after=True
        )
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite was removed as it was created",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_new_catalog_whose_mode_cannot_be_set_is_left_in_place(
    tmp_path: Path,
) -> None:
    """Another process may have opened the new `catalog.sqlite`, so its name stays."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        disk.on(Step.SET_MODE, Fail(errno.EIO), match=CATALOG_FILE)
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be given its mode (EIO)"
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
        assert found.catalog.is_file()
        assert Step.REMOVE not in [call.step for call in disk.calls]


@pytest.mark.anyio
async def test_a_failure_to_close_the_checked_file_is_reported_at_the_close(
    tmp_path: Path,
) -> None:
    """The checked descriptor is closed with the connection, and its failure told."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        make_empty(found.catalog)
        catalog = await SqliteCatalog.open(
            found.root, found.location, clock=FakeClock()
        )
        assert not [
            call
            for call in disk.calls
            if call.step is Step.CLOSE and call.name == CATALOG_FILE
        ]
        disk.on(Step.CLOSE, Fail(errno.EIO), match=CATALOG_FILE, after=True)
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be closed (EIO)"
        ):
            await catalog.close()
        await catalog.close()
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.blob(DIGEST)


@pytest.mark.anyio
async def test_a_failure_to_examine_the_checked_file_fails_the_open(
    tmp_path: Path,
) -> None:
    """The open fails when its status cannot be read, and closes nothing.

    A descriptor whose file cannot be named may be of a file that another
    catalog of the process has open, so it is kept rather than closed.
    """
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as found:
        make_empty(found.catalog)
        disk.on(Step.STATUS, Fail(errno.EIO), match=CATALOG_FILE, nth=2)
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be examined (EIO)"
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
        closes = [
            call
            for call in disk.calls
            if call.step is Step.CLOSE and call.name == CATALOG_FILE
        ]
        assert closes == []


@pytest.mark.anyio
async def test_sqlite_that_cannot_open_the_file_leaves_the_store_unusable(
    tmp_path: Path,
) -> None:
    """SQLite's cannot-open is `store.unusable`, as any open that fails."""
    with (
        store(tmp_path) as found,
        raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite cannot be opened (SQLITE_CANTOPEN)",
        ),
    ):
        await SqliteCatalog.open(
            found.root,
            found.location,
            clock=FakeClock(),
            settings=CatalogSettings(factory=failing_to_connect()),
        )


# A crafted database in place of the catalog.


@pytest.mark.anyio
async def test_a_crafted_catalog_is_refused_and_never_written_to(
    tmp_path: Path,
) -> None:
    """Its schema is refused before WAL is set, so its header names the old journal."""
    with store(tmp_path) as found:
        craft(found.catalog)
        before = found.catalog.read_bytes()
        assert header(found.catalog) == LEGACY
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's (1)",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
        assert header(found.catalog) == LEGACY
        assert found.catalog.read_bytes() == before


@pytest.mark.anyio
async def test_a_crafted_check_that_names_an_unknown_function_fails_quick_check(
    tmp_path: Path,
) -> None:
    """`quick_check` refuses a `CHECK` that calls a function provsnap never made."""
    with store(tmp_path) as found:
        craft(found.catalog, guarded=True)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite cannot be trusted: SQLite reported"
            " SQLITE_ERROR",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
        assert header(found.catalog) == LEGACY


@pytest.fixture
async def hardened(tmp_path: Path) -> AsyncIterator[sqlite3.Connection]:
    """Open a crafted catalog, and keep the connection that the open hardened.

    The connection, which the hardening set up before any row was read, is
    kept whether the open refuses the crafted file or not. So each
    protection is seen on its own, with the checks of the file in place or
    disabled. The refusal itself is pinned by its own test.

    Args:
        tmp_path: The test's temporary directory.

    Yields:
        The hardened connection, closed afterward.
    """
    kept: list[sqlite3.Connection] = []
    with store(tmp_path) as found:
        craft(found.catalog)
        try:
            catalog = await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=CatalogSettings(factory=keeping(kept)),
            )
        except CatalogUnusableError:
            pass
        else:
            await catalog.close()
        (connection,) = kept
        try:
            yield connection
        finally:
            sqlite3.Connection.close(connection)


@pytest.mark.anyio
async def test_defensive_mode_keeps_the_schema_from_being_edited(
    hardened: sqlite3.Connection,
) -> None:
    """Even with `writable_schema` on, `sqlite_master` may not be modified."""
    hardened.execute("PRAGMA writable_schema = ON")
    with pytest.raises(sqlite3.OperationalError) as caught:
        hardened.execute("UPDATE sqlite_master SET sql = sql WHERE name = 'side'")
    assert_sqlite_error(
        caught, sqlite3.OperationalError, "table sqlite_master may not be modified"
    )


@pytest.mark.anyio
async def test_a_crafted_check_that_calls_an_application_function_is_unsafe(
    tmp_path: Path,
) -> None:
    """With `trusted_schema` off, a crafted `CHECK` cannot call into provsnap.

    SQLite judges a schema's functions when it first reads the schema, so the
    connection has the application function before any statement runs, as
    it would if provsnap registered one.
    """
    calls: list[object] = []
    kept: list[sqlite3.Connection] = []
    with store(tmp_path) as found:
        craft(found.catalog, guarded=True)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite cannot be trusted: SQLite reported"
            " SQLITE_CORRUPT",
        ):
            await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=CatalogSettings(factory=keeping(kept, hook=calls)),
            )
        (connection,) = kept
        try:
            with pytest.raises(sqlite3.DatabaseError) as caught:
                connection.execute("INSERT INTO guarded VALUES ('a')")
        finally:
            sqlite3.Connection.close(connection)
    assert_sqlite_error(
        caught,
        sqlite3.DatabaseError,
        "malformed database schema (guarded) - unsafe use of app_hook()",
    )
    assert calls == []


@pytest.mark.anyio
async def test_a_crafted_trigger_does_not_run(hardened: sqlite3.Connection) -> None:
    """With triggers off, a row inserted into `blobs` fires nothing."""
    hardened.execute("INSERT INTO blobs VALUES ('x', 1)")
    assert hardened.execute("SELECT count(*) FROM side").fetchone() == (0,)


@pytest.mark.anyio
async def test_a_crafted_view_cannot_be_read(hardened: sqlite3.Connection) -> None:
    """With views off, reading a crafted view is refused."""
    with pytest.raises(sqlite3.OperationalError) as caught:
        hardened.execute("SELECT * FROM everything").fetchall()
    assert_sqlite_error(
        caught, sqlite3.OperationalError, 'access to view "everything" prohibited'
    )


@pytest.mark.anyio
async def test_the_hardened_connection_loads_no_extension(
    hardened: sqlite3.Connection,
) -> None:
    """Extension loading reads back off on the connection that the open made."""
    assert hardened.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION) is False
    assert hardened.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE) is True


# The file's content: integrity, schema, and version.


@pytest.mark.anyio
async def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path) -> None:
    """A file of other bytes fails its integrity check."""
    with store(tmp_path) as found:
        found.catalog.write_bytes(b"not a database" * 512)
        found.catalog.chmod(0o600)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite cannot be trusted: SQLite reported"
            " SQLITE_NOTADB",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_catalog_that_fails_quick_check_is_refused(tmp_path: Path) -> None:
    """A row that breaks a `CHECK` constraint fails `quick_check` at the next open."""
    with store(tmp_path) as found:
        async with opened(found):
            pass
        with raw(found.catalog) as writer:
            writer.execute("PRAGMA ignore_check_constraints = ON")
            writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (DIGEST, -1, CONTENT))
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite fails its integrity check (quick_check)",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_schema_other_than_its_versions_is_refused(tmp_path: Path) -> None:
    """A version-2 catalog with a table more is refused, not repaired."""
    with store(tmp_path) as found:
        async with opened(found):
            pass
        with raw(found.catalog) as writer:
            writer.execute("CREATE TABLE extra (x)")
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's (2)",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_schema_at_version_zero_is_refused(tmp_path: Path) -> None:
    """A file with tables and no version is not a new catalog."""
    with store(tmp_path) as found:
        with raw(found.catalog) as writer:
            writer.execute("CREATE TABLE blobs (x)")
        found.catalog.chmod(0o600)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's (0)",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_negative_version_is_refused(tmp_path: Path) -> None:
    """A `user_version` below zero is no version of the catalog."""
    with store(tmp_path) as found:
        with raw(found.catalog) as writer:
            writer.execute("PRAGMA user_version = -3")
        found.catalog.chmod(0o600)
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())


@pytest.mark.anyio
async def test_a_newer_version_is_refused(tmp_path: Path) -> None:
    """A catalog that a newer provsnap migrated is refused, never migrated back."""
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(history=(*HISTORY, NOTES))):
            pass
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite is of version 3, newer than this provsnap's"
            " 2, so a newer provsnap made it",
        ):
            await SqliteCatalog.open(found.root, found.location, clock=FakeClock())
        assert user_version(found.catalog) == 3


# Migrations, with a synthetic history.


@pytest.mark.anyio
async def test_a_version_one_catalog_migrates_to_a_synthetic_second_version(
    tmp_path: Path,
) -> None:
    """Each step runs once, sets the next version, and keeps the rows."""
    history = (SCHEMA, NOTES)
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(history=(SCHEMA,))) as catalog:
            await catalog.add_blob(BLOB, ContentEncoding.IDENTITY)
        assert user_version(found.catalog) == 1
        async with opened(found, CatalogSettings(history=history)) as catalog:
            assert await catalog.blob(DIGEST) == BLOB
        assert user_version(found.catalog) == 2
        assert ("table", "notes", "notes", NOTES[0]) in schema_rows(found.catalog)
        async with opened(found, CatalogSettings(history=history)) as catalog:
            assert await catalog.blob(DIGEST) == BLOB


@pytest.mark.anyio
async def test_a_catalog_migrates_one_step_at_a_time(tmp_path: Path) -> None:
    """A version-1 catalog reaches version 3 through version 2."""
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(history=(SCHEMA,))):
            pass
        async with opened(found, CatalogSettings(history=(SCHEMA, NOTES, LABELS))):
            pass
        assert user_version(found.catalog) == 3
        created = tmp_path / "fresh"
        with store(created) as fresh:
            async with opened(fresh, CatalogSettings(history=(SCHEMA, NOTES, LABELS))):
                pass
            assert schema_rows(fresh.catalog) == schema_rows(found.catalog)


@pytest.mark.anyio
async def test_a_new_catalog_is_created_at_the_current_version(tmp_path: Path) -> None:
    """A new file takes every step of the history in one creation."""
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(history=(SCHEMA, NOTES))):
            pass
        assert user_version(found.catalog) == 2
        assert schema_rows(found.catalog) == VERSION_1_ROWS | {
            ("table", "notes", "notes", NOTES[0])
        }


@pytest.mark.anyio
async def test_a_catalog_whose_first_version_differs_is_refused(tmp_path: Path) -> None:
    """A history whose version 1 is not the file's refuses the file."""
    with store(tmp_path) as found:
        async with opened(found, CatalogSettings(history=(SCHEMA,))):
            pass
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite has a schema other than its version's (1)",
        ):
            await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=CatalogSettings(history=(NOTES,)),
            )


# Misuse.


@pytest.mark.anyio
async def test_a_relative_location_is_misuse(tmp_path: Path) -> None:
    """The location through which SQLite opens the file must be absolute."""
    with (
        store(tmp_path) as found,
        raises_exactly(InternalError, "the store's location must be an absolute path"),
    ):
        await SqliteCatalog.open(found.root, Path("store"), clock=FakeClock())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ("settings", "a catalog's settings are CatalogSettings"),
        (
            CatalogSettings(history=()),
            "a schema's history is a tuple of one step or more, each a tuple of text",
        ),
        (
            CatalogSettings(history=untyped([SCHEMA])),
            "a schema's history is a tuple of one step or more, each a tuple of text",
        ),
        (
            CatalogSettings(history=untyped((["CREATE TABLE x (y)"],))),
            "a schema's history is a tuple of one step or more, each a tuple of text",
        ),
        (
            CatalogSettings(history=untyped(((b"CREATE TABLE x (y)",),))),
            "a schema's history is a tuple of one step or more, each a tuple of text",
        ),
        (
            CatalogSettings(progress_steps=0),
            "the progress handler runs every whole number of steps, from 1",
        ),
        (
            CatalogSettings(progress_steps=untyped(1.5)),
            "the progress handler runs every whole number of steps, from 1",
        ),
        *[
            (
                CatalogSettings(close_grace=untyped(grace)),
                "a catalog's close_grace must be a positive, finite number of seconds",
            )
            for grace in (0, -1.0, float("inf"), float("nan"), "5", True)
        ],
    ],
)
async def test_malformed_settings_are_misuse(
    tmp_path: Path, settings: object, message: str
) -> None:
    """Settings that provsnap's own code got wrong are a plain `InternalError`."""
    with store(tmp_path) as found:
        with raises_exactly(InternalError, message):
            await SqliteCatalog.open(
                found.root,
                found.location,
                clock=FakeClock(),
                settings=untyped(settings),
            )
        assert not found.catalog.exists()

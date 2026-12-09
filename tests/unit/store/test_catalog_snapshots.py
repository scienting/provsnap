# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the catalog's version 2: its migration, and its new rows.

Each test opens a catalog in a fresh store on a temporary directory, through
the `SnapshotCatalog` port where it reads or adds rows. A row that the store
would never write is planted through a second connection that turns SQLite's
`CHECK` constraints off, as a damaged or crafted file could hold it.
"""

import os
import random
import sqlite3
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import override

import pytest
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.errors import InternalError
from provsnap._core.merkle import record_set_digest
from provsnap._core.schema import RECORD_SET_NAME
from provsnap._ports import (
    BlobRecord,
    Catalog,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
    SnapshotCatalog,
    SnapshotRow,
    TableRecord,
)
from provsnap._store.catalog import (
    HARDENING,
    HISTORY,
    SCHEMA,
    CatalogSettings,
    SqliteCatalog,
)
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import IoFailedError, StoreUnusableError

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
C = "sha256:" + "c" * 64
D = "sha256:" + "d" * 64
KEY = "sha256:" + "1" * 64
FINAL = "sha256:" + "3" * 64
SNAPSHOT = "sha256:" + "5" * 64
OTHER_SNAPSHOT = "sha256:" + "6" * 64
CATALOG_FILE = "catalog.sqlite"
SEED = 2026
NEW_TABLES = ("record_sets", "snapshots", "snapshot_record_sets")


def table(
    name: str = "pdb.entries",
    *,
    root: str = A,
    schema: str = B,
    license_root: str = C,
    records: int = 7,
) -> TableRecord:
    """Make a table's record whose digest is the digest of its three digests.

    Args:
        name: The record set's full name.
        root: Its data root.
        schema: Its schema's hash.
        license_root: Its license root.
        records: Its count of records.

    Returns:
        The record.
    """
    return TableRecord(
        digest=record_set_digest(root, schema, license_root),
        name=name,
        records=records,
        schema_sha256=schema,
        root_sha256=root,
        license_root_sha256=license_root,
    )


FIRST = table()
SECOND = table("pdb.ligands", root=D, records=0)


def values(record: TableRecord) -> tuple[object, ...]:
    """Lay a table's record out as a row of `record_sets`, in its columns' order.

    Args:
        record: The record.

    Returns:
        Its digest, name, count, data root, license root, and schema's hash.
    """
    return (
        record.digest,
        record.name,
        record.records,
        record.root_sha256,
        record.license_root_sha256,
        record.schema_sha256,
    )


@contextmanager
def store(tmp_path: Path) -> Generator[tuple[StoreRoot, Path]]:
    """Open a private store in a fresh directory, and close its root afterward.

    Args:
        tmp_path: The test's temporary directory.

    Yields:
        The open root and its location.
    """
    location = tmp_path / "store"
    root = StoreRoot.open(SystemDisk(), location, Access(user=os.geteuid()))
    try:
        yield root, location
    finally:
        root.close()


@asynccontextmanager
async def opened(tmp_path: Path) -> AsyncGenerator[tuple[SqliteCatalog, Path]]:
    """Open a catalog in a fresh store, and close both afterward.

    Args:
        tmp_path: The test's temporary directory.

    Yields:
        The catalog and its file.
    """
    with store(tmp_path) as (root, location):
        catalog = await SqliteCatalog.open(root, location, clock=FakeClock())
        async with catalog:
            yield catalog, location / CATALOG_FILE


def planter(path: Path) -> closing[sqlite3.Connection]:
    """Open a second connection that writes rows past the `CHECK` constraints.

    Args:
        path: The catalog's file.

    Returns:
        A context that holds the connection and closes it.
    """
    connection = sqlite3.connect(path, autocommit=True, timeout=0)
    connection.execute("PRAGMA ignore_check_constraints = ON")
    return closing(connection)


def read(path: Path, query: str) -> list[tuple[object, ...]]:
    """Run one query on a catalog's file, with no catalog open.

    Args:
        path: The catalog's file.
        query: The query.

    Returns:
        Its rows, sorted.
    """
    with closing(sqlite3.connect(path, autocommit=True)) as connection:
        return sorted(connection.execute(query).fetchall())


def user_version(path: Path) -> int:
    """Read a catalog's `user_version`.

    Args:
        path: The catalog's file.

    Returns:
        The version.
    """
    ((version,),) = read(path, "PRAGMA user_version")
    assert isinstance(version, int)
    return version


def tables(path: Path) -> list[str]:
    """Name the tables of a catalog's file.

    Args:
        path: The catalog's file.

    Returns:
        The names, sorted.
    """
    rows = read(path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    return [str(name) for (name,) in rows]


def as_ports(catalog: SqliteCatalog) -> tuple[Catalog, SnapshotCatalog]:
    """Use the catalog as both ports, which the type checker checks.

    Args:
        catalog: The catalog.

    Returns:
        The same catalog, as a `Catalog` and as a `SnapshotCatalog`.
    """
    return catalog, catalog


# The migration from version 1.


@pytest.mark.anyio
async def test_a_version_one_catalog_migrates_to_version_two_and_keeps_its_rows(
    tmp_path: Path,
) -> None:
    """Every row of version 1 stays, and the three new tables start empty."""
    blob = BlobRecord(raw_sha256=A, size=5, content_sha256=D)
    revalidation = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
    partial = PartialRow(
        name="partial-" + "0" * 32,
        request_key=KEY,
        length=10,
        etag=None,
        last_modified=None,
        final_url_key=FINAL,
        created=FakeClock().wall(),
    )
    first = CatalogSettings(history=(SCHEMA,))
    with store(tmp_path) as (root, location):
        path = location / CATALOG_FILE
        old = await SqliteCatalog.open(
            root, location, clock=FakeClock(), settings=first
        )
        async with old:
            await old.add_blob(blob, ContentEncoding.GZIP, revalidation=revalidation)
            await old.add_blob(blob, ContentEncoding.IDENTITY)
            await old.put_partial(partial)
        assert user_version(path) == 1
        assert not set(NEW_TABLES) & set(tables(path))
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as catalog:
            assert await catalog.blob(A) == blob
            assert await catalog.encodings(A) == {
                ContentEncoding.GZIP,
                ContentEncoding.IDENTITY,
            }
            assert await catalog.revalidation(KEY) == revalidation
            assert await catalog.partials(KEY) == (partial,)
            assert await catalog.record_set(FIRST.digest) is None
            assert await catalog.snapshot(SNAPSHOT) is None
        assert user_version(path) == 2
        for name in NEW_TABLES:
            assert read(path, f"SELECT * FROM {name}") == []  # noqa: S608 - the name is one of the test's literals
    with store(tmp_path / "fresh") as (root, location):
        async with await SqliteCatalog.open(root, location, clock=FakeClock()):
            pass
        fresh = location / CATALOG_FILE
        query = "SELECT type, name, tbl_name, sql FROM sqlite_master"
        assert read(fresh, query) == read(path, query)


def failing_at(statement: str) -> type[sqlite3.Connection]:
    """Make a connection class that fails, as a disk error would, at one statement.

    Args:
        statement: The start of the statement that fails.

    Returns:
        The class.
    """

    class Failing(sqlite3.Connection):
        @override
        def execute(self, sql: str, parameters: object = (), /) -> sqlite3.Cursor:
            if sql.startswith(statement):
                error = sqlite3.OperationalError("disk I/O error")
                error.sqlite_errorcode = sqlite3.SQLITE_IOERR
                error.sqlite_errorname = "SQLITE_IOERR"
                raise error
            return super().execute(sql, untyped(parameters))

    return Failing


@pytest.mark.anyio
async def test_a_migration_that_fails_leaves_version_one_whole(tmp_path: Path) -> None:
    """The step is one transaction: a failure at its last table leaves none of it."""
    blob = BlobRecord(raw_sha256=A, size=5, content_sha256=D)
    with store(tmp_path) as (root, location):
        path = location / CATALOG_FILE
        first = CatalogSettings(history=(SCHEMA,))
        old = await SqliteCatalog.open(
            root, location, clock=FakeClock(), settings=first
        )
        async with old:
            await old.add_blob(blob, ContentEncoding.IDENTITY)
        before = tables(path)
        failing = CatalogSettings(
            factory=failing_at("CREATE TABLE snapshot_record_sets")
        )
        with raises_exactly(
            IoFailedError, "the store's catalog.sqlite cannot be used (SQLITE_IOERR)"
        ):
            await SqliteCatalog.open(
                root, location, clock=FakeClock(), settings=failing
            )
        assert user_version(path) == 1
        assert tables(path) == before
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as catalog:
            assert await catalog.blob(A) == blob
        assert user_version(path) == 2


# The open of an existing catalog alone.


@pytest.mark.anyio
async def test_an_open_of_the_existing_catalog_creates_nothing(tmp_path: Path) -> None:
    """With no `catalog.sqlite`, it finds no catalog and leaves the root as it was."""
    with store(tmp_path) as (root, location):
        before = sorted(location.iterdir())
        assert (
            await SqliteCatalog.open_existing(root, location, clock=FakeClock()) is None
        )
        assert sorted(location.iterdir()) == before


@pytest.mark.anyio
async def test_an_open_of_the_existing_catalog_migrates_it(tmp_path: Path) -> None:
    """A version-1 catalog is opened as `open` opens it, migrated to version 2."""
    blob = BlobRecord(raw_sha256=A, size=5, content_sha256=D)
    with store(tmp_path) as (root, location):
        first = CatalogSettings(history=(SCHEMA,))
        old = await SqliteCatalog.open(
            root, location, clock=FakeClock(), settings=first
        )
        async with old:
            await old.add_blob(blob, ContentEncoding.IDENTITY)
        catalog = await SqliteCatalog.open_existing(root, location, clock=FakeClock())
        assert catalog is not None
        async with catalog:
            assert await catalog.blob(A) == blob
            await catalog.add_snapshot(
                SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset())
            )
        assert user_version(location / CATALOG_FILE) == 2


@pytest.mark.anyio
async def test_an_open_of_the_existing_catalog_refuses_a_link(tmp_path: Path) -> None:
    """A link at `catalog.sqlite` is refused, as `open` refuses it."""
    target = tmp_path / "target"
    target.write_bytes(b"precious")
    with store(tmp_path) as (root, location):
        (location / CATALOG_FILE).symlink_to(target)
        with raises_exactly(
            StoreUnusableError,
            "the store's catalog.sqlite is a link, which the store never follows",
        ):
            await SqliteCatalog.open_existing(root, location, clock=FakeClock())
    assert target.read_bytes() == b"precious"


# Record sets.


@pytest.mark.anyio
async def test_a_record_set_added_is_read_back(tmp_path: Path) -> None:
    """A row is read back by its digest, and no other digest finds it."""
    async with opened(tmp_path) as (catalog, path):
        _, port = as_ports(catalog)
        assert await port.record_set(FIRST.digest) is None
        await port.add_record_set(FIRST)
        await port.add_record_set(SECOND)
        assert await port.record_set(FIRST.digest) == FIRST
        assert await port.record_set(SECOND.digest) == SECOND
        assert await port.record_set(A) is None
        assert read(path, "SELECT * FROM record_sets") == sorted(
            [values(FIRST), values(SECOND)]
        )


@pytest.mark.anyio
async def test_a_record_set_keeps_the_name_it_was_added_with(tmp_path: Path) -> None:
    """Two record sets that share a table share a row, under the first name."""
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_record_set(FIRST)
        await catalog.add_record_set(replace(FIRST, name="other.entries"))
        assert await catalog.record_set(FIRST.digest) == FIRST
        assert read(path, "SELECT name FROM record_sets") == [("pdb.entries",)]


@pytest.mark.anyio
async def test_a_record_set_row_whose_count_differs_is_replaced(tmp_path: Path) -> None:
    """A row that a verified table contradicts gives way to the table's facts."""
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_record_set(replace(FIRST, records=99, name="old.name"))
        await catalog.add_record_set(FIRST)
        assert await catalog.record_set(FIRST.digest) == FIRST
        assert read(path, "SELECT records, name FROM record_sets") == [
            (7, "pdb.entries")
        ]


DAMAGED_RECORD_SETS = {
    "digest-of-other-digests": (FIRST.digest, "pdb.entries", 7, D, C, B),
    "negative-count": (FIRST.digest, "pdb.entries", -1, A, C, B),
    "count-as-text": (FIRST.digest, "pdb.entries", "7", A, C, B),
    "count-too-large": (FIRST.digest, "pdb.entries", MAX_INTEGER + 1, A, C, B),
    "name-without-dot": (FIRST.digest, "entries", 7, A, C, B),
    "name-as-bytes": (FIRST.digest, b"pdb.entries", 7, A, C, B),
    "malformed-root": (FIRST.digest, "pdb.entries", 7, "sha256:x", C, B),
    "malformed-license-root": (FIRST.digest, "pdb.entries", 7, A, None, B),
    "malformed-schema": (FIRST.digest, "pdb.entries", 7, A, C, B.upper()),
}
"""Rows under the first record set's digest, each damaged in one column."""


@pytest.mark.anyio
@pytest.mark.parametrize(
    "row", DAMAGED_RECORD_SETS.values(), ids=list(DAMAGED_RECORD_SETS)
)
async def test_a_damaged_record_set_row_is_ignored_and_replaced(
    tmp_path: Path, row: tuple[object, ...]
) -> None:
    """A row that breaks a rule reads as absent, until the next add replaces it."""
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            writer.execute("INSERT INTO record_sets VALUES (?, ?, ?, ?, ?, ?)", row)
        assert await catalog.record_set(FIRST.digest) is None
        await catalog.add_record_set(FIRST)
        assert await catalog.record_set(FIRST.digest) == FIRST
        assert read(path, "SELECT * FROM record_sets") == [values(FIRST)]


# Snapshots.


@pytest.mark.anyio
async def test_a_snapshot_added_is_read_back(tmp_path: Path) -> None:
    """A snapshot's rows come back with its record sets, an empty one too."""
    one = SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({A, B}))
    empty = SnapshotRow(snapshot_id=OTHER_SNAPSHOT, record_sets=frozenset())
    async with opened(tmp_path) as (catalog, path):
        _, port = as_ports(catalog)
        assert await port.snapshot(SNAPSHOT) is None
        await port.add_snapshot(one)
        await port.add_snapshot(empty)
        assert await port.snapshot(SNAPSHOT) == one
        assert await port.snapshot(OTHER_SNAPSHOT) == empty
        assert read(path, "SELECT * FROM snapshot_record_sets") == [
            (SNAPSHOT, A),
            (SNAPSHOT, B),
        ]
        # A snapshot's record sets need no row of their own.
        assert await port.record_set(A) is None


def rowid(path: Path, snapshot_id: str) -> object:
    """Read a snapshot row's `rowid`, which a replacement changes.

    Args:
        path: The catalog's file.
        snapshot_id: The snapshot's ID.

    Returns:
        The `rowid`.
    """
    rows = read(path, "SELECT snapshot_id, rowid FROM snapshots")
    (found,) = [value for key, value in rows if key == snapshot_id]
    return found


@pytest.mark.anyio
async def test_a_snapshot_added_again_keeps_its_rows(tmp_path: Path) -> None:
    """Rows that equal the snapshot's are left in place, not written again."""
    one = SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({A}))
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_snapshot(SnapshotRow(snapshot_id=C, record_sets=frozenset()))
        await catalog.add_snapshot(one)
        before = rowid(path, SNAPSHOT)
        await catalog.add_snapshot(SnapshotRow(snapshot_id=D, record_sets=frozenset()))
        await catalog.add_snapshot(one)
        assert rowid(path, SNAPSHOT) == before
        assert await catalog.snapshot(SNAPSHOT) == one


@pytest.mark.anyio
async def test_a_snapshot_whose_rows_name_other_record_sets_is_replaced(
    tmp_path: Path,
) -> None:
    """Rows that disagree with the lock in place give way to the lock's."""
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_snapshot(
            SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({A, B}))
        )
        replacing = SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({C}))
        await catalog.add_snapshot(replacing)
        assert await catalog.snapshot(SNAPSHOT) == replacing
        assert read(path, "SELECT * FROM snapshot_record_sets") == [(SNAPSHOT, C)]


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["malformed-pair", "pair-without-snapshot"])
async def test_a_damaged_snapshot_is_ignored_and_replaced(
    tmp_path: Path, damage: str
) -> None:
    """A malformed pair, or pairs with no snapshot row, read as no snapshot."""
    one = SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({A}))
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            if damage == "malformed-pair":
                writer.execute("INSERT INTO snapshots VALUES (?)", (SNAPSHOT,))
                writer.execute(
                    "INSERT INTO snapshot_record_sets VALUES (?, ?)",
                    (SNAPSHOT, "sha256:" + "Z" * 64),
                )
            writer.execute(
                "INSERT INTO snapshot_record_sets VALUES (?, ?)", (SNAPSHOT, B)
            )
        assert await catalog.snapshot(SNAPSHOT) is None
        await catalog.add_snapshot(one)
        assert await catalog.snapshot(SNAPSHOT) == one
        assert read(path, "SELECT * FROM snapshot_record_sets") == [(SNAPSHOT, A)]
        assert read(path, "SELECT * FROM snapshots") == [(SNAPSHOT,)]


# The constraints of version 2, which run with the hardening on.


@pytest.fixture
def constrained() -> Iterator[sqlite3.Connection]:
    """Make every version of the schema in memory, with the catalog's hardening.

    Yields:
        The connection, closed afterward.
    """
    with closing(sqlite3.connect(":memory:", autocommit=True)) as connection:
        for name, value in HARDENING:
            connection.setconfig(getattr(sqlite3, name), value)
        for step in HISTORY:
            for statement in step:
                connection.execute(statement)
        yield connection


GOOD = values(FIRST)
SOURCE_32 = "s" * 32
SHORT_64 = "n" * 64

REFUSED_NAMES = [
    "",
    "pdb",
    "pdb.",
    ".entries",
    "Pdb.entries",
    "pdb.Entries",
    "1pdb.entries",
    "_pdb.entries",
    "pdb.1entries",
    "pdb._entries",
    "pdb.entries.more",
    "pdb..entries",
    "pdb-x.entries",
    "pdb.entries ",
    SOURCE_32 + "s.entries",
    "pdb." + SHORT_64 + "n",
]
"""Names that break the grammar of a record-set name."""

ACCEPTED_NAMES = [
    "p.e",
    "pdb.entries",
    "a_1.b_2",
    SOURCE_32 + ".entries",
    "pdb." + SHORT_64,
    SOURCE_32 + "." + SHORT_64,
]
"""Names that keep it, at its shortest and its longest."""


def test_the_names_agree_with_the_grammar_of_a_record_set_name() -> None:
    """The constraint's names are exactly those that the core's grammar takes."""
    for name in REFUSED_NAMES:
        assert RECORD_SET_NAME.fullmatch(name) is None
    for name in ACCEPTED_NAMES:
        assert RECORD_SET_NAME.fullmatch(name) is not None


@pytest.mark.parametrize(
    ("table", "row"),
    [
        *[("record_sets", (A, name, *GOOD[2:])) for name in REFUSED_NAMES],
        ("record_sets", (A, None, *GOOD[2:])),
        ("record_sets", (A, "pdb.entries", -1, *GOOD[3:])),
        ("record_sets", (A, "pdb.entries", MAX_INTEGER + 1, *GOOD[3:])),
        ("record_sets", (A, "pdb.entries", "7", *GOOD[3:])),
        ("record_sets", (A, "pdb.entries", 7.0, *GOOD[3:])),
        ("record_sets", (A, "pdb.entries", None, *GOOD[3:])),
        ("record_sets", ("sha256:" + "A" * 64, *GOOD[1:])),
        ("record_sets", (None, *GOOD[1:])),
        ("record_sets", (*GOOD[:3], "sha256:" + "a" * 63, *GOOD[4:])),
        ("record_sets", (*GOOD[:4], "sha512:" + "c" * 64, GOOD[5])),
        ("record_sets", (*GOOD[:5], B.encode())),
        ("snapshots", ("sha256:" + "5" * 63 + "g",)),
        ("snapshots", (None,)),
        ("snapshot_record_sets", (SNAPSHOT, "sha256:")),
        ("snapshot_record_sets", (SNAPSHOT.encode(), A)),
        ("snapshot_record_sets", (SNAPSHOT, None)),
    ],
)
def test_a_row_that_breaks_a_rule_is_refused(
    constrained: sqlite3.Connection, table: str, row: tuple[object, ...]
) -> None:
    """Each new column's constraint refuses a value of the wrong type or form."""
    places = ", ".join("?" * len(row))
    with pytest.raises(sqlite3.IntegrityError):
        constrained.execute(f"INSERT INTO {table} VALUES ({places})", row)  # noqa: S608 - the table is one of the test's literals


def test_rows_that_keep_the_rules_are_accepted(constrained: sqlite3.Connection) -> None:
    """Every accepted name, and counts from 0 to 2**53 - 1."""
    for index, name in enumerate(ACCEPTED_NAMES):
        digest = "sha256:" + f"{index:064x}"
        constrained.execute(
            "INSERT INTO record_sets VALUES (?, ?, ?, ?, ?, ?)",
            (digest, name, *GOOD[2:]),
        )
    constrained.execute(
        "INSERT INTO record_sets VALUES (?, ?, ?, ?, ?, ?)",
        (C, "pdb.entries", 0, *GOOD[3:]),
    )
    constrained.execute(
        "INSERT INTO record_sets VALUES (?, ?, ?, ?, ?, ?)",
        (D, "pdb.entries", MAX_INTEGER, *GOOD[3:]),
    )
    constrained.execute("INSERT INTO snapshots VALUES (?)", (SNAPSHOT,))
    constrained.execute("INSERT INTO snapshot_record_sets VALUES (?, ?)", (SNAPSHOT, A))
    count = constrained.execute("SELECT count(*) FROM record_sets").fetchone()
    assert count == (len(ACCEPTED_NAMES) + 2,)


# The rebuild's rows.


async def build(root: StoreRoot, location: Path) -> SqliteCatalog:
    """Build a rebuild's new catalog with a seeded source.

    Args:
        root: The store's root.
        location: Its location.

    Returns:
        The new catalog.
    """
    return await SqliteCatalog.build(
        root,
        location,
        clock=FakeClock(),
        source=random.Random(SEED),  # noqa: S311 - a seeded source, for names a test can foresee
    )


@pytest.mark.anyio
async def test_a_new_catalog_takes_the_rebuilds_rows_of_record_sets_and_snapshots(
    tmp_path: Path,
) -> None:
    """The rows come back once the new catalog takes the catalog's place."""
    one = SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset({FIRST.digest, A}))
    empty = SnapshotRow(snapshot_id=OTHER_SNAPSHOT, record_sets=frozenset())
    with store(tmp_path) as (root, location):
        new = await build(root, location)
        await new.add_rebuilt_record_sets([FIRST, SECOND])
        await new.add_rebuilt_record_sets([replace(FIRST, name="other.name")])
        await new.add_rebuilt_snapshots([one, empty])
        await new.add_rebuilt_snapshots([one])
        await new.finish()
        (location / new.path).replace(location / CATALOG_FILE)
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as rebuilt:
            assert await rebuilt.record_set(FIRST.digest) == FIRST
            assert await rebuilt.record_set(SECOND.digest) == SECOND
            assert await rebuilt.snapshot(SNAPSHOT) == one
            assert await rebuilt.snapshot(OTHER_SNAPSHOT) == empty


@pytest.mark.anyio
async def test_the_stores_catalog_takes_no_rebuilt_row(tmp_path: Path) -> None:
    """Only a rebuild's new catalog takes a rebuild's rows of either kind."""
    async with opened(tmp_path) as (catalog, path):
        with raises_exactly(
            InternalError,
            "only a rebuild's new catalog takes a rebuild's record-set rows",
        ):
            await catalog.add_rebuilt_record_sets([FIRST])
        with raises_exactly(
            InternalError,
            "only a rebuild's new catalog takes a rebuild's snapshot rows",
        ):
            await catalog.add_rebuilt_snapshots(
                [SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset())]
            )
        for name in NEW_TABLES:
            assert read(path, f"SELECT * FROM {name}") == []  # noqa: S608 - the name is one of the test's literals


# Misuse by provsnap's own code.


INCONSISTENT = replace(FIRST, digest=D)
"""A record whose digest is not the digest of its three digests."""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "argument", "message"),
    [
        (
            "record_set",
            "sha256:" + "A" * 64,
            "a record set's digest must be a digest string",
        ),
        ("record_set", "../etc", "a record set's digest must be a digest string"),
        ("snapshot", SNAPSHOT.upper(), "a snapshot ID must be a digest string"),
        (
            "add_record_set",
            untyped(values(FIRST)),
            "a record set's row is a TableRecord",
        ),
        (
            "add_record_set",
            INCONSISTENT,
            "a record set's digest is not the digest of its three digests",
        ),
        ("add_snapshot", untyped((SNAPSHOT, ())), "a snapshot's row is a SnapshotRow"),
    ],
)
async def test_a_malformed_argument_is_misuse(
    tmp_path: Path, method: str, argument: object, message: str
) -> None:
    """Each argument is checked before any statement runs."""
    async with opened(tmp_path) as (catalog, path):
        with raises_exactly(InternalError, message):
            await getattr(catalog, method)(argument)
        for name in NEW_TABLES:
            assert read(path, f"SELECT * FROM {name}") == []  # noqa: S608 - the name is one of the test's literals


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "rows", "message"),
    [
        (
            "add_rebuilt_record_sets",
            [FIRST, untyped(values(SECOND))],
            "a record set's row is a TableRecord",
        ),
        (
            "add_rebuilt_record_sets",
            [FIRST, INCONSISTENT],
            "a record set's digest is not the digest of its three digests",
        ),
        (
            "add_rebuilt_snapshots",
            [SnapshotRow(snapshot_id=SNAPSHOT, record_sets=frozenset()), untyped(C)],
            "a snapshot's row is a SnapshotRow",
        ),
    ],
)
async def test_a_malformed_rebuilt_row_is_misuse(
    tmp_path: Path, method: str, rows: list[object], message: str
) -> None:
    """Every rebuilt row is checked before any is written."""
    with store(tmp_path) as (root, location):
        new = await build(root, location)
        try:
            with raises_exactly(InternalError, message):
                await getattr(new, method)(rows)
            assert await new.record_set(FIRST.digest) is None
            assert await new.snapshot(SNAPSHOT) is None
        finally:
            await new.discard()

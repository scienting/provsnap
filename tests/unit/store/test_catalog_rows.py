# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the catalog's rows, through the `Catalog` port.

Each test opens a catalog in a fresh store on a temporary directory. A row
that the store would never write is planted through a second connection
that turns SQLite's `CHECK` constraints off, as a damaged or crafted file
could hold it.
"""

import os
import sqlite3
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from provsnap._core.errors import InternalError
from provsnap._ports import (
    BlobRecord,
    Catalog,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
)
from provsnap._store.catalog import HARDENING, SCHEMA, SqliteCatalog
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import CatalogUnusableError

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
C = "sha256:" + "c" * 64
D = "sha256:" + "d" * 64
KEY = "sha256:" + "1" * 64
OTHER_KEY = "sha256:" + "2" * 64
FINAL = "sha256:" + "3" * 64
FIRST = "partial-" + "0" * 32
SECOND = "partial-" + "f" * 32
CATALOG_FILE = "catalog.sqlite"
WHEN = datetime(2026, 12, 3, 10, 15, 0, 123456, tzinfo=UTC)


def blob(raw: str, size: int = 5, content: str = D) -> BlobRecord:
    """Make a blob's record.

    Args:
        raw: Its raw digest.
        size: Its size.
        content: Its content digest.

    Returns:
        The record.
    """
    return BlobRecord(raw_sha256=raw, size=size, content_sha256=content)


def partial(
    name: str = FIRST,
    *,
    key: str = KEY,
    etag: str | None = '"v1"',
    created: datetime = WHEN,
) -> PartialRow:
    """Make a partial's row.

    Args:
        name: The partial's name.
        key: Its request key.
        etag: Its ETag.
        created: When it was made.

    Returns:
        The row.
    """
    return PartialRow(
        name=name,
        request_key=key,
        length=1000,
        etag=etag,
        last_modified="Wed, 02 Dec 2026 10:00:00 GMT",
        final_url_key=FINAL,
        created=created,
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


def as_port(catalog: SqliteCatalog) -> Catalog:
    """Use the catalog as the port, which the type checker checks.

    Args:
        catalog: The catalog.

    Returns:
        The same catalog, as a `Catalog`.
    """
    return catalog


# Blobs.


@pytest.mark.anyio
async def test_a_blob_added_is_read_back_by_either_digest(tmp_path: Path) -> None:
    """A blob's row, by its raw digest and by its content digest."""
    async with opened(tmp_path) as (catalog, _):
        port = as_port(catalog)
        assert await port.blob(A) is None
        assert await port.blobs_with_content(D) == ()
        await port.add_blob(blob(A), ContentEncoding.IDENTITY)
        assert await port.blob(A) == blob(A)
        assert await port.blobs_with_content(D) == (blob(A),)
        assert await port.encodings(A) == {ContentEncoding.IDENTITY}


@pytest.mark.anyio
async def test_blobs_that_share_their_content_are_sorted_by_raw_digest(
    tmp_path: Path,
) -> None:
    """Several blobs of one content come back in the order of their raw digests."""
    async with opened(tmp_path) as (catalog, _):
        for raw in (C, A, B):
            await catalog.add_blob(blob(raw), ContentEncoding.GZIP)
        await catalog.add_blob(blob(KEY, content=FINAL), ContentEncoding.GZIP)
        assert await catalog.blobs_with_content(D) == (blob(A), blob(B), blob(C))


def rowid(path: Path, raw: str) -> int:
    """Read the row number that SQLite gave a blob's row.

    Args:
        path: The catalog's file.
        raw: The blob's raw digest.

    Returns:
        The row's number, which a replaced row does not keep.
    """
    with closing(sqlite3.connect(path, autocommit=True, timeout=0)) as reader:
        (number,) = reader.execute(
            "SELECT rowid FROM blobs WHERE raw_sha256 = ?", (raw,)
        ).fetchone()
    assert isinstance(number, int)
    return number


@pytest.mark.anyio
async def test_adding_an_equal_blob_again_keeps_its_row_and_adds_its_encoding(
    tmp_path: Path,
) -> None:
    """The insert that meets an equal row does nothing; each encoding is kept once.

    The row is added before another, so a row deleted and inserted again
    would take a new number, which SQLite gives as one more than the largest.
    """
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_blob(blob(A), ContentEncoding.GZIP)
        await catalog.add_blob(blob(B), ContentEncoding.GZIP)
        first = rowid(path, A)
        assert first < rowid(path, B)
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY)
        await catalog.add_blob(blob(A), ContentEncoding.GZIP)
        assert rowid(path, A) == first
        assert await catalog.blob(A) == blob(A)
        assert await catalog.encodings(A) == {
            ContentEncoding.GZIP,
            ContentEncoding.IDENTITY,
        }
        assert await catalog.encodings(C) == frozenset()


@pytest.mark.anyio
async def test_a_blob_row_whose_size_differs_is_replaced_by_the_verified_facts(
    tmp_path: Path,
) -> None:
    """A row that disagrees with the file just verified gives way, in one transaction.

    The blob's encodings and its revalidation row stay, since they describe
    the same blob, named by the same digest.
    """
    revalidation = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
    async with opened(tmp_path) as (catalog, _):
        await catalog.add_blob(blob(A), ContentEncoding.GZIP, revalidation=revalidation)
        await catalog.add_blob(blob(A, size=9), ContentEncoding.IDENTITY)
        assert await catalog.blob(A) == blob(A, size=9)
        assert await catalog.blobs_with_content(D) == (blob(A, size=9),)
        assert await catalog.encodings(A) == {
            ContentEncoding.GZIP,
            ContentEncoding.IDENTITY,
        }
        assert await catalog.revalidation(KEY) == revalidation


@pytest.mark.anyio
async def test_a_blob_row_whose_content_digest_alone_differs_is_replaced(
    tmp_path: Path,
) -> None:
    """A row of the right size but another content digest gives way too."""
    async with opened(tmp_path) as (catalog, _):
        await catalog.add_blob(blob(A), ContentEncoding.GZIP)
        await catalog.add_blob(blob(A, content=C), ContentEncoding.GZIP)
        assert await catalog.blob(A) == blob(A, content=C)
        assert await catalog.blobs_with_content(D) == ()
        assert await catalog.blobs_with_content(C) == (blob(A, content=C),)


@pytest.mark.anyio
async def test_adding_a_blob_keeps_its_revalidation_and_drops_its_partial(
    tmp_path: Path,
) -> None:
    """One transaction adds the row and the revalidation, and drops the partial."""
    async with opened(tmp_path) as (catalog, _):
        await catalog.put_partial(partial())
        assert await catalog.partials(KEY) == (partial(),)
        revalidation = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
        await catalog.add_blob(
            blob(A), ContentEncoding.IDENTITY, revalidation=revalidation, partial=FIRST
        )
        assert await catalog.partials(KEY) == ()
        assert await catalog.revalidation(KEY) == revalidation


@pytest.mark.anyio
async def test_a_newer_revalidation_replaces_the_older_one_of_its_request(
    tmp_path: Path,
) -> None:
    """A request keeps one revalidation row, the latest."""
    async with opened(tmp_path) as (catalog, _):
        older = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
        newer = RevalidationRow(request_key=KEY, raw_sha256=B, etag='"v2"')
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY, revalidation=older)
        await catalog.add_blob(blob(B), ContentEncoding.IDENTITY, revalidation=newer)
        assert await catalog.revalidation(KEY) == newer
        assert await catalog.revalidation(OTHER_KEY) is None


@pytest.mark.anyio
async def test_dropping_a_blobs_revalidations_leaves_the_rest(tmp_path: Path) -> None:
    """A failed read drops the rows of its blob alone."""
    async with opened(tmp_path) as (catalog, _):
        first = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
        second = RevalidationRow(request_key=OTHER_KEY, raw_sha256=B, etag='"v2"')
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY, revalidation=first)
        await catalog.add_blob(blob(B), ContentEncoding.IDENTITY, revalidation=second)
        await catalog.drop_revalidations(A)
        assert await catalog.revalidation(KEY) is None
        assert await catalog.revalidation(OTHER_KEY) == second
        assert await catalog.blob(A) == blob(A)


@pytest.mark.anyio
async def test_removing_a_blob_removes_every_row_about_it(tmp_path: Path) -> None:
    """Its row, its encodings, and its revalidation rows go; another blob's stay."""
    async with opened(tmp_path) as (catalog, _):
        first = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
        second = RevalidationRow(request_key=OTHER_KEY, raw_sha256=B, etag='"v2"')
        await catalog.add_blob(blob(A), ContentEncoding.GZIP, revalidation=first)
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY)
        await catalog.add_blob(blob(B), ContentEncoding.GZIP, revalidation=second)
        await catalog.remove_blob(A)
        assert await catalog.blob(A) is None
        assert await catalog.encodings(A) == frozenset()
        assert await catalog.revalidation(KEY) is None
        assert await catalog.blob(B) == blob(B)
        assert await catalog.encodings(B) == {ContentEncoding.GZIP}
        assert await catalog.revalidation(OTHER_KEY) == second
        await catalog.remove_blob(A)


# Partials.


@pytest.mark.anyio
async def test_a_partials_row_is_read_back_whole(tmp_path: Path) -> None:
    """Every field returns, its time in UTC as the same instant."""
    eastern = datetime(
        2026, 12, 3, 5, 15, 0, 123456, tzinfo=timezone(timedelta(hours=-5))
    )
    async with opened(tmp_path) as (catalog, _):
        await catalog.put_partial(partial(created=eastern))
        await catalog.put_partial(partial(SECOND, etag=None))
        (first, second) = await catalog.partials(KEY)
        assert first == partial()
        assert first.created.utcoffset() == timedelta(0)
        assert second == partial(SECOND, etag=None)


@pytest.mark.anyio
async def test_partials_are_kept_by_request_and_sorted_by_name(tmp_path: Path) -> None:
    """Each request's partials come back alone, in the order of their names."""
    async with opened(tmp_path) as (catalog, _):
        await catalog.put_partial(partial(SECOND))
        await catalog.put_partial(partial(FIRST))
        await catalog.put_partial(partial("partial-" + "7" * 32, key=OTHER_KEY))
        assert [row.name for row in await catalog.partials(KEY)] == [FIRST, SECOND]
        assert [row.name for row in await catalog.partials(OTHER_KEY)] == [
            "partial-" + "7" * 32
        ]


@pytest.mark.anyio
async def test_a_partials_row_is_replaced_by_its_name_and_removed(
    tmp_path: Path,
) -> None:
    """Writing a partial's row again replaces it; removing it twice is fine."""
    async with opened(tmp_path) as (catalog, _):
        await catalog.put_partial(partial())
        restarted = partial(etag='"v2"', created=WHEN + timedelta(hours=1))
        await catalog.put_partial(restarted)
        assert await catalog.partials(KEY) == (restarted,)
        await catalog.remove_partial(FIRST)
        await catalog.remove_partial(FIRST)
        assert await catalog.partials(KEY) == ()


@pytest.mark.anyio
async def test_a_partial_made_before_the_epoch_is_kept(tmp_path: Path) -> None:
    """A time before 1970 is a negative count, read back as the same time."""
    early = datetime(1969, 7, 20, 20, 17, 40, tzinfo=UTC)
    async with opened(tmp_path) as (catalog, _):
        await catalog.put_partial(partial(created=early))
        assert await catalog.partials(KEY) == (partial(created=early),)


# Damaged rows: ignored when read, and replaced by the next write of their key.


@pytest.mark.anyio
async def test_a_damaged_blob_row_is_ignored_and_replaced(tmp_path: Path) -> None:
    """A blob row that breaks its rules is absent, until a new row replaces it."""
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (A, -1, D))
            writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (B, 5, "sha256:XYZ"))
            writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (C, "5", D))
        assert await catalog.blob(A) is None
        assert await catalog.blob(B) is None
        assert await catalog.blob(C) is None
        assert await catalog.blobs_with_content(D) == ()
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY)
        await catalog.add_blob(blob(C), ContentEncoding.IDENTITY)
        assert await catalog.blob(A) == blob(A)
        assert await catalog.blobs_with_content(D) == (blob(A), blob(C))


@pytest.mark.anyio
async def test_a_blob_row_with_a_malformed_digest_is_ignored(tmp_path: Path) -> None:
    """A row whose digest breaks the grammar is never returned by content."""
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?, ?)", ("sha256:" + "A" * 64, 5, D)
            )
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?, ?)", ("../" + "a" * 68, 5, D)
            )
            writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (B.encode(), 5, D))
        await catalog.add_blob(blob(C), ContentEncoding.IDENTITY)
        assert await catalog.blobs_with_content(D) == (blob(C),)
        assert await catalog.blob(B) is None


@pytest.mark.anyio
async def test_a_damaged_encoding_is_ignored(tmp_path: Path) -> None:
    """An encoding outside the closed list is not returned."""
    async with opened(tmp_path) as (catalog, path):
        await catalog.add_blob(blob(A), ContentEncoding.GZIP)
        with planter(path) as writer:
            writer.execute("INSERT INTO encodings VALUES (?, ?)", (A, "brotli"))
        assert await catalog.encodings(A) == {ContentEncoding.GZIP}


@pytest.mark.anyio
async def test_a_damaged_partial_row_is_ignored_and_replaced(tmp_path: Path) -> None:
    """A partial row that breaks its rules is absent until its name is written."""
    insert = (
        "INSERT INTO partials"
        " (name, request_key, length, etag, last_modified, final_url_key, created)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            writer.execute(
                insert,
                (FIRST, KEY, -1, None, None, FINAL, 0),
            )
            writer.execute(
                insert,
                (SECOND, KEY, 10, None, None, FINAL, 1 << 62),
            )
            writer.execute(
                insert,
                ("partial-" + "Z" * 32, KEY, 10, None, None, FINAL, 0),
            )
            writer.execute(
                insert,
                ("partial-" + "9" * 32, KEY, 10, 7, None, FINAL, 0),
            )
        assert await catalog.partials(KEY) == ()
        await catalog.put_partial(partial())
        assert await catalog.partials(KEY) == (partial(),)


@pytest.mark.anyio
async def test_a_partial_whose_time_cannot_be_counted_is_ignored_and_reopens(
    tmp_path: Path,
) -> None:
    """A time beyond what a date can hold passes the constraint but not the read.

    The catalog still opens, since `quick_check` finds no broken rule.
    """
    with store(tmp_path) as (root, location):
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as catalog:
            await catalog.put_partial(partial())
            with closing(
                sqlite3.connect(location / CATALOG_FILE, autocommit=True)
            ) as writer:
                writer.execute("UPDATE partials SET created = ?", (1 << 62,))
            assert await catalog.partials(KEY) == ()
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as catalog:
            assert await catalog.partials(KEY) == ()


@pytest.mark.anyio
async def test_a_damaged_revalidation_row_is_ignored(tmp_path: Path) -> None:
    """A revalidation row that breaks its rules is absent."""
    async with opened(tmp_path) as (catalog, path):
        with planter(path) as writer:
            writer.execute("INSERT INTO revalidations VALUES (?, ?, ?)", (KEY, A, None))
            writer.execute(
                "INSERT INTO revalidations VALUES (?, ?, ?)",
                (OTHER_KEY, "sha256:", '"x"'),
            )
        assert await catalog.revalidation(KEY) is None
        assert await catalog.revalidation(OTHER_KEY) is None


# The constraints, which run with the hardening on.


@pytest.fixture
def constrained() -> Iterator[sqlite3.Connection]:
    """Make the schema in memory, on a connection with the catalog's hardening.

    Yields:
        The connection, closed afterward.
    """
    with closing(sqlite3.connect(":memory:", autocommit=True)) as connection:
        for name, value in HARDENING:
            connection.setconfig(getattr(sqlite3, name), value)
        for statement in SCHEMA:
            connection.execute(statement)
        yield connection


_GOOD_BLOB = (A, 5, D)
_GOOD_PARTIAL = (FIRST, KEY, 10, '"v1"', None, FINAL, 0)


@pytest.mark.parametrize(
    ("table", "row"),
    [
        ("blobs", ("sha256:" + "A" * 64, 5, D)),
        ("blobs", ("sha256:" + "a" * 63 + "g", 5, D)),
        ("blobs", ("sha256:" + "a" * 63, 5, D)),
        ("blobs", ("sha512:" + "a" * 64, 5, D)),
        ("blobs", (None, 5, D)),
        ("blobs", (A.encode(), 5, D)),
        ("blobs", (A, "5", D)),
        ("blobs", (A, 5.0, D)),
        ("blobs", (A, -1, D)),
        ("blobs", (A, None, D)),
        ("blobs", (A, 5, "sha256:" + "d" * 65)),
        ("encodings", (A, "br")),
        ("encodings", (A, None)),
        ("encodings", ("sha256:", "gzip")),
        ("partials", ("partial-" + "0" * 31, KEY, 10, None, None, FINAL, 0)),
        ("partials", ("put-" + "0" * 36, KEY, 10, None, None, FINAL, 0)),
        ("partials", ("partial-" + "G" * 32, KEY, 10, None, None, FINAL, 0)),
        ("partials", (FIRST, "sha256:x", 10, None, None, FINAL, 0)),
        ("partials", (FIRST, KEY, "10", None, None, FINAL, 0)),
        ("partials", (FIRST, KEY, -10, None, None, FINAL, 0)),
        ("partials", (FIRST, KEY, 10, 5, None, FINAL, 0)),
        ("partials", (FIRST, KEY, 10, None, b"x", FINAL, 0)),
        ("partials", (FIRST, KEY, 10, None, None, None, 0)),
        ("partials", (FIRST, KEY, 10, None, None, FINAL, "0")),
        ("partials", (FIRST, KEY, 10, None, None, FINAL, 0.0)),
        ("revalidations", (KEY, A, None)),
        ("revalidations", (KEY, "sha256:" + "a" * 64 + " ", '"x"')),
        ("revalidations", (KEY.upper(), A, '"x"')),
    ],
)
def test_a_row_that_breaks_a_rule_is_refused(
    constrained: sqlite3.Connection, table: str, row: tuple[object, ...]
) -> None:
    """Each column's constraint refuses a value of the wrong type or form.

    The columns have no declared type, so `'5'` and `5.0` reach the check as
    they are, and are refused where an integer is due.
    """
    places = ", ".join("?" * len(row))
    with pytest.raises(sqlite3.IntegrityError):
        constrained.execute(f"INSERT INTO {table} VALUES ({places})", row)  # noqa: S608 - the table is one of the test's literals


def test_rows_that_keep_the_rules_are_accepted(constrained: sqlite3.Connection) -> None:
    """A row of each table, with each nullable column empty or set."""
    constrained.execute("INSERT INTO blobs VALUES (?, ?, ?)", _GOOD_BLOB)
    constrained.execute("INSERT INTO blobs VALUES (?, ?, ?)", (B, 0, D))
    constrained.execute("INSERT INTO encodings VALUES (?, ?)", (A, "gzip"))
    constrained.execute("INSERT INTO encodings VALUES (?, ?)", (A, "identity"))
    constrained.execute(
        "INSERT INTO partials VALUES (?, ?, ?, ?, ?, ?, ?)", _GOOD_PARTIAL
    )
    constrained.execute(
        "INSERT INTO partials VALUES (?, ?, ?, ?, ?, ?, ?)",
        (SECOND, KEY, 0, None, "x", FINAL, -5),
    )
    constrained.execute("INSERT INTO revalidations VALUES (?, ?, ?)", (KEY, A, ""))
    assert constrained.execute("SELECT count(*) FROM partials").fetchone() == (2,)


@pytest.mark.anyio
async def test_a_row_that_a_constraint_refuses_is_a_defect(tmp_path: Path) -> None:
    """A record that skipped its own checks meets the constraint: an `InternalError`.

    The insert that does nothing on its key still refuses a row that breaks
    a rule, and the transaction leaves nothing behind.
    """
    bad = object.__new__(BlobRecord)
    object.__setattr__(bad, "raw_sha256", A)
    object.__setattr__(bad, "size", -1)
    object.__setattr__(bad, "content_sha256", D)
    async with opened(tmp_path) as (catalog, _):
        with raises_exactly(
            InternalError,
            "the store's catalog.sqlite refused a row that provsnap built, which"
            " breaks a rule of its table (SQLITE_CONSTRAINT_CHECK)",
        ):
            await catalog.add_blob(bad, ContentEncoding.GZIP)
        assert await catalog.encodings(A) == frozenset()
        await catalog.add_blob(blob(A), ContentEncoding.IDENTITY)
        assert await catalog.encodings(A) == {ContentEncoding.IDENTITY}


@pytest.mark.anyio
async def test_a_refused_row_carries_no_sqlite_exception(tmp_path: Path) -> None:
    """No SQLite exception crosses the port, as a cause or as a context."""
    bad = object.__new__(BlobRecord)
    object.__setattr__(bad, "raw_sha256", A)
    object.__setattr__(bad, "size", 5)
    object.__setattr__(bad, "content_sha256", "sha256:")
    seen: list[InternalError] = []
    async with opened(tmp_path) as (catalog, _):
        try:
            await catalog.add_blob(bad, ContentEncoding.GZIP)
        except InternalError as raised:
            seen.append(raised)
    (failure,) = seen
    assert failure.__cause__ is None
    assert failure.__context__ is None
    with raises_exactly(
        InternalError,
        "the store's catalog.sqlite refused a row that provsnap built, which"
        " breaks a rule of its table (SQLITE_CONSTRAINT_CHECK)",
    ):
        raise failure


@pytest.mark.anyio
async def test_a_catalog_reopened_with_a_row_that_breaks_a_rule_is_refused(
    tmp_path: Path,
) -> None:
    """A planted row is ignored while the catalog is open, and fails the next open."""
    with store(tmp_path) as (root, location):
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as catalog:
            with planter(location / CATALOG_FILE) as writer:
                writer.execute("INSERT INTO blobs VALUES (?, ?, ?)", (A, -1, D))
            assert await catalog.blob(A) is None
        with raises_exactly(
            CatalogUnusableError,
            "the store's catalog.sqlite fails its integrity check (quick_check)",
        ):
            await SqliteCatalog.open(root, location, clock=FakeClock())


# Misuse by provsnap's own code.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "message"),
    [
        ("blob", "a blob's raw_sha256 must be a digest string"),
        ("blobs_with_content", "a blob's content_sha256 must be a digest string"),
        ("encodings", "a blob's raw_sha256 must be a digest string"),
        ("remove_blob", "a blob's raw_sha256 must be a digest string"),
        ("partials", "a request key must be a digest string"),
        ("revalidation", "a request key must be a digest string"),
        ("drop_revalidations", "a blob's raw_sha256 must be a digest string"),
        (
            "remove_partial",
            "a partial's name must be 'partial-' and 32 hexadecimal digits",
        ),
    ],
)
@pytest.mark.parametrize("value", ["sha256:" + "A" * 64, "../etc", "put-" + "0" * 32])
async def test_a_malformed_key_is_misuse(
    tmp_path: Path, method: str, message: str, value: str
) -> None:
    """A key that breaks its grammar never reaches SQLite."""
    async with opened(tmp_path) as (catalog, _):
        with raises_exactly(InternalError, message):
            await getattr(catalog, method)(value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            (untyped("blob"), ContentEncoding.GZIP, None, None),
            "a blob's record is a BlobRecord",
        ),
        (
            (blob(A), untyped("gzip"), None, None),
            "a blob's content encoding is a ContentEncoding",
        ),
        (
            (blob(A), ContentEncoding.GZIP, untyped((KEY, A, '"x"')), None),
            "a revalidation's row is a RevalidationRow",
        ),
        (
            (
                blob(A),
                ContentEncoding.GZIP,
                RevalidationRow(request_key=KEY, raw_sha256=B, etag="x"),
                None,
            ),
            "a revalidation's row names another blob than the one added",
        ),
        (
            (blob(A), ContentEncoding.GZIP, None, "put-" + "0" * 32),
            "a partial's name must be 'partial-' and 32 hexadecimal digits",
        ),
    ],
)
async def test_a_malformed_blob_to_add_is_misuse(
    tmp_path: Path,
    arguments: tuple[BlobRecord, ContentEncoding, RevalidationRow | None, str | None],
    message: str,
) -> None:
    """Each argument of `add_blob` is checked before any row is written."""
    record, encoding, revalidation, name = arguments
    async with opened(tmp_path) as (catalog, _):
        with raises_exactly(InternalError, message):
            await catalog.add_blob(
                record, encoding, revalidation=revalidation, partial=name
            )
        assert await catalog.blob(A) is None


@pytest.mark.anyio
async def test_a_malformed_partial_row_is_misuse(tmp_path: Path) -> None:
    """A partial's row must be a `PartialRow` named as a partial file."""
    async with opened(tmp_path) as (catalog, _):
        with raises_exactly(InternalError, "a partial's row is a PartialRow"):
            await catalog.put_partial(untyped("row"))
        with raises_exactly(
            InternalError,
            "a partial's name must be 'partial-' and 32 hexadecimal digits",
        ):
            await catalog.put_partial(partial("../" + "0" * 37))
        assert await catalog.partials(KEY) == ()


@pytest.mark.anyio
async def test_rebuilt_rows_and_the_rebuilds_ends_belong_to_a_new_catalog(
    tmp_path: Path,
) -> None:
    """The store's catalog takes no rebuilt row, and is not finished or discarded."""
    async with opened(tmp_path) as (catalog, path):
        with raises_exactly(
            InternalError, "only a rebuild's new catalog takes a rebuild's blob rows"
        ):
            await catalog.add_rebuilt_blobs([blob(A)])
        with raises_exactly(InternalError, "only a rebuild's new catalog is finished"):
            await catalog.finish()
        with raises_exactly(InternalError, "only a rebuild's new catalog is discarded"):
            await catalog.discard()
        assert await catalog.blob(A) is None
        assert catalog.path.as_posix() == CATALOG_FILE
        assert path.exists()


@pytest.mark.anyio
async def test_a_closed_catalog_refuses_every_call(tmp_path: Path) -> None:
    """A call after the close is misuse; closing again does nothing."""
    async with opened(tmp_path) as (catalog, _):
        await catalog.close()
        await catalog.close()
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.blob(A)
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.add_blob(blob(A), ContentEncoding.GZIP)

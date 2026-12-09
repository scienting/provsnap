# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the build of a rebuild's new catalog, `SqliteCatalog.build`.

The rebuild itself, which hashes every blob and swaps the new catalog in,
is the maintenance module's; these tests check the new catalog that it
builds: its name, its mode, its open, the rows it takes, and its two ends.
"""

import errno
import os
import random
import sqlite3
import stat
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath

import pytest
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from fakes.disk import Fail, Run, ScriptedDisk, Step
from provsnap._core.errors import InternalError
from provsnap._ports import BlobRecord, ContentEncoding, PartialRow, RevalidationRow
from provsnap._store.catalog import (
    BUSY_RETRY,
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
from provsnap._store.layout import NAME_DRAWS, TemporaryKind, temporary_name

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
D = "sha256:" + "d" * 64
KEY = "sha256:" + "1" * 64
SEED = 2026
CATALOG_FILE = "catalog.sqlite"
WAL = b"\x02\x02"


def blob(raw: str, size: int = 5) -> BlobRecord:
    """Make a blob's record.

    Args:
        raw: Its raw digest.
        size: Its size.

    Returns:
        The record.
    """
    return BlobRecord(raw_sha256=raw, size=size, content_sha256=D)


def names(count: int) -> list[str]:
    """Draw the names that the seeded source gives, in order.

    Args:
        count: How many.

    Returns:
        The names, as `catalog-` and 32 hexadecimal digits.
    """
    source = random.Random(SEED)  # noqa: S311 - a seeded source, for names the test can foresee
    return [temporary_name(TemporaryKind.CATALOG, source) for _ in range(count)]


def tmp_names(location: Path) -> list[str]:
    """List the names in a store's `tmp/`.

    Args:
        location: The store's root.

    Returns:
        The names, sorted.
    """
    return sorted(path.name for path in (location / "tmp").iterdir())


@contextmanager
def store(
    tmp_path: Path, *, shared: bool = False, disk: Disk | None = None
) -> Generator[tuple[StoreRoot, Path]]:
    """Open a store in a fresh directory, and close its root afterward.

    Args:
        tmp_path: The test's temporary directory.
        shared: Whether the store is declared shared.
        disk: The disk, or `None` for the system's.

    Yields:
        The open root and its location.
    """
    location = tmp_path / "store"
    root = StoreRoot.open(
        disk or SystemDisk(), location, Access(user=os.geteuid(), shared=shared)
    )
    try:
        yield root, location
    finally:
        root.close()


async def build(
    root: StoreRoot,
    location: Path,
    settings: CatalogSettings | None = None,
    *,
    clock: FakeClock | None = None,
) -> SqliteCatalog:
    """Build a new catalog with the seeded source.

    Args:
        root: The store's root.
        location: Its location.
        settings: How to open it.
        clock: The clock, or `None` for a fake one of its own.

    Returns:
        The new catalog.
    """
    return await SqliteCatalog.build(
        root,
        location,
        clock=clock or FakeClock(),
        source=random.Random(SEED),  # noqa: S311 - a seeded source, for names the test can foresee
        settings=settings,
    )


@pytest.fixture
def umask_022() -> Iterator[None]:
    """Run the test with the umask 022.

    Yields:
        Nothing; the test runs under the umask.
    """
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.mark.anyio
@pytest.mark.usefixtures("umask_022")
@pytest.mark.parametrize(("shared", "expected"), [(False, 0o600), (True, 0o660)])
async def test_a_new_catalog_is_drawn_in_tmp_with_the_catalogs_mode(
    tmp_path: Path, *, shared: bool, expected: int
) -> None:
    """Its name comes from the source, and it has the mode of the catalog it becomes."""
    (name,) = names(1)
    with store(tmp_path, shared=shared) as (root, location):
        catalog = await build(root, location)
        try:
            assert catalog.path == PurePosixPath("tmp", name)
            path = location / catalog.path
            assert stat.S_IMODE(path.stat().st_mode) == expected
            assert path.read_bytes()[18:20] == WAL
            await catalog.add_rebuilt_blobs([blob(A)])
            for suffix in ("-wal", "-shm"):
                side = path.with_name(name + suffix)
                assert stat.S_IMODE(side.stat().st_mode) == expected
        finally:
            await catalog.discard()


@pytest.mark.anyio
async def test_a_new_catalog_takes_the_blob_rows_alone_and_finishes_whole(
    tmp_path: Path,
) -> None:
    """The rows are written, the log merged, the side files gone, the file synced."""
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        catalog = await build(root, location)
        await catalog.add_rebuilt_blobs([blob(A), blob(B, size=9)])
        await catalog.add_rebuilt_blobs([blob(A)])
        assert await catalog.blob(A) == blob(A)
        assert await catalog.encodings(A) == frozenset()
        await catalog.finish()
        path = location / catalog.path
        assert tmp_names(location) == [path.name]
        built = path.stat()
        syncs = [
            call
            for call in disk.calls
            if call.step is Step.SYNC and call.name == path.name
        ]
        assert [call.file for call in syncs] == [(built.st_dev, built.st_ino)]
        with closing(sqlite3.connect(path, autocommit=True)) as check:
            rows = check.execute("SELECT * FROM blobs ORDER BY raw_sha256").fetchall()
            assert rows == [(A, 5, D), (B, 9, D)]
            for table in ("encodings", "partials", "revalidations"):
                assert check.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)  # noqa: S608 - a table of the test's own list
        with raises_exactly(InternalError, "the catalog is closed"):
            await catalog.blob(A)
        await catalog.close()
        await catalog.discard()
        assert path.exists()


@pytest.mark.anyio
async def test_a_new_catalog_with_no_blob_finishes(tmp_path: Path) -> None:
    """The rebuild of a store that holds no blob ends with an empty catalog.

    Its checkpoint comes straight after the open's switch to WAL, which
    SQLite answers as locked until a statement has read the file.
    """
    with store(tmp_path) as (root, location):
        catalog = await build(root, location)
        await catalog.finish()
        path = location / catalog.path
        assert tmp_names(location) == [path.name]
        with closing(sqlite3.connect(path, autocommit=True)) as check:
            assert check.execute("SELECT count(*) FROM blobs").fetchone() == (0,)
            assert check.execute("PRAGMA user_version").fetchone() == (2,)


@pytest.mark.anyio
async def test_a_rebuilt_catalog_restores_every_blob_row_and_nothing_else(
    tmp_path: Path,
) -> None:
    """Moved over a deleted catalog, it holds the blob rows alone."""
    revalidation = RevalidationRow(request_key=KEY, raw_sha256=A, etag='"v1"')
    with store(tmp_path) as (root, location):
        async with await SqliteCatalog.open(root, location, clock=FakeClock()) as old:
            await old.add_blob(blob(A), ContentEncoding.GZIP, revalidation=revalidation)
            await old.add_blob(blob(B, size=9), ContentEncoding.IDENTITY)
            records = [
                record for record in (await old.blob(A), await old.blob(B)) if record
            ]
        (location / CATALOG_FILE).unlink()
        new = await build(root, location)
        await new.add_rebuilt_blobs(records)
        await new.finish()
        (location / new.path).replace(location / CATALOG_FILE)
        async with await SqliteCatalog.open(
            root, location, clock=FakeClock()
        ) as rebuilt:
            assert await rebuilt.blob(A) == blob(A)
            assert await rebuilt.blob(B) == blob(B, size=9)
            assert await rebuilt.blobs_with_content(D) == (blob(A), blob(B, size=9))
            assert await rebuilt.encodings(A) == frozenset()
            assert await rebuilt.revalidation(KEY) is None
            assert await rebuilt.partials(KEY) == ()


@pytest.mark.anyio
async def test_a_discarded_catalog_leaves_nothing_in_tmp(tmp_path: Path) -> None:
    """Discarding removes the file and its side files, as closing it unfinished does."""
    with store(tmp_path) as (root, location):
        catalog = await build(root, location)
        await catalog.add_rebuilt_blobs([blob(A)])
        await catalog.put_partial(
            PartialRow(
                name="partial-" + "0" * 32,
                request_key=KEY,
                length=1,
                etag=None,
                last_modified=None,
                final_url_key=KEY,
                created=FakeClock().wall(),
            )
        )
        assert len(tmp_names(location)) == 3
        await catalog.discard()
        await catalog.discard()
        assert tmp_names(location) == []
        async with await build(root, location) as other:
            await other.add_rebuilt_blobs([blob(A)])
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_a_name_that_exists_is_drawn_again(tmp_path: Path) -> None:
    """Names that hold a file or a link are passed over; the link's target is kept."""
    first, second, third = names(3)
    target = tmp_path / "target"
    target.write_bytes(b"precious")
    with store(tmp_path) as (root, location):
        (location / "tmp").mkdir(mode=0o700)
        (location / "tmp" / first).write_bytes(b"")
        (location / "tmp" / second).symlink_to(target)
        catalog = await build(root, location)
        try:
            assert catalog.path == PurePosixPath("tmp", third)
        finally:
            await catalog.discard()
        assert tmp_names(location) == sorted([first, second])
    assert target.read_bytes() == b"precious"


@pytest.mark.anyio
async def test_no_name_left_to_draw_leaves_the_store_unusable(tmp_path: Path) -> None:
    """Every draw taken means a broken source, after the store's bound of draws."""
    taken = names(NAME_DRAWS)
    with store(tmp_path) as (root, location):
        (location / "tmp").mkdir(mode=0o700)
        for name in taken:
            (location / "tmp" / name).write_bytes(b"")
        with raises_exactly(
            StoreUnusableError,
            f"each of {NAME_DRAWS} names drawn for a rebuild's new catalog exists in"
            " the store's tmp, so the source of random names is broken",
        ):
            await build(root, location)
        assert tmp_names(location) == sorted(taken)


@pytest.mark.anyio
async def test_a_build_below_the_floor_creates_nothing(tmp_path: Path) -> None:
    """The floor is checked before a name is drawn."""
    old = SqliteBuild(version=(3, 30, 1), constants=SqliteBuild.linked().constants)
    with store(tmp_path) as (root, location):
        with raises_exactly(
            CatalogUnusableError,
            "the catalog needs SQLite 3.31.0 or later, and provsnap runs with"
            " SQLite 3.30.1",
        ):
            await build(root, location, CatalogSettings(sqlite=old))
        assert not (location / "tmp").exists()


@pytest.mark.anyio
async def test_a_build_that_fails_removes_its_file(tmp_path: Path) -> None:
    """A new catalog refused after its file was made leaves no file in `tmp/`."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        # The first look at the name is the check's, the second the
        # comparison's, after the connection.
        disk.on(Step.STATUS_AT, Fail(errno.ENOENT), match=name, nth=2)
        with raises_exactly(
            StoreUnusableError,
            f"the store's tmp/{name} changed between its check and its connection",
        ):
            await build(root, location)
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_a_link_in_place_of_tmp_after_the_check_is_a_changed_file(
    tmp_path: Path,
) -> None:
    """The comparison follows no link below the root, `tmp/` included."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        (location / "tmp").mkdir(mode=0o700)
        # The first open of `tmp/` is the build's own walk, the second the
        # comparison's, after the connection.
        disk.on(Step.OPEN_DIRECTORY, Fail(errno.ELOOP), match="tmp", nth=2)
        with raises_exactly(
            StoreUnusableError,
            f"the store's tmp/{name} changed between its check and its connection",
        ):
            await build(root, location)
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_a_finish_refuses_a_file_replaced_after_its_connection_closed(
    tmp_path: Path,
) -> None:
    """The file synced must be the one built; the rebuild never moves another."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        catalog = await build(root, location)
        swapped = tmp_path / "swapped"
        swapped.write_bytes(b"")
        swapped.chmod(0o600)

        def swap() -> None:
            swapped.replace(location / catalog.path)

        # The first open of the file is the build's check; the second is the
        # finish's, once the connection has closed.
        disk.on(Step.OPEN_FILE, Run(swap), match=name, nth=1)
        with raises_exactly(
            StoreUnusableError,
            f"the store's tmp/{name} was replaced after it was built",
        ):
            await catalog.finish()
        await catalog.close()
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_a_finish_refuses_a_file_removed_after_its_connection_closed(
    tmp_path: Path,
) -> None:
    """A new catalog that is gone when it is synced is never moved into place."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        catalog = await build(root, location)
        disk.on(Step.OPEN_FILE, Run((location / catalog.path).unlink), match=name)
        with raises_exactly(
            StoreUnusableError, f"the store's tmp/{name} was removed after it was built"
        ):
            await catalog.finish()
        await catalog.discard()
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_rebuilt_rows_must_be_blob_records(tmp_path: Path) -> None:
    """A row that is not a `BlobRecord` is misuse, and nothing is written."""
    with store(tmp_path) as (root, location):
        async with await build(root, location) as catalog:
            with raises_exactly(InternalError, "a rebuild's blob rows are BlobRecords"):
                await catalog.add_rebuilt_blobs([blob(A), untyped((B, 5, D))])
            assert await catalog.blob(A) is None


@pytest.mark.anyio
async def test_a_checkpoint_held_by_a_reader_runs_again_once_the_read_ends(
    tmp_path: Path,
) -> None:
    """A checkpoint that another connection keeps from completing waits, as busy."""
    clock = FakeClock()
    finished: list[float] = []
    with store(tmp_path) as (root, location):
        catalog = await build(root, location, clock=clock)
        await catalog.add_rebuilt_blobs([blob(A)])
        path = location / catalog.path
        reader = sqlite3.connect(path, autocommit=True, timeout=0)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM blobs").fetchall()

        async def end_read() -> None:
            await clock.wait_until(0.5)
            reader.execute("COMMIT")
            reader.close()

        async def finish() -> None:
            await catalog.finish()
            finished.append(clock.monotonic())

        try:
            await clock.run_participants(end_read, finish)
        finally:
            reader.close()
        assert tmp_names(location) == [path.name]
    (end,) = finished
    assert 0.5 <= end < 0.5 + BUSY_RETRY + 1e-9


@pytest.mark.anyio
async def test_a_finish_whose_sync_fails_reports_it(tmp_path: Path) -> None:
    """A new catalog that cannot be made durable is not finished, and is discarded."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        catalog = await build(root, location)
        disk.on(Step.SYNC, Fail(errno.EIO), match=name)
        with raises_exactly(
            IoFailedError, f"the store's tmp/{name} cannot be synced (EIO)"
        ):
            await catalog.finish()
        await catalog.close()
        assert tmp_names(location) == []


@pytest.mark.anyio
async def test_a_drawn_file_that_cannot_be_closed_is_removed(tmp_path: Path) -> None:
    """The file made under a drawn name goes when its descriptor cannot be closed."""
    (name,) = names(1)
    disk = ScriptedDisk(SystemDisk())
    with store(tmp_path, disk=disk) as (root, location):
        disk.on(Step.CLOSE, Fail(errno.EIO), match=name, after=True)
        with raises_exactly(
            IoFailedError, f"the store's tmp/{name} cannot be closed (EIO)"
        ):
            await build(root, location)
        assert tmp_names(location) == []

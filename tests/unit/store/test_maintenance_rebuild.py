# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the rebuild of the catalog, `provsnap._store.maintenance.rebuild_catalog`.

The rebuild holds the store lock exclusively, builds a new catalog in `tmp/`
from the blobs' files, and skips and reports every entry that is not a
blob. It then moves the new catalog into place, so that a crash at any step
leaves the old catalog, with every transaction it committed, or the new one
(ADR 0080). The tests build a store on the system's disk in a temporary
directory, through the store's own file rules and catalog, and the
independent store checker of `tests/storecheck/` reads the store after each
operation. A stop at each step of the move runs inside the test's process,
where no catalog is open by then. A kill with `SIGKILL` runs in a child
process, since only a real kill leaves the write-ahead log of a killed
`gc` in place.
"""

import errno
import gzip
import hashlib
import json
import os
import random
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath

import anyio
import pytest
from anyio import from_thread, to_thread
from exact_errors import raises_exactly, untyped
from golden.builder import build
from lock_v1_vectors import load_vectors

from fakes.clock import FakeClock
from fakes.disk import Fail, Run, ScriptedDisk, Step, Stop, Stopped
from fault.server import environment_with_paths, installs_the_guard
from provsnap._core.artifacts import content_sha256
from provsnap._core.errors import (
    DuplicateRecordIdError,
    IndexLockMismatchError,
    InternalError,
    InvalidRecordValueError,
    ProvsnapError,
    UnsortedIndexError,
)
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
    TableRecord,
)
from provsnap._store.catalog import HISTORY, SqliteCatalog
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import (
    CatalogUnusableError,
    IoFailedError,
    StoreLockedError,
    StoreUnusableError,
    TableUnreadableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.gc import GRACE_PERIOD
from provsnap._store.layout import (
    TemporaryKind,
    blob_path,
    fan_out_directory,
    journal_path,
    manifest_path,
    run_directory,
    snapshot_directory,
    snapshot_lock_path,
    table_directory,
    table_path,
    temporary_name,
)
from provsnap._store.lock import shared_lock
from provsnap._store.maintenance import (
    Rebuilt,
    Skipped,
    SkipReason,
    rebuild_catalog,
)
from provsnap._store.snapshots import write_snapshot
from storecheck import Rule, Temporary, check_store

REPOSITORY = Path(__file__).resolve().parents[3]
SEED = 20261203
REBUILD_SEED = 7
NEW_CATALOG = temporary_name(TemporaryKind.CATALOG, random.Random(REBUILD_SEED))  # noqa: S311 - the seeded source that the rebuild is given
"""The name that the rebuild draws first for its new catalog."""

NOW = datetime(2026, 12, 3, 10, 15, tzinfo=UTC)
SECOND = 1_000_000_000
OLD = int((NOW - GRACE_PERIOD - timedelta(days=1)).timestamp()) * SECOND
"""A modification time a day older than the grace period."""

NOW_NS = int(NOW.timestamp()) * SECOND
"""The fake clock's time, as a modification time."""

HELD = (
    "another provsnap process holds the store's store.lock, so the store cannot be"
    " held exclusively; try again once no other provsnap process uses it"
)
"""The whole message of `store.locked` when a run holds the store."""

KEY = "sha256:" + "1" * 64
FINAL = "sha256:" + "2" * 64
ETAG = '"v1"'
WAIT = 120.0
CATALOG_FILE = "catalog.sqlite"
WAL = CATALOG_FILE + "-wal"
SHM = CATALOG_FILE + "-shm"
JOURNAL = CATALOG_FILE + "-journal"
ALPHA = b"alpha, a plain file"
GAMMA = b"gamma, a plain file, number 0"
"""A plain blob whose digest starts with a zero."""
PACKED = gzip.compress(b"beta, a gzip file", mtime=0)


def digest(data: bytes) -> str:
    """Hash bytes into a digest string.

    Args:
        data: The bytes.

    Returns:
        `sha256:` and their SHA-256 in hexadecimal.
    """
    return "sha256:" + hashlib.sha256(data).hexdigest()


def record(data: bytes) -> BlobRecord:
    """Describe a blob as a promotion would record it.

    Args:
        data: The blob's bytes.

    Returns:
        Its raw digest, size, and content digest.
    """
    return BlobRecord(
        raw_sha256=digest(data), size=len(data), content_sha256=content_sha256([data])
    )


async def no_table(digest: str) -> TableRecord | None:  # noqa: ARG001 - the verifier's signature
    """Find no table, as in a store that holds none.

    Args:
        digest: The record-set digest.

    Returns:
        `None`.
    """
    return None


@dataclass
class Store:
    """A store on the system's disk, open through a scripted disk."""

    location: Path
    disk: ScriptedDisk
    root: StoreRoot
    files: StoreFiles
    clock: FakeClock
    shared: bool

    def path(self, below: PurePosixPath | str) -> Path:
        """Give the absolute path of an entry below the root.

        Args:
            below: The entry's path below the root.

        Returns:
            Its absolute path.
        """
        return self.location.joinpath(*PurePosixPath(below).parts)

    def directories(self, below: PurePosixPath) -> None:
        """Make each missing directory down to one below the root, with its mode.

        Args:
            below: The directory's path below the root.
        """
        here = self.location
        for part in below.parts:
            here /= part
            if not here.exists():
                here.mkdir()
                here.chmod(0o770 if self.shared else 0o700)

    async def blob(self, data: bytes) -> str:
        """Store a blob's file through the store's four steps.

        Args:
            data: Its bytes.

        Returns:
            Its raw digest.
        """
        return await to_thread.run_sync(partial(write_blob, self.files, data))

    async def blobs_with_rows(self) -> tuple[str, str, str]:
        """Store three blobs with rows, encodings, and revalidation rows.

        Returns:
            The digests of a plain blob, a gzip blob, and another plain blob.
        """
        alpha = await self.blob(ALPHA)
        beta = await self.blob(PACKED)
        gamma = await self.blob(GAMMA)
        async with self.catalog() as catalog:
            await catalog.add_blob(
                record(ALPHA),
                ContentEncoding.IDENTITY,
                revalidation=RevalidationRow(
                    request_key=KEY, raw_sha256=alpha, etag=ETAG
                ),
            )
            await catalog.add_blob(record(PACKED), ContentEncoding.GZIP)
            await catalog.add_blob(record(PACKED), ContentEncoding.IDENTITY)
            await catalog.add_blob(record(GAMMA), ContentEncoding.IDENTITY)
        return alpha, beta, gamma

    @asynccontextmanager
    async def catalog(self) -> AsyncGenerator[SqliteCatalog]:
        """Open the store's catalog, and close it afterward.

        Yields:
            The open catalog.
        """
        catalog = await SqliteCatalog.open(self.root, self.location, clock=self.clock)
        async with catalog:
            yield catalog

    async def rebuild(
        self,
        *,
        verify_table: Callable[[str], Awaitable[TableRecord | None]] = no_table,
    ) -> Rebuilt:
        """Rebuild the store's catalog, with a seeded source of names.

        Args:
            verify_table: What verifies a table, by default one that finds
                none.

        Returns:
            What the rebuild did.
        """
        return await rebuild_catalog(
            self.root,
            self.location,
            clock=self.clock,
            source=random.Random(REBUILD_SEED),  # noqa: S311 - a seeded source, for names a test can foresee
            verify_table=verify_table,
        )

    def rows(self, table: str) -> list[tuple[object, ...]]:
        """Read every row of one of the catalog's tables, with no catalog open.

        Args:
            table: The table's name.

        Returns:
            Its rows, sorted.
        """
        return read_rows(self.location, table)

    def tmp(self) -> list[str]:
        """List the names in `tmp/`.

        Returns:
            The names, sorted.
        """
        return sorted(path.name for path in self.path("tmp").iterdir())

    def check(self, *temporaries: Temporary) -> list[str]:
        """Run the store checker over the store.

        Args:
            temporaries: The kinds of temporary file that `tmp/` may hold.

        Returns:
            Each violation, as a line.
        """
        if not self.shared:
            return witness(self.location, *temporaries)
        found = check_store(
            self.location, shared=True, temporaries=temporaries, root_created=True
        )
        return [str(violation) for violation in found]


def witness(location: Path, *temporaries: Temporary) -> list[str]:
    """Run the store checker over a store, as no provsnap code reads it.

    After a kill or a stop, it runs before any open by provsnap, so that it
    reads the store as the end of the run left it.

    Args:
        location: The store's root.
        temporaries: The kinds of temporary file that `tmp/` may hold.

    Returns:
        Each violation, as a line.
    """
    found = check_store(location, temporaries=temporaries, root_created=True)
    return [str(violation) for violation in found]


def link_violations(location: Path) -> set[tuple[str, Rule]]:
    """Run the store checker, and give each violation's path and rule.

    Every kind of temporary file may be left in `tmp/`.

    Args:
        location: The store's root.

    Returns:
        The path and the rule of each violation.
    """
    found = check_store(location, temporaries=list(Temporary), root_created=True)
    return {(violation.path, violation.rule) for violation in found}


def files_below(directory: Path) -> dict[str, tuple[bytes, int]]:
    """Read every regular file below a directory, with its modification time.

    Args:
        directory: The directory.

    Returns:
        Each file's bytes and modification time, by its path below the
        directory.
    """
    return {
        path.relative_to(directory).as_posix(): (
            path.read_bytes(),
            path.stat().st_mtime_ns,
        )
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def write_blob(files: StoreFiles, data: bytes) -> str:
    """Write a blob through the four steps, in a worker thread.

    Args:
        files: The store's file rules.
        data: The blob's bytes.

    Returns:
        Its raw digest.
    """
    raw = digest(data)
    with files.create_temporary(TemporaryKind.PUT) as temporary:
        temporary.append(data)
        temporary.make_durable()
        with files.open_destination(blob_path(raw)) as destination:
            temporary.place(destination)
    return raw


def write_partial(files: StoreFiles) -> str:
    """Make a partial file in `tmp/`, closed, in a worker thread.

    Args:
        files: The store's file rules.

    Returns:
        Its name.
    """
    with files.create_temporary(TemporaryKind.PARTIAL) as temporary:
        temporary.append(b"partly written")
        return temporary.name


def read_rows(location: Path, table: str) -> list[tuple[object, ...]]:
    """Read every row of one of a store's catalog tables, as another program would.

    Args:
        location: The store's root.
        table: The table's name, one of the schema's.

    Returns:
        Its rows, sorted.
    """
    assert table in {
        "blobs",
        "encodings",
        "partials",
        "record_sets",
        "revalidations",
        "snapshot_record_sets",
        "snapshots",
    }
    path = location / CATALOG_FILE
    with closing(sqlite3.connect(path, autocommit=True, timeout=0)) as connection:
        query = f"SELECT * FROM {table}"  # noqa: S608 - one of seven fixed names
        return sorted(tuple(row) for row in connection.execute(query))


def forget_in_the_log(location: Path, raw: str) -> None:
    """Delete a blob's rows in a transaction that only the catalog's log holds.

    The connection closes without a checkpoint, as a process killed after
    its commit leaves the catalog: the deletion lies in `catalog.sqlite-wal`
    alone. The blob's file is then removed, as `gc` removes it after its rows.

    Args:
        location: The store's root.
        raw: The blob's digest.
    """
    path = location / CATALOG_FILE
    with closing(sqlite3.connect(path, autocommit=True, timeout=0)) as connection:
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)  # noqa: FBT003 - the setting's value
        connection.execute("BEGIN IMMEDIATE")
        for table in ("blobs", "encodings", "revalidations"):
            statement = f"DELETE FROM {table} WHERE raw_sha256 = ?"  # noqa: S608 - fixed names
            connection.execute(statement, (raw,))
        connection.execute("COMMIT")
    assert (location / WAL).stat().st_size > 0
    location.joinpath(*blob_path(raw).parts).unlink()


@asynccontextmanager
async def opened_store(
    tmp_path: Path, *, shared: bool = False
) -> AsyncGenerator[Store]:
    """Open a store with its directories, through a scripted system disk.

    Args:
        tmp_path: The test's temporary directory.
        shared: Whether the store is declared shared.

    Yields:
        The store, whose root is closed afterward unless a script stopped it.
    """
    location = tmp_path / "store"
    disk = ScriptedDisk(SystemDisk())
    root = StoreRoot.open(disk, location, Access(user=os.geteuid(), shared=shared))
    try:
        files = StoreFiles(root, random.Random(SEED))  # noqa: S311 - a seeded source, for names a test can foresee
        await to_thread.run_sync(partial(files.check_directories, create=True))
        yield Store(location, disk, root, files, FakeClock(wall=NOW), shared)
    finally:
        with suppress(Stopped):
            root.close()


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


def unused(*taken: str) -> Iterator[str]:
    """Give the names of fan-out directories that no blob of a test uses.

    Args:
        taken: The names in use.

    Yields:
        Two hexadecimal digits, each once.
    """
    for number in range(255, -1, -1):
        name = f"{number:02x}"
        if name not in taken:
            yield name


@pytest.mark.anyio
@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "kept"])
async def test_the_rebuilt_catalog_equals_the_old_but_for_what_files_cannot_tell(
    tmp_path: Path, *, deleted: bool
) -> None:
    """Every blob row comes back as it was, and no encoding or revalidation row."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        name = await to_thread.run_sync(partial(write_partial, store.files))
        async with store.catalog() as catalog:
            await catalog.put_partial(
                PartialRow(
                    name=name,
                    request_key=KEY,
                    length=100,
                    etag=ETAG,
                    last_modified=None,
                    final_url_key=FINAL,
                    created=NOW,
                )
            )
        blobs = store.rows("blobs")
        assert len(blobs) == 3
        assert store.rows("encodings") != []
        if deleted:
            store.path(CATALOG_FILE).unlink()
        else:
            # An empty journal beside a catalog holds nothing to merge.
            store.path(JOURNAL).write_bytes(b"")

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert store.rows("blobs") == blobs
        for table in ("encodings", "revalidations", "partials"):
            assert store.rows(table) == []
        assert stat.S_IMODE(store.path(CATALOG_FILE).stat().st_mode) == 0o600
        assert not store.path(JOURNAL).exists()
        assert store.tmp() == [name]
        assert store.check(Temporary.PARTIAL) == []


@pytest.mark.anyio
@pytest.mark.usefixtures("umask_022")
async def test_a_shared_store_s_rebuilt_catalog_keeps_the_catalog_s_mode(
    tmp_path: Path,
) -> None:
    """In a store declared shared, the rebuilt catalog is 0660, as every catalog is."""
    async with opened_store(tmp_path, shared=True) as store:
        await store.blobs_with_rows()
        assert stat.S_IMODE(store.path(CATALOG_FILE).stat().st_mode) == 0o660

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert stat.S_IMODE(store.path(CATALOG_FILE).stat().st_mode) == 0o660
        async with store.catalog():
            for side in (WAL, SHM):
                assert stat.S_IMODE(store.path(side).stat().st_mode) == 0o660
        assert store.check() == []


@pytest.mark.anyio
async def test_the_rebuild_skips_and_reports_each_entry_that_is_not_a_blob(
    tmp_path: Path,
) -> None:
    """Odd entries get no row, are reported with their reasons, and stay in place."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"the user's own file")
    async with opened_store(tmp_path) as store:
        alpha = await store.blob(ALPHA)
        beta = await store.blob(PACKED)
        changed = await store.blob(b"changed in one byte later")
        rejected = await store.blob(b"\x1f\x8b" + b" is not a gzip member")
        first, second = blob_path(alpha).parts[2:4]
        linked = blob_path(digest(b"a link"))
        fifo = blob_path(digest(b"a fifo"))
        directory = blob_path(digest(b"a directory"))
        taken = {
            *(blob_path(raw).parts[2] for raw in (alpha, beta, changed, rejected)),
            *(path.parts[2] for path in (linked, fifo, directory)),
        }
        names = unused(*taken)
        link_first, file_first, misplaced_first = next(names), next(names), next(names)
        misplaced = fan_out_directory(misplaced_first, "00") / blob_path(alpha).name
        odd = {
            PurePosixPath("blobs", "notes"): SkipReason.UNEXPECTED,
            PurePosixPath("blobs", "sha256", "zz"): SkipReason.UNEXPECTED,
            fan_out_directory(link_first): SkipReason.LINK,
            fan_out_directory(file_first): SkipReason.NOT_A_DIRECTORY,
            fan_out_directory(first) / "readme": SkipReason.UNEXPECTED,
            fan_out_directory(first) / "zz": SkipReason.UNEXPECTED,
            fan_out_directory(first, second) / "readme": SkipReason.UNEXPECTED,
            misplaced: SkipReason.MISPLACED,
            linked: SkipReason.LINK,
            fifo: SkipReason.NOT_A_FILE,
            directory: SkipReason.NOT_A_FILE,
            blob_path(changed): SkipReason.MISMATCH,
            blob_path(rejected): SkipReason.GZIP_INVALID,
        }
        store.path("blobs/notes").write_bytes(b"notes")
        store.path("blobs/sha256/zz").mkdir(mode=0o700)
        store.path(fan_out_directory(link_first)).symlink_to(outside)
        store.path(fan_out_directory(file_first)).write_bytes(b"a file")
        store.path(fan_out_directory(first) / "readme").write_bytes(b"readme")
        store.path(fan_out_directory(first) / "zz").mkdir(mode=0o700)
        store.path(fan_out_directory(first, second) / "readme").write_bytes(b"readme")
        store.directories(misplaced.parent)
        store.path(misplaced).write_bytes(ALPHA)
        for entry in (linked, fifo, directory):
            store.directories(entry.parent)
        store.path(linked).symlink_to(outside / "file")
        os.mkfifo(store.path(fifo), 0o600)
        store.path(directory).mkdir(mode=0o700)
        held = store.path(blob_path(changed))
        held.chmod(0o644)
        with held.open("r+b") as opened:
            opened.write(b"C")
        held.chmod(0o444)

        rebuilt = await store.rebuild()

        expected = tuple(
            Skipped(path=path, reason=reason) for path, reason in sorted(odd.items())
        )
        assert rebuilt == Rebuilt(
            indexed=2, record_sets=0, snapshots=0, skipped=expected
        )
        assert [row[0] for row in store.rows("blobs")] == sorted((alpha, beta))
        for path in odd:
            assert store.path(path).exists(follow_symlinks=False)
        assert (outside / "file").read_bytes() == b"the user's own file"
        assert store.tmp() == []


@pytest.mark.anyio
async def test_a_store_with_no_blob_directory_rebuilds_an_empty_catalog(
    tmp_path: Path,
) -> None:
    """With only a stray file in `blobs/`, the new catalog indexes nothing."""
    location = tmp_path / "store"
    root = StoreRoot.open(SystemDisk(), location, Access(user=os.geteuid()))
    try:
        (location / "blobs").mkdir(mode=0o700)
        (location / "blobs" / "notes").write_bytes(b"notes")
        rebuilt = await rebuild_catalog(
            root,
            location,
            clock=FakeClock(),
            source=random.Random(REBUILD_SEED),  # noqa: S311 - a seeded source, for names a test can foresee
            verify_table=no_table,
        )
    finally:
        root.close()
    skipped = Skipped(
        path=PurePosixPath("blobs", "notes"), reason=SkipReason.UNEXPECTED
    )
    assert rebuilt == Rebuilt(indexed=0, record_sets=0, snapshots=0, skipped=(skipped,))
    assert read_rows(location, "blobs") == []


REFUSALS = {
    "garbage": (
        "the store's catalog.sqlite cannot be trusted: SQLite reported SQLITE_NOTADB"
    ),
    "newer": (
        "the store's catalog.sqlite is of version 99, newer than this provsnap's"
        f" {len(HISTORY)}, so a newer provsnap made it"
    ),
    "garbage-with-a-log": (
        "the store's catalog.sqlite cannot be trusted: SQLite reported SQLITE_NOTADB"
    ),
}
"""How the catalog's open refuses each damaged catalog."""


@pytest.mark.anyio
@pytest.mark.parametrize("damage", list(REFUSALS))
async def test_a_catalog_that_cannot_be_used_is_replaced(
    tmp_path: Path, damage: str
) -> None:
    """A damaged catalog, or a newer one, is refused at its open and then rebuilt."""
    async with opened_store(tmp_path) as store:
        alpha, beta, gamma = await store.blobs_with_rows()
        path = store.path(CATALOG_FILE)
        if damage == "newer":
            with closing(sqlite3.connect(path, autocommit=True)) as connection:
                connection.execute("PRAGMA user_version = 99")
        else:
            path.write_bytes(b"not a database, " * 512)
        with raises_exactly(CatalogUnusableError, REFUSALS[damage]):
            async with store.catalog():
                pass
        if damage == "garbage-with-a-log":
            # Planted after the refused open, whose close removes it, so that
            # the rebuild meets a log beside a catalog that it cannot open.
            store.path(WAL).write_bytes(b"not a log, " * 512)
            store.path(WAL).chmod(0o600)

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert not store.path(WAL).exists()

        async with store.catalog() as catalog:
            for raw in (alpha, beta, gamma):
                assert await catalog.blob(raw) is not None
        assert store.check() == []


@pytest.mark.anyio
async def test_the_rebuild_fails_at_once_while_a_run_holds_the_store(
    tmp_path: Path,
) -> None:
    """With a run's shared lock held, the rebuild is refused and builds nothing."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        encodings = store.rows("encodings")
        notices: list[str] = []
        async with shared_lock(store.root, clock=store.clock, notice=notices.append):
            with raises_exactly(StoreLockedError, HELD):
                await store.rebuild()
        assert store.tmp() == []
        assert store.rows("encodings") == encodings
        assert notices == []
        assert store.check() == []


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["link", "directory"])
async def test_an_entry_at_the_catalog_s_name_that_is_no_file_is_refused(
    tmp_path: Path, kind: str
) -> None:
    """A link, or a directory, at `catalog.sqlite` is refused before any work."""
    target = tmp_path / "elsewhere.sqlite"
    target.write_bytes(b"the user's own file")
    async with opened_store(tmp_path) as store:
        await store.blob(ALPHA)
        path = store.path(CATALOG_FILE)
        if kind == "link":
            path.symlink_to(target)
            message = (
                "the store's catalog.sqlite is a link, which the store never follows"
            )
        else:
            path.mkdir(mode=0o700)
            message = "the store's catalog.sqlite is not a regular file"
        start = len(store.disk.calls)
        with raises_exactly(StoreUnusableError, message):
            await store.rebuild()
        # Refused before any work: no blob was read, and `tmp/` was never
        # opened, so no new catalog was begun.
        made = store.disk.calls[start:]
        assert [call for call in made if call.step is Step.READ] == []
        assert [call for call in made if call.name == "tmp"] == []
        assert store.tmp() == []
        rule = Rule.LINK if kind == "link" else Rule.KIND
        assert link_violations(store.location) == {(CATALOG_FILE, rule)}
    assert target.read_bytes() == b"the user's own file"


@pytest.mark.anyio
@pytest.mark.parametrize("linked", ["blobs", "blobs/sha256", "tmp"])
async def test_a_link_in_place_of_a_store_directory_is_never_followed(
    tmp_path: Path, linked: str
) -> None:
    """A link at `blobs/`, `blobs/sha256/`, or `tmp/` is refused, its target kept."""
    outside = tmp_path / "outside"
    async with opened_store(tmp_path) as store:
        await store.blob(ALPHA)
        async with store.catalog():
            pass
        old = store.path("tmp") / ("put-" + "a" * 32)
        old.write_bytes(b"an old temporary")
        old.chmod(0o600)
        place = store.path(linked)
        place.rename(outside)
        place.symlink_to(outside)
        kept = files_below(outside)
        assert kept != {}
        message = f"the store's {linked} is a link, which the store never follows"
        with raises_exactly(StoreUnusableError, message):
            await store.rebuild()
        assert files_below(outside) == kept
        assert place.is_symlink()
        assert link_violations(store.location) == {(linked, Rule.LINK)}


@pytest.mark.anyio
async def test_the_old_catalog_s_log_is_merged_before_its_side_files_go(
    tmp_path: Path,
) -> None:
    """A deletion that only the log holds survives a stop after the log's removal."""
    seen: list[bool] = []
    async with opened_store(tmp_path) as store:
        alpha, beta, _ = await store.blobs_with_rows()
        forget_in_the_log(store.location, alpha)
        store.disk.on(
            Step.REMOVE, Run(lambda: seen.append(store.path(WAL).exists())), match=WAL
        )
        store.disk.on(Step.REMOVE, Stop(), match=SHM)
        with pytest.raises(Stopped):
            await store.rebuild()
    # The log was merged into the old catalog, and removed, before the
    # removal of its side files began.
    assert seen == [False]
    assert witness(tmp_path / "store", Temporary.CATALOG) == []
    async with opened_store(tmp_path) as later:
        async with later.catalog() as catalog:
            assert await catalog.blob(alpha) is None
            assert await catalog.blob(beta) is not None
            assert await catalog.encodings(beta) == frozenset(
                {ContentEncoding.GZIP, ContentEncoding.IDENTITY}
            )
        assert later.tmp() == [NEW_CATALOG]
        assert later.check(Temporary.CATALOG) == []


@pytest.mark.anyio
async def test_a_log_that_another_process_holds_stops_the_rebuild(
    tmp_path: Path,
) -> None:
    """When the old catalog's log cannot be merged, the rebuild keeps it and stops."""
    async with opened_store(tmp_path) as store:
        alpha, _, _ = await store.blobs_with_rows()
        holder = sqlite3.connect(store.path(CATALOG_FILE), autocommit=True, timeout=0)
        try:
            holder.execute("DELETE FROM revalidations WHERE raw_sha256 = ?", (alpha,))
            message = (
                "the store's catalog.sqlite-wal still holds transactions after the old"
                " catalog was closed; another process may have the catalog open, so"
                " the rebuild stops before it removes them"
            )
            with raises_exactly(StoreLockedError, message):
                await store.rebuild()
            assert store.path(WAL).stat().st_size > 0
            assert store.tmp() == []
            assert store.check() == []
        finally:
            holder.close()
        assert store.rows("revalidations") == []
        assert store.rows("encodings") != []


HOT_JOURNAL = textwrap.dedent(
    """
    import os
    import signal
    import sqlite3
    import sys

    connection = sqlite3.connect(sys.argv[1], autocommit=True)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA cache_size=1")
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("CREATE TABLE t (x)")
    rows = [(number * 1009,) for number in range(2000)]
    connection.executemany("INSERT INTO t VALUES (?)", rows)
    connection.execute("COMMIT")
    # A transaction larger than the cache spills pages to the database, so
    # its journal is synced first and is hot once the process is killed.
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE t SET x = x * 3 + 1")
    os.kill(os.getpid(), signal.SIGKILL)
    """
)


def hot_journal(scratch: Path) -> bytes:
    """Make a hot rollback journal of another database, as a crash leaves one.

    A child process is killed in a transaction that has spilled pages to its
    database, so its journal is synced and would be played back.

    Args:
        scratch: A directory of the test's own.

    Returns:
        The journal's bytes.
    """
    database = scratch / "other.db"
    child = subprocess.run(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-I", "-c", HOT_JOURNAL, str(database)],
        capture_output=True,
        text=True,
        timeout=WAIT,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    journal = (scratch / "other.db-journal").read_bytes()
    assert journal[:8] != bytes(8)
    return journal


@pytest.mark.anyio
@pytest.mark.parametrize("old", ["missing", "kept"])
async def test_a_hot_journal_beside_the_catalog_s_name_is_removed_before_the_swap(
    tmp_path: Path, old: str
) -> None:
    """A hot rollback journal of another database never reaches the new catalog.

    Beside a kept catalog, it is a log to merge, which the merge plays into
    the old catalog; whatever that leaves, the swap removes the journal.
    """
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    journal = await to_thread.run_sync(partial(hot_journal, scratch))
    async with opened_store(tmp_path) as store:
        alpha, beta, gamma = await store.blobs_with_rows()
        if old == "missing":
            store.path(CATALOG_FILE).unlink()
        store.path(JOURNAL).write_bytes(journal)
        store.path(JOURNAL).chmod(0o600)

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert not store.path(JOURNAL).exists()
        async with store.catalog() as catalog:
            for raw in (alpha, beta, gamma):
                assert await catalog.blob(raw) is not None
        assert store.check() == []


@pytest.mark.anyio
async def test_a_journal_that_sqlite_ignores_does_not_stop_the_rebuild(
    tmp_path: Path,
) -> None:
    """A journal whose first byte is zero is no log to merge; the swap removes it."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        blobs = store.rows("blobs")
        store.path(JOURNAL).write_bytes(bytes(4096))
        store.path(JOURNAL).chmod(0o600)

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert not store.path(JOURNAL).exists()
        assert store.rows("blobs") == blobs
        assert store.rows("encodings") == []
        assert store.check() == []


@pytest.mark.anyio
async def test_a_journal_that_vanishes_as_it_is_read_is_no_log(tmp_path: Path) -> None:
    """A journal removed before its first byte is read is passed over."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        store.path(JOURNAL).write_bytes(b"\xd9" + bytes(4095))
        store.path(JOURNAL).chmod(0o600)
        store.disk.on(Step.OPEN_FILE, Run(store.path(JOURNAL).unlink), match=JOURNAL)

        assert await store.rebuild() == Rebuilt(
            indexed=3, record_sets=0, snapshots=0, skipped=()
        )

        assert store.rows("encodings") == []
        assert store.check() == []


@pytest.mark.anyio
async def test_a_journal_that_cannot_be_read_fails_the_rebuild(tmp_path: Path) -> None:
    """A failed read of the journal's first byte keeps the old catalog."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        encodings = store.rows("encodings")
        store.path(JOURNAL).write_bytes(bytes(4096))
        store.path(JOURNAL).chmod(0o600)
        store.disk.on(Step.READ, Fail(errno.EIO), match=JOURNAL)
        message = "the store's catalog.sqlite-journal cannot be read (EIO)"
        with raises_exactly(IoFailedError, message):
            await store.rebuild()
        assert store.tmp() == []
        assert store.rows("encodings") == encodings
        assert store.path(JOURNAL).exists()
        assert store.check() == []


@pytest.mark.anyio
async def test_a_canceled_rebuild_discards_its_new_catalog(tmp_path: Path) -> None:
    """A cancellation as blobs are hashed removes the new catalog, and keeps the old."""
    async with opened_store(tmp_path) as store:
        alpha, _, _ = await store.blobs_with_rows()
        encodings = store.rows("encodings")
        scope = anyio.CancelScope()

        def cancel() -> None:
            from_thread.run_sync(scope.cancel)

        store.disk.on(Step.READ, Run(cancel), match=blob_path(alpha).name)
        with scope:
            await store.rebuild()
        assert scope.cancelled_caught
        assert store.tmp() == []
        assert store.rows("encodings") == encodings
        assert store.check() == []
        # The store lock went with the cancellation.
        assert (await store.rebuild()).indexed == 3


@pytest.mark.anyio
async def test_a_failed_rename_keeps_the_old_catalog_and_removes_the_new(
    tmp_path: Path,
) -> None:
    """The system's refusal of the rename leaves the old catalog in place."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        encodings = store.rows("encodings")
        store.disk.on(Step.RENAME, Fail(errno.EIO), match=NEW_CATALOG)
        message = (
            f"the store's tmp/{NEW_CATALOG} cannot be renamed to catalog.sqlite (EIO)"
        )
        with raises_exactly(IoFailedError, message):
            await store.rebuild()
        assert store.tmp() == []
        assert store.rows("encodings") == encodings
        assert store.check() == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("nth", "placed"), [(1, False), (2, True)], ids=["before-rename", "after-rename"]
)
async def test_a_failed_sync_of_the_root_keeps_one_whole_catalog(
    tmp_path: Path, nth: int, *, placed: bool
) -> None:
    """A failed sync before the rename keeps the old catalog, and one after, the new."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        store.disk.on(Step.SYNC, Fail(errno.EIO), nth=nth, match=store.location.name)
        with raises_exactly(IoFailedError, "the store's root cannot be synced (EIO)"):
            await store.rebuild()
        assert store.tmp() == []
        assert (store.rows("encodings") == []) is placed
        assert len(store.rows("blobs")) == 3
        assert store.check() == []


@pytest.mark.anyio
async def test_the_move_syncs_the_root_before_and_after_the_rename(
    tmp_path: Path,
) -> None:
    """The removals of the side files are durable before the rename is made."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        start = len(store.disk.calls)
        await store.rebuild()
        root = store.location.name
        moves = [
            (call.step, call.name)
            for call in store.disk.calls[start:]
            if (call.step is Step.REMOVE and call.name in {WAL, SHM, JOURNAL})
            or (call.step is Step.SYNC and call.name == root)
            or call.step is Step.RENAME
        ]
        assert moves == [
            (Step.REMOVE, WAL),
            (Step.REMOVE, SHM),
            (Step.REMOVE, JOURNAL),
            (Step.SYNC, root),
            (Step.RENAME, NEW_CATALOG),
            (Step.SYNC, root),
        ]


@pytest.mark.anyio
async def test_a_tmp_directory_removed_before_the_swap_fails_the_rebuild(
    tmp_path: Path,
) -> None:
    """A new catalog that vanished with `tmp/` is reported, and the old one stays."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        encodings = store.rows("encodings")
        store.disk.on(
            Step.REMOVE,
            Run(partial(shutil.rmtree, store.path("tmp"))),
            match=JOURNAL,
        )
        message = f"the store's tmp/{NEW_CATALOG} was removed after it was built"
        with raises_exactly(StoreUnusableError, message):
            await store.rebuild()
        assert store.rows("encodings") == encodings
        assert store.check() == []


# The rows of tables and snapshots, from their files.

RUN_ID = "20261101T101500Z-1a2b3c4d"
GOLDEN = build()
MINIMAL = json.dumps(
    {vector["id"]: vector for vector in load_vectors()}["lock-minimal-snapshot-id"][
        "input"
    ]["lock"]
).encode()
"""A lock of the lock specification's vectors, with no record set."""


def without_manifest(lock: bytes) -> bytes:
    """Write a lock again, naming no retrieval manifest, as a run that read nothing.

    The snapshot ID does not cover `context`, so it stays the lock's.

    Args:
        lock: The lock's bytes.

    Returns:
        The lock's bytes, with no retrieval manifest named.
    """
    value = json.loads(lock)
    value["context"]["retrieval_manifest"] = None
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def table_records(lock: bytes) -> list[TableRecord]:
    """Describe the table of each record set of a lock, as its table store would.

    Args:
        lock: The lock's bytes.

    Returns:
        The record of each table.
    """
    read = read_lock(lock)
    entries = zip(read.content.record_sets, read.licensing.record_sets, strict=True)
    return [
        TableRecord(
            digest=record_set_digest(
                entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
            ),
            name=entry.name,
            records=entry.records,
            schema_sha256=entry.schema_sha256,
            root_sha256=entry.root_sha256,
            license_root_sha256=licensed.license_root_sha256,
        )
        for entry, licensed in entries
    ]


def table_bytes(digest: str) -> bytes:
    """Give the bytes that this test's table store writes for a table.

    Args:
        digest: The record-set digest.

    Returns:
        The bytes.
    """
    return f"the table of {digest}\n".encode()


@dataclass
class Tables:
    """A table store of the test's own, which verifies a table by its bytes.

    Attributes:
        store: The store.
        records: The record of each table that it knows, by digest.
        asked: The digests that it was asked about, in order.
    """

    store: Store
    records: dict[str, TableRecord]
    asked: list[str]

    def write(self, table: TableRecord) -> None:
        """Write a table's file, read-only, and know its record.

        Args:
            table: The table's record.
        """
        self.store.directories(table_directory(table.digest))
        path = self.store.path(table_path(table.digest))
        path.write_bytes(table_bytes(table.digest))
        path.chmod(0o444)
        self.records[table.digest] = table

    async def verify(self, digest: str) -> TableRecord | None:
        """Verify the table under a digest, as `TableStore.verify_table` does.

        Args:
            digest: The record-set digest.

        Returns:
            The table's record, or `None` when no table that it knows lies
            there.

        Raises:
            TableUnreadableError: If the file's bytes are not the table's.
        """
        self.asked.append(digest)
        path = self.store.path(table_path(digest))
        if digest not in self.records or not path.is_file():
            return None
        if path.read_bytes() != table_bytes(digest):
            msg = f"the table of {digest} cannot be read"
            raise TableUnreadableError(msg)
        return self.records[digest]


def tables_of(store: Store) -> Tables:
    """Give a store the test's table store, which knows no table yet.

    Args:
        store: The store.

    Returns:
        The table store.
    """
    return Tables(store, {}, [])


async def write_golden_snapshot(store: Store) -> bytes:
    """Write the golden lock's snapshot, with no manifest, as a run does.

    Args:
        store: The store.

    Returns:
        The lock's bytes.
    """
    lock = without_manifest(GOLDEN.lock)
    store.directories(run_directory(RUN_ID))
    journal = store.path(journal_path(RUN_ID))
    journal.write_bytes(b"{}\n")
    journal.chmod(0o600)
    async with store.catalog() as catalog:
        await write_snapshot(store.files, catalog, lock, manifest=None, run_id=RUN_ID)
    return lock


NEW_TABLES = ("record_sets", "snapshots", "snapshot_record_sets")
"""The catalog's tables of its version 2."""


@pytest.mark.anyio
async def test_a_deleted_catalog_is_rebuilt_with_its_tables_and_snapshots(
    tmp_path: Path,
) -> None:
    """After a lock is written, the rebuilt catalog's new rows equal the original's."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        tables = tables_of(store)
        lock = await write_golden_snapshot(store)
        records = table_records(lock)
        async with store.catalog() as catalog:
            for table in records:
                tables.write(table)
                await catalog.add_record_set(table)
            await write_snapshot(
                store.files,
                catalog,
                without_manifest(MINIMAL),
                manifest=None,
                run_id=RUN_ID,
            )
        original = {table: store.rows(table) for table in NEW_TABLES}
        assert len(original["record_sets"]) == len(records) == 9
        assert len(original["snapshot_record_sets"]) == 9
        assert len(original["snapshots"]) == 2
        blobs = store.rows("blobs")
        store.path(CATALOG_FILE).unlink()

        rebuilt = await store.rebuild(verify_table=tables.verify)

        assert rebuilt == Rebuilt(indexed=3, record_sets=9, snapshots=2, skipped=())
        assert {table: store.rows(table) for table in NEW_TABLES} == original
        assert store.rows("blobs") == blobs
        assert sorted(tables.asked) == sorted(table.digest for table in records)
        assert store.check() == []


@pytest.mark.anyio
async def test_the_rebuild_skips_and_names_every_table_and_lock_it_cannot_use(
    tmp_path: Path,
) -> None:
    """A corrupted table, an unreadable lock, and every odd entry are skipped by name.

    Each good table and snapshot still gets its rows.
    """
    async with opened_store(tmp_path) as store:
        tables = tables_of(store)
        lock = await write_golden_snapshot(store)
        good, corrupted, unknown, *_ = table_records(lock)
        tables.write(good)
        tables.write(corrupted)
        damaged = store.path(table_path(corrupted.digest))
        damaged.chmod(0o644)
        damaged.write_bytes(b"not the table")
        unknown_path = store.path(table_path(unknown.digest))
        store.directories(table_directory(unknown.digest))
        unknown_path.write_bytes(table_bytes(unknown.digest))
        store.path(table_directory(good.digest) / "notes").write_bytes(b"notes")

        def odd(digit: str) -> str:
            return "sha256:" + digit * 64

        store.path("tables/notes").write_bytes(b"notes")
        store.directories(table_directory(odd("a")))
        store.directories(table_directory(odd("b")) / "records.parquet")
        store.path(table_directory(odd("c"))).write_bytes(b"a file")
        store.path(table_directory(odd("d"))).symlink_to(tmp_path)

        golden = snapshot_directory(GOLDEN.snapshot_id)
        store.path(golden / "notes").write_bytes(b"notes")
        store.path(manifest_path(GOLDEN.snapshot_id, RUN_ID)).write_bytes(b"")
        for digit, data in (("1", b"not a lock"), ("2", MINIMAL), ("3", None)):
            store.directories(snapshot_directory(odd(digit)))
            if data is not None:
                store.path(snapshot_lock_path(odd(digit))).write_bytes(data)
        store.directories(snapshot_directory(odd("4")))
        store.path(snapshot_lock_path(odd("4"))).symlink_to(tmp_path / "lock")
        store.path(snapshot_directory(odd("5"))).write_bytes(b"a file")
        store.path("snapshots/notes").write_bytes(b"notes")

        rebuilt = await store.rebuild(verify_table=tables.verify)

        reasons = [
            (table_directory(good.digest) / "notes", SkipReason.UNEXPECTED),
            (table_path(corrupted.digest), SkipReason.TABLE_INVALID),
            (table_path(unknown.digest), SkipReason.MISSING),
            (table_path(odd("a")), SkipReason.MISSING),
            (table_path(odd("b")), SkipReason.NOT_A_FILE),
            (table_directory(odd("c")), SkipReason.NOT_A_DIRECTORY),
            (table_directory(odd("d")), SkipReason.LINK),
            (PurePosixPath("tables/notes"), SkipReason.UNEXPECTED),
            (golden / "notes", SkipReason.UNEXPECTED),
            (snapshot_lock_path(odd("1")), SkipReason.LOCK_INVALID),
            (snapshot_lock_path(odd("2")), SkipReason.MISPLACED),
            (snapshot_lock_path(odd("3")), SkipReason.MISSING),
            (snapshot_lock_path(odd("4")), SkipReason.LINK),
            (snapshot_directory(odd("5")), SkipReason.NOT_A_DIRECTORY),
            (PurePosixPath("snapshots/notes"), SkipReason.UNEXPECTED),
        ]
        skipped = tuple(
            sorted(
                (Skipped(path=path, reason=reason) for path, reason in reasons),
                key=lambda entry: entry.path,
            )
        )
        assert rebuilt == Rebuilt(
            indexed=0, record_sets=1, snapshots=1, skipped=skipped
        )
        assert store.rows("record_sets") == [
            (
                good.digest,
                good.name,
                good.records,
                good.root_sha256,
                good.license_root_sha256,
                good.schema_sha256,
            )
        ]
        assert [row[0] for row in store.rows("snapshots")] == [GOLDEN.snapshot_id]
        # The snapshot keeps every pair, the skipped tables' included.
        pairs = store.rows("snapshot_record_sets")
        assert len(pairs) == 9
        assert (GOLDEN.snapshot_id, corrupted.digest) in pairs


@pytest.mark.anyio
async def test_a_lock_past_the_readers_cap_is_skipped(tmp_path: Path) -> None:
    """A lock longer than the strict reader takes is read no further, and skipped."""
    async with opened_store(tmp_path) as store:
        snapshot_id = "sha256:" + "6" * 64
        store.directories(snapshot_directory(snapshot_id))
        path = store.path(snapshot_lock_path(snapshot_id))
        path.write_bytes(b" " * (MAX_LOCK_SIZE + 1))
        rebuilt = await store.rebuild()
    skipped = Skipped(
        path=snapshot_lock_path(snapshot_id), reason=SkipReason.LOCK_INVALID
    )
    assert rebuilt == Rebuilt(indexed=0, record_sets=0, snapshots=0, skipped=(skipped,))


@pytest.mark.anyio
async def test_a_verifier_that_returns_another_table_ends_the_rebuild(
    tmp_path: Path,
) -> None:
    """A record of another table than the one asked about is a defect; nothing moves."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        first, second, *_ = table_records(GOLDEN.lock)
        tables = tables_of(store)
        tables.write(first)
        blobs = store.rows("blobs")

        async def another(digest: str) -> TableRecord | None:
            await tables.verify(digest)
            return second

        message = (
            "the table's verifier returned the record of another table than the one"
            " under the digest that it was given"
        )
        with raises_exactly(InternalError, message):
            await store.rebuild(verify_table=another)
        assert store.tmp() == []
        assert store.rows("blobs") == blobs
        assert store.rows("record_sets") == []


SKIPPED_ERRORS = [
    TableUnreadableError,
    IndexLockMismatchError,
    UnsortedIndexError,
    DuplicateRecordIdError,
    InvalidRecordValueError,
]
"""Integrity and data errors of a table's verification, each of which skips it."""


@pytest.mark.anyio
@pytest.mark.parametrize("error", SKIPPED_ERRORS, ids=lambda error: error.code)
async def test_a_table_that_fails_its_verification_is_skipped(
    tmp_path: Path, error: type[ProvsnapError]
) -> None:
    """An integrity or data error skips the one table, and the others get rows."""
    async with opened_store(tmp_path) as store:
        good, bad, *_ = table_records(GOLDEN.lock)
        tables = tables_of(store)
        tables.write(good)
        tables.write(bad)

        async def verify(digest: str) -> TableRecord | None:
            if digest == bad.digest:
                msg = f"the table of {digest} fails its verification"
                raise error(msg)
            return await tables.verify(digest)

        rebuilt = await store.rebuild(verify_table=verify)

        skipped = Skipped(path=table_path(bad.digest), reason=SkipReason.TABLE_INVALID)
        assert rebuilt == Rebuilt(
            indexed=0, record_sets=1, snapshots=0, skipped=(skipped,)
        )
        assert [row[0] for row in store.rows("record_sets")] == [good.digest]
        assert store.check() == []


STOPPING_ERRORS = [StoreUnusableError, IoFailedError]
"""Store errors of a table's verification, each of which ends the rebuild."""


@pytest.mark.anyio
@pytest.mark.parametrize("error", STOPPING_ERRORS, ids=lambda error: error.code)
async def test_a_store_error_of_a_verifier_ends_the_rebuild(
    tmp_path: Path, error: type[ProvsnapError]
) -> None:
    """A store that cannot be read ends the rebuild with exit 7, and nothing moves."""
    async with opened_store(tmp_path) as store:
        await store.blobs_with_rows()
        (table, *_) = table_records(GOLDEN.lock)
        tables = tables_of(store)
        tables.write(table)
        blobs = store.rows("blobs")

        async def failing(digest: str) -> TableRecord | None:
            msg = f"the table of {digest} cannot be read"
            raise error(msg)

        caught: list[ProvsnapError] = []
        message = f"the table of {table.digest} cannot be read"
        with raises_exactly(error, message):
            try:
                await store.rebuild(verify_table=failing)
            except ProvsnapError as raised:
                caught.append(raised)
                raise
        assert caught[0].exit_code == 7
        assert store.tmp() == []
        assert store.rows("blobs") == blobs
        assert store.rows("record_sets") == []


@pytest.mark.anyio
async def test_a_verifier_that_is_not_callable_is_misuse(tmp_path: Path) -> None:
    """A mapping in place of the verifier is refused before the store lock."""
    async with opened_store(tmp_path) as store:
        start = len(store.disk.calls)
        message = "expected a callable that verifies a table, not dict"
        with raises_exactly(InternalError, message):
            await store.rebuild(verify_table=untyped({}))
        assert store.disk.calls[start:] == []


# A stop at each step of the move, in the test's process.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("step", "name", "nth", "after", "placed"),
    [
        (Step.REMOVE, WAL, 1, False, False),
        (Step.REMOVE, SHM, 1, False, False),
        (Step.REMOVE, JOURNAL, 1, False, False),
        (Step.SYNC, "store", 1, False, False),
        (Step.SYNC, "store", 1, True, False),
        (Step.RENAME, NEW_CATALOG, 1, False, False),
        (Step.RENAME, NEW_CATALOG, 1, True, True),
        (Step.SYNC, "store", 2, False, True),
        (Step.SYNC, "store", 2, True, True),
    ],
    ids=[
        "before-wal",
        "before-shm",
        "before-journal",
        "before-first-root-sync",
        "after-first-root-sync",
        "before-rename",
        "after-rename",
        "before-last-root-sync",
        "after-last-root-sync",
    ],
)
async def test_a_stop_at_each_step_of_the_move_leaves_one_whole_catalog(  # noqa: PLR0913 - one step of the move, as the parameters name it
    tmp_path: Path, step: Step, name: str, nth: int, *, after: bool, placed: bool
) -> None:
    """Stopped at any step, the store holds the old catalog, log merged, or the new."""
    async with opened_store(tmp_path) as store:
        alpha, beta, _ = await store.blobs_with_rows()
        forget_in_the_log(store.location, alpha)
        store.disk.on(step, Stop(), nth=nth, match=name, after=after)
        with pytest.raises(Stopped):
            await store.rebuild()
    assert witness(tmp_path / "store", Temporary.CATALOG) == []
    async with opened_store(tmp_path) as later:
        async with later.catalog() as catalog:
            assert await catalog.blob(alpha) is None
            assert await catalog.blob(beta) is not None
            encodings = await catalog.encodings(beta)
        assert (encodings == frozenset()) is placed
        assert later.tmp() == ([] if placed else [NEW_CATALOG])
        assert later.check(Temporary.CATALOG) == []


# A kill with `SIGKILL` after a killed `gc`, in child processes.

CHILD = textwrap.dedent(
    """
    import os
    import random
    import sys
    from datetime import datetime
    from pathlib import Path

    import anyio

    from fakes.clock import FakeClock
    from fakes.disk import Kill, ScriptedDisk, Step
    from provsnap._store.disk import Access, StoreRoot, SystemDisk
    from provsnap._store.maintenance import collect_garbage, rebuild_catalog

    operation, location, step, name, when, wall, seed = sys.argv[1:]
    disk = ScriptedDisk(SystemDisk())
    disk.on(Step(step), Kill(), match=name, after=when == "after")


    async def nothing():
        return frozenset()


    async def no_table(digest):
        return None


    async def main() -> None:
        root = StoreRoot.open(disk, Path(location), Access(user=os.geteuid()))
        clock = FakeClock(wall=datetime.fromisoformat(wall))
        if operation == "gc":
            await collect_garbage(
                root, Path(location), referenced=nothing, clock=clock
            )
        else:
            source = random.Random(int(seed))
            await rebuild_catalog(
                root,
                Path(location),
                clock=clock,
                source=source,
                verify_table=no_table,
            )


    anyio.run(main)
    """
)


def _environment() -> dict[str, str]:
    # This process's environment, with the tests and the package first on
    # the path.
    return environment_with_paths(REPOSITORY / "tests", REPOSITORY / "src")


def kill_at(
    operation: str, location: Path, step: Step, name: str, *, after: bool
) -> None:
    """Run `gc` or the rebuild in a child process that is killed at one call.

    Args:
        operation: `gc` or `rebuild`.
        location: The store's root.
        step: The call.
        name: The name that the call reaches.
        after: Whether the kill comes once the call has returned.
    """
    arguments = [
        operation,
        str(location),
        step,
        name,
        "after" if after else "before",
        NOW.isoformat(),
        str(REBUILD_SEED),
    ]
    child = subprocess.run(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-c", CHILD, *arguments],
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=WAIT,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr


def test_a_child_of_the_maintenance_keeps_the_network_guard() -> None:
    """A child that `gc` or the rebuild runs in keeps the session's path."""
    assert installs_the_guard(_environment())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("step", "name", "after", "placed"),
    [
        (Step.REMOVE, SHM, False, False),
        (Step.RENAME, NEW_CATALOG, False, False),
        (Step.RENAME, NEW_CATALOG, True, True),
    ],
    ids=["after-wal", "before-rename", "after-rename"],
)
async def test_a_killed_rebuild_after_a_killed_gc_brings_back_no_row(
    tmp_path: Path, step: Step, name: str, *, after: bool, placed: bool
) -> None:
    """A `gc` killed after its commit, then a killed rebuild, bring back no row."""
    async with opened_store(tmp_path) as store:
        alpha, beta, gamma = await store.blobs_with_rows()
        for raw in (beta, gamma):
            os.utime(store.path(blob_path(raw)), ns=(NOW_NS, NOW_NS))
        os.utime(store.path(blob_path(alpha)), ns=(OLD, OLD))
    location = tmp_path / "store"
    removal = blob_path(alpha).name
    await to_thread.run_sync(
        partial(kill_at, "gc", location, Step.REMOVE, removal, after=True)
    )
    assert (location / WAL).stat().st_size > 0
    await to_thread.run_sync(
        partial(kill_at, "rebuild", location, step, name, after=after)
    )
    assert witness(location, Temporary.CATALOG) == []
    async with opened_store(tmp_path) as later:
        assert not later.path(blob_path(alpha)).exists()
        async with later.catalog() as catalog:
            assert await catalog.blob(alpha) is None
            assert await catalog.blob(beta) is not None
            encodings = await catalog.encodings(beta)
        assert (encodings == frozenset()) is placed
        assert later.check(Temporary.CATALOG) == []

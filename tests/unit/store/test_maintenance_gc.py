# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the removals of `gc`, `provsnap._store.maintenance.collect_garbage`.

`gc` holds the store lock exclusively, lists the store, lets the pure rule
of `provsnap._store.gc` select what goes, and removes each blob's rows
before its file (ADR 0080). The tests build a store on the system's disk in
a temporary directory, through the store's own file rules and catalog, and
age its files with `os.utime`. The wall-clock time comes from the fake
clock, so no verdict depends on the time of day. The independent store
checker of `tests/storecheck/` reads the store after each operation. A kill
at each step of a removal runs in a child process, which a scripted disk
ends with `SIGKILL`, since a killed process keeps its catalog's write-ahead
log as a stop inside the test's process could not.
"""

import errno
import gzip
import hashlib
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath

import pytest
from anyio import to_thread
from exact_errors import raises_exactly, untyped
from lock_v1_vectors import load_vectors

from fakes.clock import FakeClock
from fakes.disk import Fail, Run, ScriptedDisk, Step, Stopped
from fault.server import environment_with_paths, installs_the_guard
from provsnap._core.artifacts import content_sha256
from provsnap._core.errors import InternalError
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
)
from provsnap._store.catalog import SqliteCatalog
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import (
    IoFailedError,
    StoreLockedError,
    StoreUnusableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.gc import GRACE_PERIOD
from provsnap._store.layout import (
    TemporaryKind,
    blob_path,
    journal_path,
    manifest_name,
    manifest_path,
    run_directory,
    snapshot_directory,
    snapshot_lock_path,
    temporary_path,
)
from provsnap._store.lock import exclusive_lock, shared_lock
from provsnap._store.maintenance import Collected, collect_garbage
from provsnap._store.snapshots import manifest_rows, referenced_blobs, write_snapshot
from storecheck import Rule, Temporary, check_store

REPOSITORY = Path(__file__).resolve().parents[3]
SEED = 20261203
NOW = datetime(2026, 12, 3, 10, 15, tzinfo=UTC)
SECOND = 1_000_000_000
OLD = int((NOW - GRACE_PERIOD - timedelta(days=1)).timestamp()) * SECOND
"""A modification time a day older than the grace period."""

RECENT = int((NOW - timedelta(days=1)).timestamp()) * SECOND
"""A modification time a day before now, well inside the grace period."""

HELD = (
    "another provsnap process holds the store's store.lock, so the store cannot be"
    " held exclusively; try again once no other provsnap process uses it"
)
"""The whole message of `store.locked` when a run holds the store."""

RUN_ID = "20261101T101500Z-1a2b3c4d"
SNAPSHOT_ID = "sha256:" + "5" * 64
KEY = "sha256:" + "1" * 64
FINAL = "sha256:" + "2" * 64
ETAG = '"v1"'
WAIT = 120.0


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


async def nothing() -> frozenset[str]:
    """Read the referenced set of a store that holds no snapshot.

    Returns:
        No digest.
    """
    return frozenset()


@dataclass
class Store:
    """A store on the system's disk, open through a scripted disk."""

    location: Path
    disk: ScriptedDisk
    root: StoreRoot
    files: StoreFiles
    clock: FakeClock

    def path(self, below: PurePosixPath) -> Path:
        """Give the absolute path of an entry below the root.

        Args:
            below: The entry's path below the root.

        Returns:
            Its absolute path.
        """
        return self.location.joinpath(*below.parts)

    def directories(self, below: PurePosixPath) -> None:
        """Make each missing directory down to one below the root, with mode 0700.

        Args:
            below: The directory's path below the root.
        """
        here = self.location
        for part in below.parts:
            here /= part
            if not here.exists():
                here.mkdir()
                here.chmod(0o700)

    def age(self, below: PurePosixPath, modified_ns: int) -> None:
        """Set an entry's modification time, without following a link.

        Args:
            below: The entry's path below the root.
            modified_ns: The time, in nanoseconds since the epoch.
        """
        os.utime(self.path(below), ns=(modified_ns, modified_ns), follow_symlinks=False)

    async def blob(self, data: bytes, modified_ns: int) -> str:
        """Store a blob's file through the store's four steps, and age it.

        Args:
            data: Its bytes.
            modified_ns: Its modification time.

        Returns:
            Its raw digest.
        """
        raw = await to_thread.run_sync(partial(write_blob, self.files, data))
        self.age(blob_path(raw), modified_ns)
        return raw

    async def temporary(self, kind: TemporaryKind, modified_ns: int) -> str:
        """Make a temporary file in `tmp/`, closed, and age it.

        Args:
            kind: What it holds.
            modified_ns: Its modification time.

        Returns:
            Its name.
        """
        name = await to_thread.run_sync(partial(write_temporary, self.files, kind))
        self.age(temporary_path(name), modified_ns)
        return name

    @asynccontextmanager
    async def catalog(self) -> AsyncGenerator[SqliteCatalog]:
        """Open the store's catalog, and close it afterward.

        Yields:
            The open catalog.
        """
        catalog = await SqliteCatalog.open(self.root, self.location, clock=self.clock)
        async with catalog:
            yield catalog

    async def collect(
        self, *referenced: str, grace: timedelta = GRACE_PERIOD
    ) -> Collected:
        """Run `gc` on the store.

        Args:
            referenced: The digests that snapshots reference.
            grace: The grace period.

        Returns:
            What `gc` removed.
        """

        async def snapshots_reference() -> frozenset[str]:
            return frozenset(referenced)

        return await collect_garbage(
            self.root,
            self.location,
            referenced=snapshots_reference,
            clock=self.clock,
            grace=grace,
        )

    def rows(self, table: str) -> list[tuple[object, ...]]:
        """Read every row of one of the catalog's tables, with no catalog open.

        Args:
            table: The table's name.

        Returns:
            Its rows, sorted.
        """
        return read_rows(self.location, table)

    def check(self, *temporaries: Temporary) -> list[str]:
        """Run the store checker over the store.

        Args:
            temporaries: The kinds of temporary file that `tmp/` may hold.

        Returns:
            Each violation, as a line.
        """
        return witness(self.location, *temporaries)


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


def write_temporary(files: StoreFiles, kind: TemporaryKind) -> str:
    """Make a temporary file of a kind, holding a few bytes, in a worker thread.

    Args:
        files: The store's file rules.
        kind: What it holds.

    Returns:
        Its name.
    """
    with files.create_temporary(kind) as temporary:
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
    assert table in {"blobs", "encodings", "partials", "revalidations"}
    path = location / "catalog.sqlite"
    with closing(sqlite3.connect(path, autocommit=True, timeout=0)) as connection:
        query = f"SELECT * FROM {table}"  # noqa: S608 - one of four fixed names
        return sorted(tuple(row) for row in connection.execute(query))


def partial_row(name: str) -> PartialRow:
    """Make the row of a partial file that a run kept.

    Args:
        name: The partial's name.

    Returns:
        Its row.
    """
    return PartialRow(
        name=name,
        request_key=KEY,
        length=100,
        etag=ETAG,
        last_modified=None,
        final_url_key=FINAL,
        created=NOW - timedelta(days=30),
    )


@asynccontextmanager
async def opened_store(
    tmp_path: Path, *, wall: datetime = NOW
) -> AsyncGenerator[Store]:
    """Open a new store with its directories, through a scripted system disk.

    Args:
        tmp_path: The test's temporary directory.
        wall: The fake clock's wall-clock time.

    Yields:
        The store, whose root is closed afterward unless a script stopped it.
    """
    location = tmp_path / "store"
    disk = ScriptedDisk(SystemDisk())
    root = StoreRoot.open(disk, location, Access(user=os.geteuid()))
    try:
        files = StoreFiles(root, random.Random(SEED))  # noqa: S311 - a seeded source, for names a test can foresee
        await to_thread.run_sync(partial(files.check_directories, create=True))
        yield Store(location, disk, root, files, FakeClock(wall=wall))
    finally:
        with suppress(Stopped):
            root.close()


async def make_run_and_snapshot(store: Store) -> tuple[PurePosixPath, PurePosixPath]:
    """Give the store an old journal and an old snapshot's lock.

    Args:
        store: The store.

    Returns:
        The journal's path and the snapshot lock's path.
    """

    def make() -> tuple[PurePosixPath, PurePosixPath]:
        root = store.root
        made: list[PurePosixPath] = []
        for directory, path, mode in (
            (run_directory(RUN_ID), journal_path(RUN_ID), 0o600),
            (snapshot_directory(SNAPSHOT_ID), snapshot_lock_path(SNAPSHOT_ID), 0o444),
        ):
            opened = root.directory(directory, create=True)
            assert opened is not None
            handle = root.create_file(opened.handle, path, mode)
            assert handle is not None
            root.write(handle, path, b"{}\n", 0)
            root.close_handle(handle, path)
            root.close_handle(opened.handle, directory)
            made.append(path)
        return made[0], made[1]

    journal, lock = await to_thread.run_sync(make)
    store.age(journal, OLD)
    store.age(lock, OLD)
    return journal, lock


@pytest.mark.anyio
async def test_gc_removes_old_unreferenced_blobs_and_old_temporaries(
    tmp_path: Path,
) -> None:
    """An old blob that nothing references goes, rows first; what is kept stays."""
    async with opened_store(tmp_path) as store:
        gone = await store.blob(b"old and unreferenced", OLD)
        kept = await store.blob(b"old and referenced", OLD)
        recent = await store.blob(b"recent and unreferenced", RECENT)
        packed = gzip.compress(b"old gzip, unreferenced", mtime=0)
        gone_gzip = await store.blob(packed, OLD)
        old_partial = await store.temporary(TemporaryKind.PARTIAL, OLD)
        new_partial = await store.temporary(TemporaryKind.PARTIAL, RECENT)
        old_put = await store.temporary(TemporaryKind.PUT, OLD)
        old_snapshot = await store.temporary(TemporaryKind.SNAPSHOT, OLD)
        old_catalog = await store.temporary(TemporaryKind.CATALOG, OLD)
        journal, lock = await make_run_and_snapshot(store)
        async with store.catalog() as catalog:
            for data, raw in (
                (b"old and unreferenced", gone),
                (b"old and referenced", kept),
                (b"recent and unreferenced", recent),
            ):
                await catalog.add_blob(
                    record(data),
                    ContentEncoding.IDENTITY,
                    revalidation=RevalidationRow(
                        request_key=digest(raw.encode()), raw_sha256=raw, etag=ETAG
                    ),
                )
            await catalog.add_blob(record(packed), ContentEncoding.GZIP)
            await catalog.add_blob(record(packed), ContentEncoding.IDENTITY)
            await catalog.put_partial(partial_row(old_partial))
            await catalog.put_partial(partial_row(new_partial))

        collected = await store.collect(kept)

        assert collected == Collected(
            blobs=tuple(sorted((gone, gone_gzip))),
            temporaries=tuple(
                sorted((old_partial, old_put, old_snapshot, old_catalog))
            ),
        )
        for raw in (gone, gone_gzip):
            assert not store.path(blob_path(raw)).exists()
        for raw in (kept, recent):
            assert store.path(blob_path(raw)).is_file()
        for name in (old_partial, old_put, old_snapshot, old_catalog):
            assert not store.path(temporary_path(name)).exists()
        assert store.path(temporary_path(new_partial)).is_file()
        assert store.path(journal).is_file()
        assert store.path(lock).is_file()
        assert [row[0] for row in store.rows("blobs")] == sorted((kept, recent))
        assert [row[0] for row in store.rows("encodings")] == sorted((kept, recent))
        assert {row[1] for row in store.rows("revalidations")} == {kept, recent}
        assert [row[0] for row in store.rows("partials")] == [new_partial]
        assert store.check(Temporary.PARTIAL) == []


@pytest.mark.anyio
async def test_a_blob_s_rows_are_gone_before_its_file(tmp_path: Path) -> None:
    """When a blob's file is removed, every row about the blob is gone."""
    seen: list[list[list[tuple[object, ...]]]] = []
    async with opened_store(tmp_path) as store:
        data = b"old and unreferenced"
        raw = await store.blob(data, OLD)
        async with store.catalog() as catalog:
            await catalog.add_blob(
                record(data),
                ContentEncoding.IDENTITY,
                revalidation=RevalidationRow(
                    request_key=KEY, raw_sha256=raw, etag=ETAG
                ),
            )

        def look() -> None:
            assert store.path(blob_path(raw)).is_file()
            seen.append(
                [store.rows(table) for table in ("blobs", "encodings", "revalidations")]
            )

        store.disk.on(Step.REMOVE, Run(look), match=blob_path(raw).name)
        assert await store.collect() == Collected(blobs=(raw,), temporaries=())
        assert store.check() == []
    assert seen == [[[], [], []]]


@pytest.mark.anyio
async def test_gc_fails_at_once_while_a_run_holds_the_store(tmp_path: Path) -> None:
    """With a run's shared lock held, `gc` is refused and every blob stays."""
    async with opened_store(tmp_path) as store:
        data = b"old and unreferenced"
        raw = await store.blob(data, OLD)
        name = await store.temporary(TemporaryKind.PUT, OLD)
        async with store.catalog() as catalog:
            await catalog.add_blob(record(data), ContentEncoding.IDENTITY)
        blobs = store.rows("blobs")
        notices: list[str] = []
        async with shared_lock(store.root, clock=store.clock, notice=notices.append):
            with raises_exactly(StoreLockedError, HELD):
                await store.collect()
            assert store.path(blob_path(raw)).is_file()
            assert store.path(temporary_path(name)).is_file()
        assert store.rows("blobs") == blobs
        assert notices == []
        assert store.check(Temporary.PUT) == []


@pytest.mark.anyio
async def test_gc_leaves_what_the_layout_does_not_name(tmp_path: Path) -> None:
    """Odd entries stay, a misplaced copy spares its blob, and no link is followed."""
    outside = tmp_path / "outside"
    outside.write_bytes(b"the user's own file")
    async with opened_store(tmp_path) as store:
        data = b"recent and unreferenced"
        recent = await store.blob(data, RECENT)
        async with store.catalog() as catalog:
            await catalog.add_blob(record(data), ContentEncoding.IDENTITY)
        hexadecimal = blob_path(recent).name
        misplaced = PurePosixPath("blobs", "sha256", "00", "00", hexadecimal)
        if hexadecimal.startswith("0000"):
            misplaced = PurePosixPath("blobs", "sha256", "ff", "ff", hexadecimal)
        store.directories(misplaced.parent)
        store.path(misplaced).write_bytes(data)
        store.path(misplaced).chmod(0o444)
        store.age(misplaced, OLD)
        linked = blob_path(digest(b"a link"))
        store.directories(linked.parent)
        store.path(linked).symlink_to(outside)
        store.age(linked, OLD)
        linked_partial = temporary_path("partial-" + "e" * 32)
        store.path(linked_partial).symlink_to(outside)
        store.age(linked_partial, OLD)
        stray = PurePosixPath("tmp", "notes.txt")
        store.path(stray).write_bytes(b"a stray file")
        store.age(stray, OLD)
        directory = temporary_path("put-" + "f" * 32)
        store.path(directory).mkdir(mode=0o700)
        store.age(directory, OLD)

        assert await store.collect() == Collected(blobs=(), temporaries=())

        for entry in (blob_path(recent), misplaced, stray):
            assert store.path(entry).is_file()
        for entry in (linked, linked_partial):
            assert store.path(entry).is_symlink()
        assert store.path(directory).is_dir()
        assert outside.read_bytes() == b"the user's own file"
        assert [row[0] for row in store.rows("blobs")] == [recent]
        found = {
            (violation.path, violation.rule)
            for violation in check_store(store.location, root_created=True)
        }
        assert found == {
            (str(misplaced), Rule.MISPLACED),
            (str(linked), Rule.LINK),
            (str(linked_partial), Rule.LINK),
            (str(stray), Rule.UNEXPECTED),
            (str(directory), Rule.KIND),
        }


@pytest.mark.anyio
@pytest.mark.parametrize("linked", ["blobs", "blobs/sha256", "tmp"])
async def test_a_link_in_place_of_a_store_directory_is_never_followed(
    tmp_path: Path, linked: str
) -> None:
    """A link at `blobs/`, `blobs/sha256/`, or `tmp/` is refused, its target kept."""
    outside = tmp_path / "outside"
    async with opened_store(tmp_path) as store:
        await store.blob(b"old and unreferenced", OLD)
        await store.temporary(TemporaryKind.PUT, OLD)
        async with store.catalog():
            pass
        place = store.path(PurePosixPath(linked))
        place.rename(outside)
        place.symlink_to(outside)
        kept = files_below(outside)
        assert kept != {}
        message = f"the store's {linked} is a link, which the store never follows"
        with raises_exactly(StoreUnusableError, message):
            await store.collect()
        assert files_below(outside) == kept
        assert place.is_symlink()
        assert link_violations(store.location) == {(linked, Rule.LINK)}


@pytest.mark.anyio
async def test_a_file_that_changed_since_the_listing_stays(tmp_path: Path) -> None:
    """A blob changed after `gc` listed it is not removed; its row went first."""
    async with opened_store(tmp_path) as store:
        data = b"old, then changed"
        raw = await store.blob(data, OLD)
        async with store.catalog() as catalog:
            await catalog.add_blob(record(data), ContentEncoding.IDENTITY)
        store.disk.on(
            Step.STATUS_AT,
            Run(partial(store.age, blob_path(raw), RECENT)),
            nth=2,
            match=blob_path(raw).name,
        )

        assert await store.collect() == Collected(blobs=(), temporaries=())

        assert store.path(blob_path(raw)).is_file()
        assert store.rows("blobs") == []
        assert store.check() == []


@pytest.mark.anyio
async def test_a_file_removed_since_the_listing_is_not_counted(tmp_path: Path) -> None:
    """A temporary that vanished after the listing is passed over."""
    async with opened_store(tmp_path) as store:
        name = await store.temporary(TemporaryKind.PUT, OLD)
        store.disk.on(
            Step.STATUS_AT,
            Run(store.path(temporary_path(name)).unlink),
            nth=2,
            match=name,
        )

        assert await store.collect() == Collected(blobs=(), temporaries=())
        assert store.check() == []


@pytest.mark.anyio
async def test_the_grace_period_is_the_caller_s(tmp_path: Path) -> None:
    """With no grace period, every file changed before now goes, and none after."""
    async with opened_store(tmp_path) as store:
        recent = await store.blob(b"recent", RECENT)
        future = await store.blob(
            b"changed after now", int(NOW.timestamp() + 60) * SECOND
        )
        name = await store.temporary(TemporaryKind.PUT, RECENT)

        collected = await store.collect(grace=timedelta(0))

        assert collected == Collected(blobs=(recent,), temporaries=(name,))
        assert store.path(blob_path(future)).is_file()
        assert store.check() == []


@pytest.mark.anyio
async def test_a_malformed_referenced_digest_removes_nothing(tmp_path: Path) -> None:
    """A referenced digest that is not a digest string is misuse, raised first."""
    async with opened_store(tmp_path) as store:
        data = b"old and unreferenced"
        raw = await store.blob(data, OLD)
        async with store.catalog() as catalog:
            await catalog.add_blob(record(data), ContentEncoding.IDENTITY)
        message = "each raw_sha256 that a snapshot references must be a digest string"
        with raises_exactly(InternalError, message):
            await store.collect("sha256:ABC")
        assert store.path(blob_path(raw)).is_file()
        assert [row[0] for row in store.rows("blobs")] == [raw]


@pytest.mark.anyio
async def test_gc_on_a_store_without_its_directories_removes_nothing(
    tmp_path: Path,
) -> None:
    """A store with no `blobs/` or `tmp/` yet has nothing to remove."""
    location = tmp_path / "store"
    root = StoreRoot.open(SystemDisk(), location, Access(user=os.geteuid()))
    try:
        collected = await collect_garbage(
            root, location, referenced=nothing, clock=FakeClock(wall=NOW)
        )
    finally:
        root.close()
    assert collected == Collected(blobs=(), temporaries=())
    assert sorted(path.name for path in location.iterdir()) == [
        "catalog.sqlite",
        "store.lock",
    ]


@pytest.mark.anyio
async def test_a_failed_removal_ends_gc_with_the_store_s_error(tmp_path: Path) -> None:
    """A removal that the system refuses fails `gc`, its row already gone."""
    async with opened_store(tmp_path) as store:
        data = b"old and unreferenced"
        raw = await store.blob(data, OLD)
        async with store.catalog() as catalog:
            await catalog.add_blob(record(data), ContentEncoding.IDENTITY)
        hexadecimal = blob_path(raw).name
        store.disk.on(Step.REMOVE, Fail(errno.EIO), match=hexadecimal)
        message = f"the store's {blob_path(raw).as_posix()} cannot be removed (EIO)"
        with raises_exactly(IoFailedError, message):
            await store.collect()
        assert store.path(blob_path(raw)).is_file()
        assert store.rows("blobs") == []
        assert store.check() == []
        # The store lock went with the failure, so the next `gc` runs.
        assert await store.collect() == Collected(blobs=(raw,), temporaries=())


# The referenced set, which a callable reads under the store lock.

MINIMAL = json.dumps(
    {vector["id"]: vector for vector in load_vectors()}["lock-minimal-snapshot-id"][
        "input"
    ]["lock"]
).encode()
"""A lock of the lock specification's vectors, with no record set."""

MINIMAL_ID = read_lock(MINIMAL).snapshot_id


def manifest_of(*raws: str) -> bytes:
    """Write a retrieval manifest whose rows list blobs, one line each.

    Args:
        raws: The `raw_sha256` of each row.

    Returns:
        The manifest's bytes.
    """
    return b"".join(json.dumps({"raw_sha256": raw}).encode() + b"\n" for raw in raws)


def lock_naming(manifest: bytes) -> bytes:
    """Write the minimal lock again, naming a retrieval manifest of this test's run.

    The snapshot ID does not cover `context`, so it stays the minimal lock's.

    Args:
        manifest: The manifest's bytes.

    Returns:
        The lock's bytes.
    """
    value = json.loads(MINIMAL)
    value["context"]["retrieval_manifest"] = {
        "name": manifest_name(RUN_ID),
        "rows": manifest_rows(manifest),
        "sha256": digest(manifest),
    }
    return (json.dumps(value, indent=2) + "\n").encode()


def parse(data: bytes) -> list[str]:
    """Read the blobs that a manifest lists, as the engine's parser would.

    Args:
        data: The manifest's bytes.

    Returns:
        The `raw_sha256` of each row.
    """
    return [str(json.loads(line)["raw_sha256"]) for line in data.splitlines()]


async def write_listing(store: Store, *raws: str) -> bytes:
    """Write a snapshot whose retrieval manifest lists blobs, as a run does.

    Args:
        store: The store.
        raws: The digests of the blobs that the manifest lists.

    Returns:
        The manifest's bytes.
    """
    manifest = manifest_of(*raws)
    store.directories(run_directory(RUN_ID))
    journal = store.path(journal_path(RUN_ID))
    journal.write_bytes(b"{}\n")
    journal.chmod(0o600)
    async with store.catalog() as catalog:
        await write_snapshot(
            store.files,
            catalog,
            lock_naming(manifest),
            manifest=manifest,
            run_id=RUN_ID,
        )
    return manifest


def reading(store: Store) -> Callable[[], Awaitable[frozenset[str]]]:
    """Give the callable that reads the store's referenced set.

    Args:
        store: The store.

    Returns:
        What reads the blobs that every manifest under `snapshots/` lists.
    """
    return partial(referenced_blobs, store.root, digests=parse)


@pytest.mark.anyio
async def test_gc_with_no_grace_keeps_what_a_written_snapshot_references(
    tmp_path: Path,
) -> None:
    """With a grace period of 0, only the blob that no manifest lists goes."""
    async with opened_store(tmp_path) as store:
        listed = await store.blob(b"listed in the manifest", RECENT)
        unlisted = await store.blob(b"listed nowhere", RECENT)
        manifest = await write_listing(store, listed)
        snapshot = store.path(snapshot_directory(MINIMAL_ID))
        before = files_below(snapshot)

        collected = await collect_garbage(
            store.root,
            store.location,
            referenced=reading(store),
            clock=store.clock,
            grace=timedelta(0),
        )

        assert collected == Collected(blobs=(unlisted,), temporaries=())
        assert store.path(blob_path(listed)).is_file()
        assert not store.path(blob_path(unlisted)).exists()
        assert files_below(snapshot) == before
        named = store.path(manifest_path(MINIMAL_ID, RUN_ID))
        assert named.read_bytes() == manifest
        assert store.check() == []


@pytest.mark.anyio
async def test_gc_reads_the_referenced_set_under_the_store_lock(
    tmp_path: Path,
) -> None:
    """The callable runs once, while `gc` holds the store lock, before the catalog."""
    async with opened_store(tmp_path) as store:
        kept = await store.blob(b"referenced", OLD)
        gone = await store.blob(b"unreferenced", OLD)
        calls: list[list[Step]] = []

        async def referenced() -> frozenset[str]:
            with raises_exactly(StoreLockedError, HELD):
                async with exclusive_lock(store.root):
                    pass
            calls.append([call.step for call in store.disk.calls])
            return frozenset({kept})

        collected = await collect_garbage(
            store.root, store.location, referenced=referenced, clock=store.clock
        )

        assert collected == Collected(blobs=(gone,), temporaries=())
        (steps,) = calls
        assert Step.LOCK in steps
        # Nothing of the catalog, or of `blobs/`, was read yet.
        assert Step.ENTRIES not in steps[steps.index(Step.LOCK) :]


@pytest.mark.anyio
async def test_gc_with_a_damaged_manifest_removes_nothing(tmp_path: Path) -> None:
    """A manifest that is not the lock's ends `gc` with exit 7, and every blob stays."""
    async with opened_store(tmp_path) as store:
        listed = await store.blob(b"listed in the manifest", OLD)
        unlisted = await store.blob(b"listed nowhere", OLD)
        name = await store.temporary(TemporaryKind.PUT, OLD)
        await write_listing(store, listed)
        below = manifest_path(MINIMAL_ID, RUN_ID)
        path = store.path(below)
        path.chmod(0o644)
        path.write_bytes(manifest_of(unlisted))
        message = (
            f"the store's {below.as_posix()} is not the retrieval manifest that"
            " snapshot.lock names, so the blobs that the snapshot references cannot"
            " be told"
        )
        caught: list[StoreUnusableError] = []
        with raises_exactly(StoreUnusableError, message):
            try:
                await collect_garbage(
                    store.root,
                    store.location,
                    referenced=reading(store),
                    clock=store.clock,
                    grace=timedelta(0),
                )
            except StoreUnusableError as error:
                caught.append(error)
                raise
        assert caught[0].exit_code == 7
        for raw in (listed, unlisted):
            assert store.path(blob_path(raw)).is_file()
        assert store.path(temporary_path(name)).is_file()


@pytest.mark.anyio
async def test_gc_with_a_manifest_over_the_bound_removes_nothing(
    tmp_path: Path,
) -> None:
    """A manifest larger than the cap ends `gc` with exit 7, and every blob stays."""
    async with opened_store(tmp_path) as store:
        listed = await store.blob(b"listed in the manifest", OLD)
        unlisted = await store.blob(b"listed nowhere", OLD)
        await write_listing(store, listed)
        below = manifest_path(MINIMAL_ID, RUN_ID)
        path = store.path(below)
        path.chmod(0o644)
        os.truncate(path, MAX_LOCK_SIZE + 1)
        message = (
            f"the store's {below.as_posix()} is larger than the {MAX_LOCK_SIZE}"
            " bytes of any retrieval manifest that provsnap writes, so the blobs"
            " that the snapshot references cannot be told"
        )
        caught: list[StoreUnusableError] = []
        with raises_exactly(StoreUnusableError, message):
            try:
                await collect_garbage(
                    store.root,
                    store.location,
                    referenced=reading(store),
                    clock=store.clock,
                    grace=timedelta(0),
                )
            except StoreUnusableError as error:
                caught.append(error)
                raise
        assert caught[0].exit_code == 7
        for raw in (listed, unlisted):
            assert store.path(blob_path(raw)).is_file()


@pytest.mark.anyio
async def test_a_referenced_set_that_is_not_callable_is_misuse(tmp_path: Path) -> None:
    """A collection in place of the callable is refused before the store lock."""
    async with opened_store(tmp_path) as store:
        raw = await store.blob(b"old and unreferenced", OLD)
        start = len(store.disk.calls)
        message = "expected a callable that reads the referenced set, not frozenset"
        with raises_exactly(InternalError, message):
            await collect_garbage(
                store.root,
                store.location,
                referenced=untyped(frozenset()),
                clock=store.clock,
            )
        assert store.disk.calls[start:] == []
        assert store.path(blob_path(raw)).is_file()


# A kill at each step of a removal, in a child process.

CHILD = textwrap.dedent(
    """
    import os
    import sys
    from datetime import datetime
    from pathlib import Path

    import anyio

    from fakes.clock import FakeClock
    from fakes.disk import Kill, ScriptedDisk, Step
    from provsnap._store.disk import Access, StoreRoot, SystemDisk
    from provsnap._store.maintenance import collect_garbage

    location, step, name, when, wall = sys.argv[1:]
    disk = ScriptedDisk(SystemDisk())
    disk.on(Step(step), Kill(), match=name, after=when == "after")


    async def nothing():
        return frozenset()


    async def main() -> None:
        root = StoreRoot.open(disk, Path(location), Access(user=os.geteuid()))
        await collect_garbage(
            root,
            Path(location),
            referenced=nothing,
            clock=FakeClock(wall=datetime.fromisoformat(wall)),
        )


    anyio.run(main)
    """
)


def _environment() -> dict[str, str]:
    # This process's environment, with the tests and the package first on
    # the path.
    return environment_with_paths(REPOSITORY / "tests", REPOSITORY / "src")


def kill_gc_at(location: Path, step: Step, name: str, *, after: bool) -> None:
    """Run `gc` in a child process that a scripted disk kills at one call.

    Args:
        location: The store's root.
        step: The call.
        name: The name that the call reaches.
        after: Whether the kill comes once the call has returned.
    """
    when = "after" if after else "before"
    child = subprocess.run(  # noqa: S603 - the interpreter itself, running fixed code
        [sys.executable, "-c", CHILD, str(location), step, name, when, NOW.isoformat()],
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=WAIT,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr


def test_a_child_of_gc_keeps_the_network_guard() -> None:
    """A child that `gc` runs in keeps the session's path, which installs the guard."""
    assert installs_the_guard(_environment())


@pytest.mark.anyio
@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
async def test_a_kill_inside_a_blob_s_removal_leaves_no_row_without_its_file(
    tmp_path: Path, *, after: bool
) -> None:
    """Killed as it removes a blob's file, `gc` has deleted the blob's rows first."""
    async with opened_store(tmp_path) as store:
        data = b"old and unreferenced"
        raw = await store.blob(data, OLD)
        kept = await store.blob(b"recent", RECENT)
        async with store.catalog() as catalog:
            await catalog.add_blob(
                record(data),
                ContentEncoding.IDENTITY,
                revalidation=RevalidationRow(
                    request_key=KEY, raw_sha256=raw, etag=ETAG
                ),
            )
            await catalog.add_blob(record(b"recent"), ContentEncoding.IDENTITY)
    name = blob_path(raw).name
    await to_thread.run_sync(
        partial(kill_gc_at, store.location, Step.REMOVE, name, after=after)
    )
    assert witness(store.location) == []
    async with opened_store(tmp_path) as later:
        assert later.path(blob_path(raw)).exists() is not after
        async with later.catalog() as catalog:
            assert await catalog.blob(raw) is None
            assert await catalog.encodings(raw) == frozenset()
            assert await catalog.revalidation(KEY) is None
            assert await catalog.blob(kept) is not None
        assert later.check() == []
        # The next `gc` removes again a file whose row went.
        expected = () if after else (raw,)
        collected = await later.collect()
        assert collected == Collected(blobs=expected, temporaries=())
        assert later.check() == []


@pytest.mark.anyio
@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
async def test_a_kill_inside_a_partial_s_removal_leaves_a_sound_store(
    tmp_path: Path, *, after: bool
) -> None:
    """Killed at the removal of a kept partial, `gc` has deleted its row first."""
    async with opened_store(tmp_path) as store:
        name = await store.temporary(TemporaryKind.PARTIAL, OLD)
        async with store.catalog() as catalog:
            await catalog.put_partial(partial_row(name))
    await to_thread.run_sync(
        partial(kill_gc_at, store.location, Step.REMOVE, name, after=after)
    )
    assert witness(store.location, Temporary.PARTIAL) == []
    async with opened_store(tmp_path) as later:
        assert later.path(temporary_path(name)).exists() is not after
        assert later.rows("partials") == []
        assert later.check(Temporary.PARTIAL) == []

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the run's store, and for the store opened for reading.

A run resolves the store's location (ADR 0078), and opens and checks its
root and directories (ADR 0073). It holds the store lock shared, and waits
for it behind `gc` or a rebuild, after one notice (ADR 0080). It opens the
catalog, the blob store, and its journal (ADR 0079). On every way out it
closes them in the reverse order, each bounded, and a close that fails is
raised after a run that returned and passed over after one that failed
(ADR 0009). The waits run on the fake clock's virtual time.

A store opened for reading opens only what exists: it makes no store, no
directory, and no catalog, opens no journal, and creates no temporary file.
It holds the store lock shared, and migrates the catalog that it opens.
"""

import contextlib
import errno
import json
import os
import random
import sqlite3
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import anyio.lowlevel
import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.disk import Fail, ScriptedDisk, Step
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._ports import Catalog, Clock, ContentEncoding, SnapshotCatalog
from provsnap._store.catalog import HISTORY, CatalogSettings, SqliteCatalog
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import IoFailedError, StoreLockedError, StoreUnusableError
from provsnap._store.journal import FORMAT_VERSION
from provsnap._store.layout import (
    HOME_VARIABLE,
    RUNS,
    SNAPSHOTS,
    TMP,
    TemporaryKind,
    is_run_id,
    journal_path,
    temporary_name,
)
from provsnap._store.lock import LOCK_RETRY, WAIT_NOTICE, exclusive_lock
from provsnap._store.store import (
    ReadStore,
    RunOptions,
    RunStore,
    open_read,
    open_run,
)
from storecheck import check_store

pytestmark = pytest.mark.anyio

SEED = 20261203


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
    location: Path
    source: random.Random = field(default_factory=lambda: random.Random(SEED))  # noqa: S311 - names, not secrets
    notices: list[str] = field(default_factory=list)

    def run(
        self, *, disk: Disk | None = None, clock: Clock | None = None
    ) -> AbstractAsyncContextManager[RunStore]:
        """Open one run on the store.

        Args:
            disk: The disk, the system's by default.
            clock: The clock, a fake one by default.

        Returns:
            The run's context.
        """
        return open_run(
            {HOME_VARIABLE: str(self.location)},
            platform="linux",
            home=self.base,
            access=Access(user=os.geteuid()),
            clock=clock or FakeClock(),
            source=self.source,
            notice=self.notices.append,
            options=RunOptions(disk=disk or SystemDisk()),
        )


def place_in(tmp_path: Path, *parts: str) -> Place:
    """Give a store's place below the test's own directory.

    Args:
        tmp_path: The test's own directory.
        *parts: The names below it, the store's root last.

    Returns:
        The place.
    """
    return Place(tmp_path, tmp_path.joinpath(*(parts or ("store",))))


def _open_descriptors() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


async def test_a_run_opens_the_store_where_the_environment_says(tmp_path: Path) -> None:
    """A new store has its directories, its lock, its catalog, and the run's journal."""
    place = place_in(tmp_path)
    async with place.run() as run:
        assert run.location == place.location
        assert is_run_id(run.run_id)
        assert run.journal.run_id == run.run_id
        assert run.journal.path == journal_path(run.run_id)
        for name in ("store.lock", "catalog.sqlite", "blobs/sha256", "tmp", "runs"):
            assert (place.location / name).exists()
        run_id = run.run_id
    assert place.location.stat().st_mode & 0o7777 == 0o700
    lines = (place.location / journal_path(run_id)).read_bytes().splitlines()
    header = json.loads(lines[0])
    assert (header["format_version"], header["run_id"]) == (FORMAT_VERSION, run_id)
    assert place.notices == []
    assert check_store(place.location, root_created=True) == []


async def test_the_default_location_is_in_the_users_data_directory(
    tmp_path: Path,
) -> None:
    """With no `PROVSNAP_HOME`, the store lies in the user's data directory."""
    async with open_run(
        {},
        platform="linux",
        home=tmp_path,
        access=Access(user=os.geteuid()),
        clock=FakeClock(),
        source=random.Random(SEED),  # noqa: S311 - names, not secrets
        notice=lambda notice: notice,
    ) as run:
        assert run.location == tmp_path / ".local" / "share" / "provsnap" / "store"
    assert (tmp_path / ".local" / "share" / "provsnap" / "store" / "tmp").is_dir()


async def test_a_relative_store_location_is_refused(tmp_path: Path) -> None:
    """A `PROVSNAP_HOME` that is not absolute is refused before anything is made."""
    message = (
        "PROVSNAP_HOME is not an absolute path, so where the store lies would depend"
        " on the working directory"
    )
    with raises_exactly(StoreUnusableError, message):
        async with open_run(
            {HOME_VARIABLE: "relative/store"},
            platform="linux",
            home=tmp_path,
            access=Access(user=os.geteuid()),
            clock=FakeClock(),
            source=random.Random(SEED),  # noqa: S311 - names, not secrets
            notice=lambda notice: notice,
        ):
            pass


async def test_a_new_root_is_made_durable_in_each_new_directory_above_it(
    tmp_path: Path,
) -> None:
    """The parent of the new root, and of each new directory above it, is synced."""
    disk = ScriptedDisk(SystemDisk())
    place = place_in(tmp_path, "upper", "lower", "store")
    async with place.run(disk=disk):
        pass
    synced = [call.name for call in disk.calls if call.step is Step.SYNC]
    # The syncs above the root come first, from the root's parent up to the
    # first directory that existed.
    assert synced[:3] == ["lower", "upper", tmp_path.name]
    assert check_store(place.location, root_created=True) == []
    again = ScriptedDisk(SystemDisk())
    async with place.run(disk=again):
        pass
    assert "lower" not in [call.name for call in again.calls if call.step is Step.SYNC]


async def test_a_directory_above_the_root_that_cannot_be_synced_fails_the_open(
    tmp_path: Path,
) -> None:
    """A failed sync above a new root fails the run, which leaves no descriptor open."""
    disk = ScriptedDisk(SystemDisk())
    disk.on(Step.SYNC, Fail(errno.EIO), match="upper")
    place = place_in(tmp_path, "upper", "store")
    before = _open_descriptors()
    with raises_exactly(
        IoFailedError, "a directory above the store's root cannot be synced (EIO)"
    ):
        async with place.run(disk=disk):
            pass
    assert _open_descriptors() == before


async def test_a_root_that_is_not_a_directory_is_refused(tmp_path: Path) -> None:
    """A file where the root should be is refused when it is opened."""
    place = place_in(tmp_path)
    place.location.write_bytes(b"not a directory")
    with raises_exactly(
        StoreUnusableError, "the store's root cannot be opened (ENOTDIR)"
    ):
        async with place.run():
            pass


async def test_a_run_waits_for_gc_and_goes_on_once_it_lets_go(tmp_path: Path) -> None:
    """A run that finds the store held exclusively notices once, waits, and goes on."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    clock = FakeClock()
    entered: list[float] = []
    released: list[float] = []
    root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
    try:

        async def collector() -> None:
            async with exclusive_lock(root):
                await clock.wait_until(1.0)
                released.append(clock.monotonic())

        async def run() -> None:
            async with place.run(clock=clock):
                entered.append(clock.monotonic())

        await clock.run_participants(collector, run)
    finally:
        root.close()
    assert place.notices == [WAIT_NOTICE]
    assert released == [1.0]
    assert entered[0] >= 1.0
    assert entered[0] - 1.0 < LOCK_RETRY + 1e-9


async def test_a_cancellation_ends_the_wait_for_the_store(tmp_path: Path) -> None:
    """A run that waits for the store lock is canceled at once, and leaves none open."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    clock = FakeClock()
    root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
    try:
        async with exclusive_lock(root):
            before = _open_descriptors()
            with anyio.CancelScope() as scope:

                async def run() -> None:
                    async with place.run(clock=clock):
                        pytest.fail("the run held the store that gc holds")

                async def canceller() -> None:
                    await clock.wait_until(1.0)
                    scope.cancel()

                await clock.run_participants(run, canceller)
            assert scope.cancelled_caught
            assert _open_descriptors() == before
    finally:
        root.close()
    assert place.notices == [WAIT_NOTICE]


async def test_gc_fails_at_once_while_a_run_holds_the_store(tmp_path: Path) -> None:
    """An exclusive holder of the store fails at once while a run holds it."""
    place = place_in(tmp_path)
    message = (
        "another provsnap process holds the store's store.lock, so the store cannot be"
        " held exclusively; try again once no other provsnap process uses it"
    )
    async with place.run():
        root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
        try:
            with raises_exactly(StoreLockedError, message):
                async with exclusive_lock(root):
                    pass
        finally:
            root.close()


class _RunFailedError(UpstreamError):
    """An upstream error that ends a run in a test."""


async def _root_closes(tmp_path: Path) -> int:
    # How many descriptors named as the root a run on a new store closes; the
    # catalog's checked open opens the root by its path too, so the root's own
    # descriptor is the last.
    disk = ScriptedDisk(SystemDisk())
    async with place_in(tmp_path, "counted", "store").run(disk=disk):
        pass
    return sum(call.step is Step.CLOSE and call.name == "store" for call in disk.calls)


async def test_a_close_that_fails_is_raised_after_a_run_that_returned(
    tmp_path: Path,
) -> None:
    """A root that cannot be closed fails a run that returned."""
    disk = ScriptedDisk(SystemDisk())
    disk.on(
        Step.CLOSE, Fail(errno.EIO), match="store", nth=await _root_closes(tmp_path)
    )
    with raises_exactly(IoFailedError, "the store's root cannot be closed (EIO)"):
        async with place_in(tmp_path).run(disk=disk):
            pass


async def test_a_close_that_fails_after_a_failed_run_is_passed_over(
    tmp_path: Path,
) -> None:
    """After a failed run, a failure to close leaves the run's own error."""
    disk = ScriptedDisk(SystemDisk())
    disk.on(
        Step.CLOSE, Fail(errno.EIO), match="store", nth=await _root_closes(tmp_path)
    )
    with pytest.raises(ExceptionGroup) as caught:
        await failed_run(place_in(tmp_path), disk)
    assert [type(error) for error in caught.value.exceptions] == [_RunFailedError]


async def failed_run(place: Place, disk: Disk) -> None:
    """Run a run that ends by an error.

    Args:
        place: The store's place.
        disk: The store's disk.

    Raises:
        _RunFailedError: Always, from inside the run.
    """
    async with place.run(disk=disk):
        msg = "the test's run failed"
        raise _RunFailedError(msg, status=503)


@pytest.mark.parametrize("ending", ["return", "error", "cancellation"])
async def test_every_way_out_leaves_the_store_at_rest(
    tmp_path: Path, ending: str
) -> None:
    """Whatever ends a run, its store is at rest afterward, with no file in `tmp/`."""
    place = place_in(tmp_path)
    with anyio.CancelScope() as scope, contextlib.suppress(_RunFailedError):
        async with place.run() as run:
            await run.blobs.put_body(b"a body\n", ContentEncoding.IDENTITY)
            if ending == "cancellation":
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            elif ending == "error":
                msg = "the test's run failed"
                raise _RunFailedError(msg, status=503)
    assert list((place.location / TMP).iterdir()) == []
    assert len(list((place.location / RUNS).iterdir())) == 1
    assert list((place.location / SNAPSHOTS).iterdir()) == []
    assert check_store(place.location, root_created=True) == []


# The run's parts for the engine.


async def test_a_run_exposes_its_files_and_one_catalog_of_both_ports(
    tmp_path: Path,
) -> None:
    """The run's files are its blob store's, and its catalog serves both ports."""
    async with place_in(tmp_path).run() as run:
        assert run.files is run.blobs.files
        assert type(run.catalog) is SqliteCatalog
        assert run.blobs.catalog is run.catalog
        blobs: Catalog = run.catalog
        snapshots: SnapshotCatalog = run.catalog
        assert await blobs.revalidation("sha256:" + "1" * 64) is None
        assert await snapshots.snapshot("sha256:" + "1" * 64) is None


# A store opened for reading.


def read_in(
    place: Place, *, disk: Disk | None = None
) -> AbstractAsyncContextManager[ReadStore]:
    """Open a place's store for reading only.

    Args:
        place: The store's place.
        disk: The disk, the system's by default.

    Returns:
        The store's context.
    """
    return open_read(
        {HOME_VARIABLE: str(place.location)},
        platform="linux",
        home=place.base,
        access=Access(user=os.geteuid()),
        clock=FakeClock(),
        notice=place.notices.append,
        options=RunOptions(disk=disk or SystemDisk()),
    )


def tree(directory: Path) -> dict[str, bytes | None]:
    """Read every entry below a directory, a file's bytes and a directory's name.

    Args:
        directory: The directory.

    Returns:
        Each file's bytes, or `None` for a directory, by its path below it.
    """
    return {
        path.relative_to(directory).as_posix(): (
            None if path.is_dir() else path.read_bytes()
        )
        for path in sorted(directory.rglob("*"))
    }


@dataclass
class _Recording:
    """A source of random bits that records how many bits each draw asks for."""

    drawn: list[int] = field(default_factory=list)

    def getrandbits(self, k: int, /) -> int:
        """Give zero, and record the draw.

        Args:
            k: The number of bits.

        Returns:
            Zero.
        """
        self.drawn.append(k)
        return 0


async def test_a_missing_store_is_opened_for_reading_as_absent(tmp_path: Path) -> None:
    """With no root, every part is absent, and nothing is made."""
    place = place_in(tmp_path, "upper", "store")
    async with read_in(place) as read:
        assert read == ReadStore(
            location=place.location, files=None, catalog=None, blobs=None
        )
    assert tree(tmp_path) == {}
    assert place.notices == []


async def test_a_store_without_a_catalog_is_opened_for_reading_without_one(
    tmp_path: Path,
) -> None:
    """A root with no catalog gives the files only; no catalog or directory is made."""
    place = place_in(tmp_path)
    place.location.mkdir(mode=0o700)
    async with read_in(place) as read:
        assert read.location == place.location
        assert read.files is not None
        assert (read.catalog, read.blobs) == (None, None)
    # The store lock is the one file that a read makes, to hold it shared.
    assert tree(place.location) == {"store.lock": b""}


async def test_a_store_opened_for_reading_writes_nothing(tmp_path: Path) -> None:
    """Opening, reading a blob, and closing leave every file and row as they were.

    No journal, blob, partial, temporary, or snapshot is written.
    """
    place = place_in(tmp_path)
    async with place.run() as run:
        promoted = await run.blobs.put_body(b"a body\n", ContentEncoding.IDENTITY)
    raw = promoted.blob.raw_sha256
    before = tree(place.location)
    async with read_in(place) as read:
        assert read.blobs is not None
        assert read.catalog is not None
        assert await read.blobs.has_blob(raw)
        chunks = read.blobs.read_blob(raw)
        assert b"".join([chunk async for chunk in chunks]) == b"a body\n"
    assert tree(place.location) == before
    assert check_store(place.location, root_created=True) == []


async def test_a_store_opened_for_reading_creates_no_temporary_file(
    tmp_path: Path,
) -> None:
    """A blob cannot be put through a store opened for reading; `tmp/` stays empty."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    recording = _Recording()
    temporary_name(TemporaryKind.PUT, recording)
    (bits,) = recording.drawn
    message = (
        f"a store opened for reading creates no temporary file ({bits} bits drawn)"
    )
    async with read_in(place) as read:
        assert read.blobs is not None
        with raises_exactly(InternalError, message):
            await read.blobs.put_body(b"a body\n", ContentEncoding.IDENTITY)
    assert list((place.location / TMP).iterdir()) == []


async def test_a_store_opened_for_reading_holds_the_store_lock_shared(
    tmp_path: Path,
) -> None:
    """While it is open, `gc` fails at once, and a run opens beside it."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    message = (
        "another provsnap process holds the store's store.lock, so the store cannot be"
        " held exclusively; try again once no other provsnap process uses it"
    )
    async with read_in(place):
        root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
        try:
            with raises_exactly(StoreLockedError, message):
                async with exclusive_lock(root):
                    pass
        finally:
            root.close()
        async with place.run():
            pass
    assert place.notices == []


async def test_a_catalog_opened_for_reading_is_migrated(tmp_path: Path) -> None:
    """A catalog of version 1 is migrated to this provsnap's version, its rows kept."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    (place.location / "catalog.sqlite").unlink()
    root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
    try:
        old = await SqliteCatalog.open(
            root,
            place.location,
            clock=FakeClock(),
            settings=CatalogSettings(history=HISTORY[:1]),
        )
        async with old:
            pass
    finally:
        root.close()
    assert _user_version(place.location) == 1
    async with read_in(place) as read:
        assert read.catalog is not None
        assert await read.catalog.snapshot("sha256:" + "1" * 64) is None
    assert _user_version(place.location) == len(HISTORY)


def _user_version(location: Path) -> int:
    path = location / "catalog.sqlite"
    with contextlib.closing(sqlite3.connect(path, autocommit=True)) as connection:
        ((version,),) = connection.execute("PRAGMA user_version")
    return int(version)


async def test_a_root_that_is_not_a_directory_is_refused_for_reading(
    tmp_path: Path,
) -> None:
    """A file where the root should be is refused, and left as it was."""
    place = place_in(tmp_path)
    place.location.write_bytes(b"not a directory")
    with raises_exactly(
        StoreUnusableError, "the store's root cannot be opened (ENOTDIR)"
    ):
        async with read_in(place):
            pass
    assert place.location.read_bytes() == b"not a directory"


async def test_a_store_opened_for_reading_closes_every_descriptor(
    tmp_path: Path,
) -> None:
    """On every way out, the root and the catalog are closed."""
    place = place_in(tmp_path)
    async with place.run():
        pass
    before = _open_descriptors()
    with contextlib.suppress(_RunFailedError):
        async with read_in(place):
            msg = "the test's read failed"
            raise _RunFailedError(msg, status=503)
    assert _open_descriptors() == before

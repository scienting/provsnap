# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the one writer of a snapshot's directory, and its readers.

The writer stores a lock only when the strict lock reader accepts its
bytes, under a directory named by the snapshot ID's 64 hexadecimal digits,
in the four steps of ADR 0037, read-only. A refusal is a defect in
provsnap, exit 1 (ADR 0082), and so is a retrieval manifest whose bytes are
not the ones that the read-back lock names. The manifest is placed first,
then the lock, then the link to the run's journal, and then the snapshot's
rows. An existing `snapshot.lock` of the same ID is kept only when the
reader accepts it with that ID, and replaced otherwise; a later run's
manifest is added beside the first's. Each successful run's journal is
linked from the snapshot's directory by a hard link, which outlives the
run's own directory (ADR 0079).

The readers give `gc` the blobs that every manifest under `snapshots/`
lists, through a parser that the test passes, and fail with
`store.unusable` on a lock or manifest that cannot be read.

The independent store checker of `tests/storecheck/` reads each store that
the writer leaves, and each that a kill leaves, before any open by provsnap.
"""

import errno
import json
import os
import random
import shutil
import threading
from collections.abc import Generator, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from anyio import to_thread
from exact_errors import raises_exactly, untyped
from golden.builder import Golden, build
from lock_v1_vectors import load_vectors

from fakes.clock import FakeClock
from fakes.disk import Call, Fail, Match, Run, ScriptedDisk, Step, Stop, Stopped
from provsnap._core.canonical import digest, licensing_id
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._core.lock import RetrievalManifest
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._ports import SnapshotRow, TableRecord
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import (
    ManifestMismatchError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.layout import (
    HOME_VARIABLE,
    SNAPSHOTS,
    journal_path,
    manifest_name,
    manifest_path,
    snapshot_journal_path,
    snapshot_lock_path,
)
from provsnap._store.snapshots import (
    WrittenSnapshot,
    manifest_agrees,
    manifest_rows,
    read_manifest,
    read_whole,
    referenced_blobs,
    snapshot_row,
    write_snapshot,
)
from provsnap._store.store import RunOptions, RunStore, open_run
from storecheck import Temporary, check_store

pytestmark = pytest.mark.anyio

SEED = 20261203
BY_ID = {vector["id"]: vector for vector in load_vectors()}
MINIMAL = json.dumps(BY_ID["lock-minimal-snapshot-id"]["input"]["lock"]).encode()
RUN_ID = "20261203T101500Z-1a2b3c4d"
X = "sha256:" + "1" * 64
Y = "sha256:" + "2" * 64
Z = "sha256:" + "3" * 64
OTHER_LICENSE_ROOT = "sha256:" + "4" * 64


@cache
def golden() -> Golden:
    """Build the golden lock of `tests/golden/` once.

    Returns:
        The golden lock.
    """
    return build()


def manifest_of(*digests: str) -> bytes:
    """Write a retrieval manifest that lists blobs, one line each.

    The writer reads no row, so a row here holds only its blob's digest.

    Args:
        digests: The `raw_sha256` of each row.

    Returns:
        The manifest's bytes.
    """
    lines = (json.dumps({"raw_sha256": raw}, separators=(",", ":")) for raw in digests)
    return "".join(f"{line}\n" for line in lines).encode()


MANIFEST = manifest_of(X, Y)


def variant(  # noqa: PLR0913 - each part of the lock that a test changes, as a keyword
    base: bytes,
    *,
    manifest: bytes | None,
    run_id: str = RUN_ID,
    name: str | None = None,
    rows: int | None = None,
    license_root: str | None = None,
) -> bytes:
    """Write a lock of the same snapshot that names a retrieval manifest, or none.

    Neither ID covers `context`, so the snapshot ID stays the base's.

    Args:
        base: The lock's bytes.
        manifest: The manifest's bytes, whose digest and count of rows the
            lock records, or `None` for a lock that names none.
        run_id: The run whose manifest's name the lock records.
        name: Another name to record, or `None` for the run's manifest's.
        rows: Another count of rows to record, or `None` for the manifest's.
        license_root: Another license root for the first record set, with
            the licensing ID computed again, or `None` to keep the base's.

    Returns:
        The lock's bytes.
    """
    value = json.loads(base)
    value["context"]["retrieval_manifest"] = (
        None
        if manifest is None
        else {
            "name": name or manifest_name(run_id),
            "rows": manifest_rows(manifest) if rows is None else rows,
            "sha256": digest(manifest),
        }
    )
    if license_root is not None:
        value["licensing"]["record_sets"][0]["license_root_sha256"] = license_root
        value["licensing_id"] = licensing_id(value["licensing"])
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def parse(data: bytes) -> list[str]:
    """Read the blobs that a manifest lists, as the engine's parser would.

    Args:
        data: The manifest's bytes.

    Returns:
        The `raw_sha256` of each row.

    Raises:
        ManifestMismatchError: If a line is not a row.
    """
    try:
        return [str(json.loads(line)["raw_sha256"]) for line in data.splitlines()]
    except (ValueError, KeyError, TypeError) as error:
        msg = "the retrieval manifest holds a line that is not a row"
        raise ManifestMismatchError(msg) from error


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
    source: random.Random = field(default_factory=lambda: random.Random(SEED))  # noqa: S311 - names, not secrets

    @property
    def location(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def run(self, disk: Disk | None = None) -> AbstractAsyncContextManager[RunStore]:
        """Open one run on the store.

        Args:
            disk: The disk, the system's by default.

        Returns:
            The run's context.
        """
        return open_run(
            {HOME_VARIABLE: str(self.location)},
            platform="linux",
            home=self.base,
            access=Access(user=os.geteuid()),
            clock=FakeClock(),
            source=self.source,
            notice=lambda notice: notice,
            options=RunOptions(disk=disk or SystemDisk()),
        )

    async def write(self, lock: bytes, manifest: bytes | None) -> str:
        """Write a snapshot in a run of its own, naming that run's manifest.

        Args:
            lock: The base lock's bytes.
            manifest: The run's manifest, or `None` for none.

        Returns:
            The run's ID.
        """
        async with self.run() as run:
            data = variant(lock, manifest=manifest, run_id=run.run_id)
            await run.write_snapshot(data, manifest=manifest)
            return run.run_id

    def lock_file(self, snapshot_id: str) -> Path:
        """Give the path of a snapshot's lock.

        Args:
            snapshot_id: The snapshot's ID.

        Returns:
            The path.
        """
        return self.location / snapshot_lock_path(snapshot_id)

    def snapshots(self) -> list[str]:
        """List every path below `snapshots/`.

        Returns:
            The paths, relative to `snapshots/`, sorted.
        """
        top = self.location / SNAPSHOTS
        return sorted(str(path.relative_to(top)) for path in top.rglob("*"))

    def tmp(self) -> list[str]:
        """List the names in `tmp/`.

        Returns:
            The names, sorted.
        """
        return sorted(path.name for path in (self.location / "tmp").iterdir())

    @contextmanager
    def root(self, disk: Disk | None = None) -> Generator[StoreRoot]:
        """Open the store's root, and close it afterward.

        Args:
            disk: The disk, the system's by default.

        Yields:
            The open root.
        """
        root = StoreRoot.open(
            disk or SystemDisk(), self.location, Access(user=os.geteuid())
        )
        try:
            yield root
        finally:
            # A root whose disk a script stopped has had its descriptors
            # closed by the script, as a kill closes them.
            with suppress(Stopped):
                root.close()

    async def referenced(self) -> frozenset[str]:
        """Read the referenced set through the test's parser.

        Returns:
            The digests.
        """
        with self.root() as root:
            return await referenced_blobs(root, digests=parse)


def _inode(path: Path) -> tuple[int, int]:
    status = path.stat()
    return status.st_dev, status.st_ino


def _hexes(snapshot_id: str) -> str:
    return snapshot_id.removeprefix("sha256:")


# The writer.


async def test_the_manifest_and_the_lock_are_written_and_read_back(
    tmp_path: Path,
) -> None:
    """Both are stored as handed over, read-only, with the journal's link and rows."""
    place = Place(tmp_path)
    lock = golden()
    hexes = _hexes(lock.snapshot_id)
    async with place.run() as run:
        run_id = run.run_id
        data = variant(lock.lock, manifest=MANIFEST, run_id=run_id)
        written = await run.write_snapshot(data, manifest=MANIFEST)
        row = await run.catalog.snapshot(lock.snapshot_id)
    assert written == WrittenSnapshot(snapshot_id=lock.snapshot_id, kept=False)
    assert row == snapshot_row(read_lock(data))
    stored = place.lock_file(lock.snapshot_id)
    assert stored.read_bytes() == data
    assert stored.stat().st_mode & 0o777 == 0o444
    manifest = place.location / manifest_path(lock.snapshot_id, run_id)
    assert manifest.read_bytes() == MANIFEST
    assert manifest.stat().st_mode & 0o777 == 0o444
    assert place.snapshots() == [
        hexes,
        f"{hexes}/{manifest_name(run_id)}",
        f"{hexes}/runs",
        f"{hexes}/runs/{run_id}.jsonl",
        f"{hexes}/snapshot.lock",
    ]
    link = place.location / snapshot_journal_path(lock.snapshot_id, run_id)
    assert _inode(link) == _inode(place.location / journal_path(run_id))
    assert place.tmp() == []
    assert check_store(place.location, root_created=True) == []


async def test_a_lock_that_names_no_manifest_takes_none(tmp_path: Path) -> None:
    """A lock whose run read nothing is written with no manifest beside it."""
    place = Place(tmp_path)
    data = variant(golden().lock, manifest=None)
    snapshot_id = golden().snapshot_id
    async with place.run() as run:
        written = await run.write_snapshot(data, manifest=None)
        run_id = run.run_id
        assert await run.catalog.snapshot(snapshot_id) == snapshot_row(read_lock(data))
    assert written == WrittenSnapshot(snapshot_id=snapshot_id, kept=False)
    hexes = _hexes(snapshot_id)
    assert place.snapshots() == [
        hexes,
        f"{hexes}/runs",
        f"{hexes}/runs/{run_id}.jsonl",
        f"{hexes}/snapshot.lock",
    ]
    assert check_store(place.location, root_created=True) == []


async def test_the_rows_name_each_record_sets_digest(tmp_path: Path) -> None:
    """The row holds the record-set digest of each record set, from its licensing."""
    place = Place(tmp_path)
    data = variant(golden().lock, manifest=None)
    lock = read_lock(data)
    row = snapshot_row(lock)
    assert row.snapshot_id == lock.snapshot_id
    assert len(row.record_sets) == len(lock.content.record_sets) == 9
    changed = snapshot_row(
        read_lock(
            variant(golden().lock, manifest=None, license_root=OTHER_LICENSE_ROOT)
        )
    )
    assert changed.snapshot_id == row.snapshot_id
    assert len(changed.record_sets - row.record_sets) == 1
    async with place.run() as run:
        await run.write_snapshot(data, manifest=None)
        assert await run.catalog.snapshot(lock.snapshot_id) == row
    assert check_store(place.location, root_created=True) == []
    empty = read_lock(MINIMAL)
    assert snapshot_row(empty) == SnapshotRow(
        snapshot_id=empty.snapshot_id, record_sets=frozenset()
    )


async def test_the_files_are_written_in_four_steps_manifest_first(
    tmp_path: Path,
) -> None:
    """Each file is made read-only and synced before its rename; the lock follows."""
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path)
    lock = golden()
    hexes = _hexes(lock.snapshot_id)
    async with place.run(disk) as run:
        data = variant(lock.lock, manifest=MANIFEST, run_id=run.run_id)
        start = len(disk.calls)
        await run.write_snapshot(data, manifest=MANIFEST)
        calls = disk.calls[start:]
    steps = [
        (call.step, call.name)
        for call in calls
        if call.step in {Step.SET_MODE, Step.SYNC, Step.RENAME, Step.LINK}
        and (call.name or "").startswith(("manifest-", "snapshot-", hexes, "run."))
    ]
    renames = [name for step, name in steps if step is Step.RENAME]
    assert [(name or "").split("-")[0] for name in renames] == ["manifest", "snapshot"]
    for temporary in renames:
        rename = steps.index((Step.RENAME, temporary))
        # The mode is set at the file's creation too; the one that counts is
        # the last before its sync.
        assert steps[rename - 2 : rename + 2] == [
            (Step.SET_MODE, temporary),
            (Step.SYNC, temporary),
            (Step.RENAME, temporary),
            (Step.SYNC, hexes),
        ]
    assert steps.index((Step.LINK, "run.jsonl")) > steps.index(
        (Step.RENAME, renames[1])
    )


async def test_a_second_lock_of_one_id_keeps_the_first_and_adds_its_manifest(
    tmp_path: Path,
) -> None:
    """A second valid lock of one ID writes nothing over the first, and adds its run.

    Its manifest is placed beside the first's, its journal is linked, and the
    rows stay those of the kept lock, whose licensing may differ from the
    second's. The kept lock's directory is synced all the same, since a run
    killed after its rename may not have synced the name.
    """
    place = Place(tmp_path)
    lock = golden()
    hexes = _hexes(lock.snapshot_id)
    async with place.run() as run:
        first = run.run_id
        kept = variant(lock.lock, manifest=MANIFEST, run_id=first)
        await run.write_snapshot(kept, manifest=MANIFEST)
    before = _inode(place.lock_file(lock.snapshot_id))
    disk = ScriptedDisk(SystemDisk())
    other = manifest_of(Z)
    async with place.run(disk) as run:
        second = run.run_id
        again = variant(
            lock.lock,
            manifest=other,
            run_id=second,
            license_root=OTHER_LICENSE_ROOT,
        )
        assert read_lock(again).snapshot_id == lock.snapshot_id
        start = len(disk.calls)
        written = await run.write_snapshot(again, manifest=other)
        calls = disk.calls[start:]
        row = await run.catalog.snapshot(lock.snapshot_id)
    assert written == WrittenSnapshot(snapshot_id=lock.snapshot_id, kept=True)
    assert row == snapshot_row(read_lock(kept))
    assert row != snapshot_row(read_lock(again))
    renamed = [call.name for call in calls if call.step is Step.RENAME]
    assert [(name or "").split("-")[0] for name in renamed] == ["manifest"]
    synced = [
        call.file for call in calls if call.step is Step.SYNC and call.name == hexes
    ]
    directory = _inode(place.lock_file(lock.snapshot_id).parent)
    assert synced == [directory, directory]
    assert place.lock_file(lock.snapshot_id).read_bytes() == kept
    assert _inode(place.lock_file(lock.snapshot_id)) == before
    for run_id, manifest in ((first, MANIFEST), (second, other)):
        path = place.location / manifest_path(lock.snapshot_id, run_id)
        assert path.read_bytes() == manifest
        link = place.location / snapshot_journal_path(lock.snapshot_id, run_id)
        assert _inode(link) == _inode(place.location / journal_path(run_id))
    assert check_store(place.location, root_created=True) == []


@pytest.mark.parametrize(
    "planted",
    [b"not a lock at all", MINIMAL],
    ids=["refused", "another-id"],
)
async def test_an_existing_lock_that_is_not_a_valid_lock_of_the_id_is_replaced(
    tmp_path: Path, planted: bytes
) -> None:
    """A file under the lock's name that the reader refuses, or of another ID, goes."""
    place = Place(tmp_path)
    lock = golden()
    data = variant(lock.lock, manifest=None)
    async with place.run():
        pass
    path = place.lock_file(lock.snapshot_id)
    path.parent.mkdir(mode=0o700)
    path.write_bytes(planted)
    path.chmod(0o444)
    async with place.run() as run:
        written = await run.write_snapshot(data, manifest=None)
    assert written == WrittenSnapshot(snapshot_id=lock.snapshot_id, kept=False)
    assert path.read_bytes() == data
    assert path.stat().st_mode & 0o777 == 0o444
    assert check_store(place.location, root_created=True) == []


async def test_a_regular_file_under_the_manifests_name_is_replaced(
    tmp_path: Path,
) -> None:
    """A file that has the run's manifest's name already gives way to the manifest."""
    place = Place(tmp_path)
    lock = golden()
    async with place.run() as run:
        path = place.location / manifest_path(lock.snapshot_id, run.run_id)
        path.parent.mkdir(mode=0o700, parents=True)
        path.parent.parent.chmod(0o700)
        path.write_bytes(b"left by an earlier try\n")
        data = variant(lock.lock, manifest=MANIFEST, run_id=run.run_id)
        await run.write_snapshot(data, manifest=MANIFEST)
    assert path.read_bytes() == MANIFEST
    assert path.stat().st_mode & 0o777 == 0o444
    assert check_store(place.location, root_created=True) == []


def _refused() -> Iterator[Any]:
    # The strict reader's refusals among the lock specification's vectors,
    # as the bytes of a lockfile.
    for vector in load_vectors():
        given = vector["input"]
        if not vector.get("rejected") or not isinstance(given, dict):
            continue
        if "lock_file_text" in given:
            data = given["lock_file_text"].encode()
        elif "lock_file_hex" in given:
            data = bytes.fromhex(given["lock_file_hex"])
        elif "lock" in given:
            data = json.dumps(given["lock"]).encode()
        else:
            continue
        yield pytest.param(data, id=vector["id"])


@pytest.mark.parametrize("data", list(_refused()))
async def test_a_lock_that_the_reader_refuses_is_a_defect(
    tmp_path: Path, data: bytes
) -> None:
    """A lock that the strict reader refuses is a defect, and nothing is written."""
    with pytest.raises(ProvsnapError) as reader:
        read_lock(data)
    message = (
        "the snapshot writer was handed a lock that the strict reader refuses"
        f" ({reader.value.code}), which is a defect in provsnap"
    )
    place = Place(tmp_path)
    async with place.run() as run:
        caught: list[InternalError] = []
        with raises_exactly(InternalError, message):
            try:
                await run.write_snapshot(data, manifest=MANIFEST)
            except InternalError as error:
                caught.append(error)
                raise
        assert type(caught[0].__cause__) is type(reader.value)
    assert place.snapshots() == []
    assert caught[0].exit_code == 1


MANIFEST_REFUSALS = {
    "another-digest": (
        MANIFEST,
        manifest_of(Y, X),
        None,
        None,
        (
            "the snapshot writer was handed a retrieval manifest whose SHA-256 is not"
            " the one that the lock names, which is a defect in provsnap"
        ),
    ),
    "another-count": (
        MANIFEST,
        MANIFEST,
        None,
        3,
        (
            "the snapshot writer was handed a retrieval manifest of 2 rows, while the"
            " lock names one of 3, which is a defect in provsnap"
        ),
    ),
    "not-named": (
        None,
        MANIFEST,
        None,
        None,
        (
            "the snapshot writer was handed a retrieval manifest that the lock does not"
            " name, which is a defect in provsnap"
        ),
    ),
    "not-handed": (
        MANIFEST,
        None,
        None,
        None,
        (
            "the snapshot writer was not handed the retrieval manifest that the lock"
            " names, which is a defect in provsnap"
        ),
    ),
    "another-runs-name": (
        MANIFEST,
        MANIFEST,
        manifest_name(RUN_ID),
        None,
        (
            "the lock names the retrieval manifest of another run than the one"
            " that writes the snapshot, which is a defect in provsnap"
        ),
    ),
    "not-a-manifest-name": (
        MANIFEST,
        MANIFEST,
        "retrievals.parquet",
        None,
        (
            "the lock names a retrieval manifest whose name is not"
            " retrieval-<run ID>.jsonl, which is a defect in provsnap"
        ),
    ),
}
"""What the lock names, the bytes handed over, another name for the lock to
record, another count of rows for it to record, and the refusal."""


@pytest.mark.parametrize(
    ("named", "handed", "name", "rows", "message"),
    MANIFEST_REFUSALS.values(),
    ids=list(MANIFEST_REFUSALS),
)
async def test_a_manifest_that_is_not_the_locks_is_a_defect(  # noqa: PLR0913, PLR0917 - the parts of one case
    tmp_path: Path,
    named: bytes | None,
    handed: bytes | None,
    name: str | None,
    rows: int | None,
    message: str,
) -> None:
    """Manifest bytes that disagree with the read-back lock place nothing at all."""
    place = Place(tmp_path)
    lock = golden()
    async with place.run() as run:
        data = variant(
            lock.lock, manifest=named, run_id=run.run_id, name=name, rows=rows
        )
        caught: list[InternalError] = []
        with raises_exactly(InternalError, message):
            try:
                await run.write_snapshot(data, manifest=handed)
            except InternalError as error:
                caught.append(error)
                raise
        assert await run.catalog.snapshot(lock.snapshot_id) is None
        assert place.tmp() == []
    assert place.snapshots() == []
    assert caught[0].exit_code == 1
    assert check_store(place.location, root_created=True) == []


async def test_a_link_in_place_of_the_lock_is_refused(tmp_path: Path) -> None:
    """A link under the lock's name is refused, and its target is left as it was."""
    place = Place(tmp_path)
    lock = golden()
    target = tmp_path / "elsewhere"
    target.write_bytes(b"the link's target")
    path = place.lock_file(lock.snapshot_id)
    path.parent.mkdir(mode=0o700, parents=True)
    path.parent.parent.chmod(0o700)
    path.symlink_to(target)
    message = (
        f"the store's {snapshot_lock_path(lock.snapshot_id).as_posix()} is a link,"
        " which the store never follows"
    )
    async with place.run() as run:
        with raises_exactly(StoreUnusableError, message):
            await run.write_snapshot(variant(lock.lock, manifest=None), manifest=None)
        assert await run.catalog.snapshot(lock.snapshot_id) is None
    assert target.read_bytes() == b"the link's target"


async def test_a_link_in_place_of_the_manifest_is_refused(tmp_path: Path) -> None:
    """A link under the manifest's name is refused before the lock is written."""
    place = Place(tmp_path)
    lock = golden()
    target = tmp_path / "elsewhere"
    target.write_bytes(b"the link's target")
    async with place.run() as run:
        named = manifest_path(lock.snapshot_id, run.run_id)
        path = place.location / named
        path.parent.mkdir(mode=0o700, parents=True)
        path.parent.parent.chmod(0o700)
        path.symlink_to(target)
        message = (
            f"the store's {named.as_posix()} is a link, which the store never follows"
        )
        data = variant(lock.lock, manifest=MANIFEST, run_id=run.run_id)
        with raises_exactly(StoreUnusableError, message):
            await run.write_snapshot(data, manifest=MANIFEST)
        assert place.tmp() == []
    assert not place.lock_file(lock.snapshot_id).exists()
    assert target.read_bytes() == b"the link's target"


async def test_a_failure_while_the_lock_is_written_leaves_the_manifest_alone(
    tmp_path: Path,
) -> None:
    """A full disk at the lock leaves its manifest placed, no lock, and no row."""
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path)
    lock = golden()
    disk.on(
        Step.WRITE, Fail(errno.ENOSPC), match=lambda name: name.startswith("snapshot-")
    )
    async with place.run(disk) as run:
        data = variant(lock.lock, manifest=MANIFEST, run_id=run.run_id)
        start = len(disk.calls)
        with pytest.raises(NoSpaceError) as caught:
            await run.write_snapshot(data, manifest=MANIFEST)
        (created,) = [
            call.name
            for call in disk.calls[start:]
            if call.step is Step.CREATE_FILE
            and (call.name or "").startswith("snapshot-")
        ]
        message = (
            f"the store's tmp/{created} cannot be written: the disk has no room"
            " (ENOSPC)"
        )
        with raises_exactly(NoSpaceError, message):
            raise caught.value
        assert await run.catalog.snapshot(lock.snapshot_id) is None
        assert place.tmp() == []
        manifest = place.location / manifest_path(lock.snapshot_id, run.run_id)
        assert manifest.read_bytes() == MANIFEST
    assert not place.lock_file(lock.snapshot_id).exists()
    assert check_store(place.location, root_created=True) == []


@dataclass
class RecordingCatalog:
    """A catalog's snapshot rows, kept in a list; the other rows are not used."""

    snapshots: list[SnapshotRow] = field(default_factory=list)

    async def record_set(self, digest: str) -> TableRecord | None:  # noqa: ARG002 - the port's signature
        """Find no record set.

        Args:
            digest: The record-set digest.

        Returns:
            `None`.
        """
        return None

    async def add_record_set(self, table: TableRecord) -> None:
        """Refuse a record set, which the snapshot writer never adds.

        Args:
            table: The table's record.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError(table)

    async def snapshot(self, snapshot_id: str) -> SnapshotRow | None:
        """Find a snapshot's row among those added.

        Args:
            snapshot_id: The snapshot ID.

        Returns:
            The last row added for it, or `None`.
        """
        found = [row for row in self.snapshots if row.snapshot_id == snapshot_id]
        return found[-1] if found else None

    async def add_snapshot(self, snapshot: SnapshotRow) -> None:
        """Keep a snapshot's row.

        Args:
            snapshot: The row.
        """
        self.snapshots.append(snapshot)

    async def add_rebuilt_record_sets(self, tables: Sequence[TableRecord]) -> None:
        """Refuse rebuilt rows.

        Args:
            tables: The records.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError(tables)

    async def add_rebuilt_snapshots(self, snapshots: Sequence[SnapshotRow]) -> None:
        """Refuse rebuilt rows.

        Args:
            snapshots: The rows.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError(snapshots)


def _named(prefix: str) -> Match:
    return lambda name: name.startswith(prefix)


STOPS = {
    "manifest-created": (Step.CREATE_FILE, _named("manifest-"), 1, False),
    "manifest-written": (Step.WRITE, _named("manifest-"), 1, False),
    "manifest-read-only": (Step.SET_MODE, _named("manifest-"), 2, False),
    "manifest-synced": (Step.SYNC, _named("manifest-"), 1, False),
    "manifest-renamed": (Step.RENAME, _named("manifest-"), 1, False),
    "manifest-placed": (Step.RENAME, _named("manifest-"), 1, True),
    "manifest-name-synced": (Step.SYNC, _named("snapshots"), 1, True),
    "lock-created": (Step.CREATE_FILE, _named("snapshot-"), 1, False),
    "lock-synced": (Step.SYNC, _named("snapshot-"), 1, False),
    "lock-renamed": (Step.RENAME, _named("snapshot-"), 1, False),
    "lock-placed": (Step.RENAME, _named("snapshot-"), 1, True),
    "journal-linking": (Step.LINK, _named("run.jsonl"), 1, False),
    "journal-linked": (Step.LINK, _named("run.jsonl"), 1, True),
    "link-synced": (Step.SYNC, _named("runs"), 1, True),
}
"""Where a kill stops the writer: the call, the name it reaches, which such
call, and whether the stop comes once the call has returned."""


@pytest.mark.parametrize(
    ("step", "match", "nth", "after"), STOPS.values(), ids=list(STOPS)
)
async def test_a_kill_at_each_step_leaves_no_lock_without_its_manifest(
    tmp_path: Path, step: Step, match: Match, nth: int, *, after: bool
) -> None:
    """Stopped at any step, the store never holds the lock without the manifest.

    No row is added before every file is in place, and the next write of the
    same snapshot completes it.
    """
    place = Place(tmp_path)
    lock = golden()
    hexes = _hexes(lock.snapshot_id)
    async with place.run():
        pass
    journal = place.location / journal_path(RUN_ID)
    journal.parent.mkdir(mode=0o700)
    journal.write_bytes(b"{}\n")
    journal.chmod(0o600)
    data = variant(lock.lock, manifest=MANIFEST)
    manifest = place.location / manifest_path(lock.snapshot_id, RUN_ID)
    disk = ScriptedDisk(SystemDisk())
    catalog = RecordingCatalog()
    with place.root(disk) as root:
        files = StoreFiles(root, place.source)
        disk.on(step, Stop(), nth=nth, match=match, after=after)
        with pytest.raises(Stopped):
            await write_snapshot(files, catalog, data, manifest=MANIFEST, run_id=RUN_ID)
        assert disk.stopped
        assert catalog.snapshots == []
        if place.lock_file(lock.snapshot_id).exists():
            assert manifest.read_bytes() == MANIFEST
        # The stop is reached at one of the writer's own calls.
        assert any(
            call.name == hexes or (call.name or "").startswith(("manifest-", "run"))
            for call in disk.calls
        )
    left = [Temporary.MANIFEST, Temporary.SNAPSHOT]
    assert check_store(place.location, temporaries=left, root_created=True) == []
    with place.root() as root:
        files = StoreFiles(root, place.source)
        written = await write_snapshot(
            files, catalog, data, manifest=MANIFEST, run_id=RUN_ID
        )
    assert written.snapshot_id == lock.snapshot_id
    assert catalog.snapshots == [snapshot_row(read_lock(data))]
    assert manifest.read_bytes() == MANIFEST
    assert place.lock_file(lock.snapshot_id).read_bytes() == data
    assert check_store(place.location, temporaries=left, root_created=True) == []


async def test_a_linked_journal_outlives_its_runs_directory(tmp_path: Path) -> None:
    """The hard link keeps a run's journal once `runs/<run_id>/` is removed."""
    place = Place(tmp_path)
    lock = golden()
    run_id = await place.write(lock.lock, None)
    journal = (place.location / journal_path(run_id)).read_bytes()
    shutil.rmtree(place.location / journal_path(run_id).parent)
    link = place.location / snapshot_journal_path(lock.snapshot_id, run_id)
    assert link.read_bytes() == journal
    header = json.loads(journal.splitlines()[0])
    assert header["run_id"] == run_id


async def test_one_runs_snapshot_written_twice_is_linked_once(tmp_path: Path) -> None:
    """A run that writes its snapshot again finds its journal linked already."""
    place = Place(tmp_path)
    lock = golden()
    data = variant(lock.lock, manifest=None)
    async with place.run() as run:
        await run.write_snapshot(data, manifest=None)
        assert await run.write_snapshot(data, manifest=None) == WrittenSnapshot(
            snapshot_id=lock.snapshot_id, kept=True
        )
    assert check_store(place.location, root_created=True) == []


async def test_another_file_in_place_of_a_journals_link_is_refused(
    tmp_path: Path,
) -> None:
    """A file under the link's name that is not the run's journal is refused."""
    place = Place(tmp_path)
    lock = golden()
    async with place.run() as run:
        target = snapshot_journal_path(lock.snapshot_id, run.run_id)
        path = place.location / target
        path.parent.mkdir(mode=0o700, parents=True)
        path.parent.parent.chmod(0o700)
        path.write_bytes(b"another file\n")
        message = (
            f"the store's {target.as_posix()} exists, and is not the store's"
            f" {journal_path(run.run_id).as_posix()}"
        )
        with raises_exactly(StoreUnusableError, message):
            await run.write_snapshot(variant(lock.lock, manifest=None), manifest=None)
        assert await run.catalog.snapshot(lock.snapshot_id) is None


async def test_a_missing_journal_cannot_be_linked(tmp_path: Path) -> None:
    """The journal of a run that has none, by its ID, is missing."""
    place = Place(tmp_path)
    lock = golden()
    message = (
        f"the store's {journal_path(RUN_ID).as_posix()} is missing, so the"
        " snapshot's directory cannot link it"
    )
    data = variant(lock.lock, manifest=None)
    async with place.run() as run:
        with raises_exactly(StoreUnusableError, message):
            await write_snapshot(
                run.files, run.catalog, data, manifest=None, run_id=RUN_ID
            )


async def test_misused_arguments_are_refused(tmp_path: Path) -> None:
    """A lock or manifest that is not bytes, or a malformed run ID, is misuse."""
    async with Place(tmp_path).run() as run:
        files, catalog, run_id = run.files, run.catalog, run.run_id
        with raises_exactly(InternalError, "expected a lock's bytes, not str"):
            await write_snapshot(
                files, catalog, untyped("text"), manifest=None, run_id=run_id
            )
        with raises_exactly(
            InternalError, "expected a manifest's bytes or None, not bytearray"
        ):
            await write_snapshot(
                files,
                catalog,
                golden().lock,
                manifest=untyped(bytearray(MANIFEST)),
                run_id=run_id,
            )
        with raises_exactly(
            InternalError,
            "a run ID must be a UTC time to the second and 8 hexadecimal digits",
        ):
            await write_snapshot(
                files, catalog, golden().lock, manifest=None, run_id="../runs"
            )
    with raises_exactly(InternalError, "expected a lock's model, not bytes"):
        snapshot_row(untyped(golden().lock))
    with raises_exactly(InternalError, "expected a manifest's bytes, not str"):
        manifest_rows(untyped("text"))


# The manifest's rows.


@pytest.mark.parametrize(
    ("data", "rows"),
    [
        (b"", 0),
        (b"\n", 1),
        (b"{}", 1),
        (b"{}\n", 1),
        (b"{}\n{}", 2),
        (b"{}\n\n{}\n", 3),
        (MANIFEST, 2),
    ],
)
def test_a_manifest_has_as_many_rows_as_lines(data: bytes, rows: int) -> None:
    """Each linefeed ends a line, and a last line without one counts too."""
    assert manifest_rows(data) == rows


def test_a_manifest_agrees_with_a_lock_by_digest_and_count() -> None:
    """Both the SHA-256 and the count of rows must be the lock's."""
    named = RetrievalManifest(
        name=manifest_name(RUN_ID), rows=2, sha256=digest(MANIFEST)
    )
    assert manifest_agrees(MANIFEST, named)
    assert not manifest_agrees(manifest_of(Y, X), named)
    assert not manifest_agrees(
        MANIFEST, named.model_copy(update={"sha256": digest(MANIFEST), "rows": 3})
    )


# The readers.


async def test_a_manifest_is_read_back_by_its_name(tmp_path: Path) -> None:
    """The bytes come back by the name a lock records; anything else finds none."""
    place = Place(tmp_path)
    lock = golden()
    run_id = await place.write(lock.lock, MANIFEST)
    with place.root() as root:
        name = manifest_name(run_id)
        assert await read_manifest(root, lock.snapshot_id, name) == MANIFEST
        assert (
            await read_manifest(root, lock.snapshot_id, manifest_name(RUN_ID)) is None
        )
        assert await read_manifest(root, lock.snapshot_id, "retrievals.parquet") is None
        assert await read_manifest(root, X, name) is None


async def test_the_referenced_set_is_every_manifests_rows(tmp_path: Path) -> None:
    """Every manifest of every snapshot counts, the ones no lock names included.

    A second run of one snapshot adds its manifest; a directory that a kill
    left with a manifest and no lock counts too; an entry of `snapshots/`
    that is not a snapshot's is passed over.
    """
    place = Place(tmp_path)
    assert await place.referenced() == frozenset()
    lock = golden()
    await place.write(lock.lock, MANIFEST)
    await place.write(lock.lock, manifest_of(Z))
    await place.write(MINIMAL, None)
    orphan = "sha256:" + "9" * 64
    path = place.location / manifest_path(orphan, RUN_ID)
    path.parent.mkdir(mode=0o700)
    path.write_bytes(manifest_of(OTHER_LICENSE_ROOT))
    (place.location / SNAPSHOTS / "notes").write_bytes(b"the user's notes")
    assert await place.referenced() == {X, Y, Z, OTHER_LICENSE_ROOT}


_TOLD = ", so the blobs that the snapshot references cannot be told"


async def _damaged(place: Place, damage: str) -> str:  # noqa: PLR0911 - one return for each damage
    # Write two snapshots, damage the golden one, and return the message that
    # the read of the referenced set then raises.
    lock = golden()
    first = await place.write(lock.lock, MANIFEST)
    await place.write(MINIMAL, None)
    hexes = _hexes(lock.snapshot_id)
    directory = place.location / SNAPSHOTS / hexes
    shown = f"the store's snapshots/{hexes}"
    named = directory / manifest_name(first)
    stored = directory / "snapshot.lock"
    if damage == "lock-refused":
        stored.chmod(0o644)
        stored.write_bytes(b"not a lock")
        with pytest.raises(ProvsnapError) as reader:
            read_lock(b"not a lock")
        return (
            f"{shown}/snapshot.lock cannot be read: the strict lock reader refuses"
            f" it ({reader.value.code}){_TOLD}"
        )
    if damage == "lock-of-another":
        stored.chmod(0o644)
        stored.write_bytes(MINIMAL)
        return f"{shown}/snapshot.lock is the lock of another snapshot{_TOLD}"
    if damage == "lock-names-another-name":
        stored.chmod(0o644)
        stored.write_bytes(variant(lock.lock, manifest=MANIFEST, name="rows.jsonl"))
        return (
            f"{shown}/snapshot.lock names a retrieval manifest whose name is not"
            f" retrieval-<run ID>.jsonl{_TOLD}"
        )
    if damage == "manifest-missing":
        named.unlink()
        return f"{shown}/{named.name} is missing, while snapshot.lock names it{_TOLD}"
    if damage == "manifest-changed":
        named.chmod(0o644)
        named.write_bytes(manifest_of(X, Z))
        return (
            f"{shown}/{named.name} is not the retrieval manifest that snapshot.lock"
            f" names{_TOLD}"
        )
    if damage == "manifest-refused":
        unnamed = directory / manifest_name(RUN_ID)
        unnamed.write_bytes(b"not a row\n")
        return (
            f"{shown}/{unnamed.name} cannot be read: the manifest reader refuses it"
            f" (store.manifest_mismatch){_TOLD}"
        )
    if damage == "manifest-linked":
        named.unlink()
        named.symlink_to(place.base / "elsewhere")
        return f"{shown}/{named.name} is a link, which the store never follows"
    moved = place.base / "moved"
    directory.rename(moved)
    directory.symlink_to(moved)
    return f"{shown} is a link, which the store never follows"


DAMAGES = [
    "lock-refused",
    "lock-of-another",
    "lock-names-another-name",
    "manifest-missing",
    "manifest-changed",
    "manifest-refused",
    "manifest-linked",
    "directory-linked",
]
"""Each damage of a snapshot that the read of the referenced set refuses."""


@pytest.mark.parametrize("damage", DAMAGES)
async def test_a_snapshot_that_cannot_be_read_fails_the_referenced_set(
    tmp_path: Path, damage: str
) -> None:
    """A damaged lock or manifest makes the store unusable, and no set is read."""
    place = Place(tmp_path)
    message = await _damaged(place, damage)
    with place.root() as root, raises_exactly(StoreUnusableError, message):
        await referenced_blobs(root, digests=parse)


async def test_a_parsers_defect_is_not_hidden(tmp_path: Path) -> None:
    """An `InternalError` of the parser passes through as itself."""
    place = Place(tmp_path)
    await place.write(golden().lock, MANIFEST)

    def broken(data: bytes) -> list[str]:
        msg = f"the parser was handed {len(data)} bytes"
        raise InternalError(msg)

    message = f"the parser was handed {len(MANIFEST)} bytes"
    with place.root() as root, raises_exactly(InternalError, message):
        await referenced_blobs(root, digests=broken)


async def test_the_parser_runs_in_a_worker_thread(tmp_path: Path) -> None:
    """The manifests are read and parsed off the event loop's thread."""
    place = Place(tmp_path)
    await place.write(golden().lock, MANIFEST)
    loop = threading.get_ident()
    threads: list[int] = []

    def watching(data: bytes) -> list[str]:
        threads.append(threading.get_ident())
        return parse(data)

    with place.root() as root:
        assert await referenced_blobs(root, digests=watching) == {X, Y}
    assert len(threads) == 1
    assert threads[0] != loop


# The bound of a manifest, and of `read_whole`.


def _resize(path: Path, size: int) -> None:
    # Give a file a length without writing its bytes: what it gains is a
    # hole, so no test writes the bound's 64 MiB.
    if path.exists():
        path.chmod(0o644)
    else:
        path.touch(mode=0o644)
    os.truncate(path, size)


def _read_of(calls: Sequence[Call], name: str) -> bool:
    return any(call.step is Step.READ and call.name == name for call in calls)


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
async def test_a_manifest_over_the_bound_fails_the_referenced_set_unread(
    tmp_path: Path, *, named: bool
) -> None:
    """A manifest larger than the cap is refused by its size, before any read."""
    place = Place(tmp_path)
    lock = golden()
    run_id = await place.write(lock.lock, MANIFEST)
    below = manifest_path(lock.snapshot_id, run_id if named else RUN_ID)
    _resize(place.location / below, MAX_LOCK_SIZE + 1)
    message = (
        f"the store's {below.as_posix()} is larger than the {MAX_LOCK_SIZE} bytes"
        " of any retrieval manifest that provsnap writes, so the blobs that the"
        " snapshot references cannot be told"
    )
    disk = ScriptedDisk(SystemDisk())
    with place.root(disk) as root, raises_exactly(StoreUnusableError, message):
        await referenced_blobs(root, digests=parse)
    assert _read_of(disk.calls, "snapshot.lock")
    assert not _read_of(disk.calls, below.name)


async def test_a_manifest_that_grows_past_the_bound_is_refused(
    tmp_path: Path,
) -> None:
    """One that passes its size check and then grows is read no further."""
    place = Place(tmp_path)
    lock = golden()
    run_id = await place.write(lock.lock, MANIFEST)
    below = manifest_path(lock.snapshot_id, run_id)
    path = place.location / below
    disk = ScriptedDisk(SystemDisk())
    disk.on(
        Step.READ,
        Run(lambda: _resize(path, MAX_LOCK_SIZE + 1)),
        match=lambda name: name == below.name,
    )
    message = (
        f"the store's {below.as_posix()} is larger than the {MAX_LOCK_SIZE} bytes"
        " of any retrieval manifest that provsnap writes, so it is not the one"
        " that its lock names"
    )
    with place.root(disk) as root, raises_exactly(ManifestMismatchError, message):
        await read_manifest(root, lock.snapshot_id, below.name)


async def test_a_manifest_at_the_bound_is_read(tmp_path: Path) -> None:
    """A manifest of exactly the cap's size is read whole, by both readers."""
    place = Place(tmp_path)
    lock = golden()
    await place.write(lock.lock, MANIFEST)
    below = manifest_path(lock.snapshot_id, RUN_ID)
    _resize(place.location / below, MAX_LOCK_SIZE)
    lengths: list[int] = []

    def measuring(data: bytes) -> list[str]:
        lengths.append(len(data))
        return [] if len(data) == MAX_LOCK_SIZE else parse(data)

    with place.root() as root:
        assert await referenced_blobs(root, digests=measuring) == {X, Y}
        data = await read_manifest(root, lock.snapshot_id, below.name)
    assert sorted(lengths) == [len(MANIFEST), MAX_LOCK_SIZE]
    assert data is not None
    assert len(data) == MAX_LOCK_SIZE


async def test_a_manifest_over_the_bound_is_not_read_for_verify(
    tmp_path: Path,
) -> None:
    """`read_manifest` refuses it as one that disagrees with its lock, unread."""
    place = Place(tmp_path)
    lock = golden()
    run_id = await place.write(lock.lock, MANIFEST)
    below = manifest_path(lock.snapshot_id, run_id)
    _resize(place.location / below, MAX_LOCK_SIZE + 1)
    message = (
        f"the store's {below.as_posix()} is larger than the {MAX_LOCK_SIZE} bytes"
        " of any retrieval manifest that provsnap writes, so it is not the one"
        " that its lock names"
    )
    disk = ScriptedDisk(SystemDisk())
    with place.root(disk) as root, raises_exactly(ManifestMismatchError, message):
        await read_manifest(root, lock.snapshot_id, below.name)
    assert not _read_of(disk.calls, below.name)


async def test_a_manifest_over_the_bound_is_not_written(tmp_path: Path) -> None:
    """The writer refuses one larger than the cap as a defect, before anything."""
    place = Place(tmp_path)
    lock = golden()
    oversized = bytes(MAX_LOCK_SIZE + 1)
    message = (
        f"the snapshot writer was handed a retrieval manifest of {len(oversized)}"
        f" bytes, larger than the {MAX_LOCK_SIZE} of any that the store reads,"
        " which is a defect in provsnap"
    )
    async with place.run() as run:
        data = variant(lock.lock, manifest=MANIFEST, run_id=run.run_id)
        with raises_exactly(InternalError, message):
            await run.write_snapshot(data, manifest=oversized)
        assert await run.catalog.snapshot(lock.snapshot_id) is None
        assert place.tmp() == []
    assert place.snapshots() == []


@pytest.mark.parametrize(
    ("limit", "length"),
    [(None, 10), (5, 6), (9, 10), (10, 10), (20, 10)],
)
async def test_read_whole_reads_one_byte_past_its_bound_at_most(
    tmp_path: Path, limit: int | None, length: int
) -> None:
    """With a bound, no read goes past one byte beyond it, even within a chunk."""
    place = Place(tmp_path)
    async with place.run():
        pass
    (place.location / "probe").write_bytes(b"0123456789")
    with place.root() as root:
        data = await to_thread.run_sync(
            lambda: read_whole(
                root, root.handle, PurePosixPath("probe"), chunk_size=4, limit=limit
            )
        )
    assert data == b"0123456789"[:length]

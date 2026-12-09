# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `verify`, `provsnap._engine.verifying` (ADR 0088).

One `lock` of the fixture's recipe runs once for the module, through
`lock_run` with the process's own parts. It runs in a home of its own: the
user's home, the state directory, the store, and a working directory, all
read from an environment that the test builds. Each test copies that home, and
changes its copy: a flipped byte, a truncated or deleted file, another
catalog. A byte of a table is flipped inside a data page, which the file's
metadata locates.
"""

import io
import json
import os
import shutil
import socket
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pyarrow.parquet as pq
import pytest
from exact_errors import raises_exactly

from provsnap._clock import SystemClock
from provsnap._core.errors import (
    InputFileRefusedError,
    LockTooLargeError,
    ProvsnapError,
    UnexpectedSnapshotIdError,
    VerifyAbsentError,
)
from provsnap._core.reader import MAX_LOCK_SIZE, read_lock
from provsnap._engine.api import one_of
from provsnap._engine.bridge import run_blocking
from provsnap._engine.locking import lock_run
from provsnap._engine.verifying import (
    ItemKind,
    ItemStatus,
    VerifiedItem,
    VerifyReport,
    report_of,
    verify_run,
)
from provsnap._store.catalog import SCHEMA, CatalogSettings, SqliteCatalog
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import BlobMismatchError, ManifestMismatchError
from provsnap._store.layout import CATALOG, blob_path, table_path
from provsnap.cli.app import run
from provsnap.cli.failures import exit_status
from provsnap.cli.output import Printer

if TYPE_CHECKING:
    from provsnap._ports import BlobRecord, ContentEncoding

pytestmark = pytest.mark.anyio

RECIPE = """\
name = "fixture-demo"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids_file = "ids.txt"
record_sets = ["items", "notes"]
"""
"""The fixture's recipe: both record sets, and a removed and an absent ID."""

IDS = "a001\na002\na000\nz999\n"

HOST = "https://fixtures.provsnap.invalid"

ARTIFACT = (ItemKind.ARTIFACT, "items-2026.1.jsonl.gz")
ITEMS = (ItemKind.TABLE, "fixture.items")
NOTES = (ItemKind.TABLE, "fixture.notes")
MANIFEST = (ItemKind.MANIFEST, None)
OBSERVED = (ItemKind.BLOB, f"{HOST}/notes.json")
RELEASES = (ItemKind.BLOB, f"{HOST}/releases.json")
INDEX = (ItemKind.BLOB, f"{HOST}/index-2026.1.json")
"""Each item of the lock's report, by its kind and name; the manifest's
name is the run's own."""


@dataclass
class Home:
    """A home of a test's own: the user's home, the state, the store, and work."""

    base: Path

    @property
    def environ(self) -> dict[str, str]:
        """The environment of a command in this home."""
        return {
            "HOME": str(self.base / "home"),
            "XDG_STATE_HOME": str(self.base / "state"),
            "PROVSNAP_HOME": str(self.store),
        }

    @property
    def store(self) -> Path:
        """The store's root."""
        return self.base / "store"

    @property
    def lock(self) -> Path:
        """The lock that the home's run wrote."""
        return self.base / "work" / "snapshot.lock"

    def make(self) -> None:
        """Make the home's directories, and write the recipe and its ID file."""
        for name in ("home", "state", "work"):
            (self.base / name).mkdir(parents=True)
        (self.base / "work" / "ids.txt").write_text(IDS, encoding="utf-8")
        (self.base / "work" / "recipe.toml").write_text(RECIPE, encoding="utf-8")

    def run_lock(self) -> str:
        """Run `lock` in this home.

        Returns:
            The snapshot ID.
        """
        environ = self.environ
        result = run_blocking(
            lambda: one_of(
                lambda: lock_run(
                    self.base / "work" / "recipe.toml",
                    environ=environ,
                    output=self.lock,
                )
            )
        )
        return result.snapshot_id

    async def verify(
        self,
        lock: Path | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        expect_id: str | None = None,
    ) -> VerifyReport:
        """Run `verify` in this home, with one error in place of a group.

        Args:
            lock: The lock; the home's own by default.
            environ: The environment; the home's own by default.
            expect_id: The snapshot ID that the lock must have.

        Returns:
            The report.
        """
        chosen = self.environ if environ is None else environ
        return await one_of(
            lambda: verify_run(
                self.lock if lock is None else lock,
                environ=chosen,
                expect_id=expect_id,
            )
        )

    async def failed(self) -> tuple[ProvsnapError, VerifyReport]:
        """Run `verify`, which must fail with a report.

        Returns:
            The error, and the report that it carries.
        """
        with pytest.raises(ProvsnapError) as caught:
            await self.verify()
        report = report_of(caught.value)
        assert report is not None
        return caught.value, report

    def snapshot(self) -> Path:
        """The snapshot's directory in the store.

        Returns:
            The directory.
        """
        snapshot_id = read_lock(self.lock.read_bytes()).snapshot_id
        return self.store / "snapshots" / snapshot_id.removeprefix("sha256:")

    def manifest(self) -> Path:
        """The retrieval manifest that the lock names.

        Returns:
            Its file.
        """
        named = read_lock(self.lock.read_bytes()).context.retrieval_manifest
        assert named is not None
        return self.snapshot() / named.name


@pytest.fixture(scope="module")
def locked(tmp_path_factory: pytest.TempPathFactory) -> Home:
    """A home where `lock` ran once on the fixture's recipe."""
    home = Home(tmp_path_factory.mktemp("locked"))
    home.make()
    home.run_lock()
    return home


@pytest.fixture
def home(locked: Home, tmp_path: Path) -> Home:
    """A copy of the locked home, for one test to change."""
    copy = Home(tmp_path / "home")
    shutil.copytree(locked.base, copy.base, symlinks=True)
    return copy


def key(item: VerifiedItem) -> tuple[ItemKind, str | None]:
    """Give an item's kind and name, with no name for the manifest.

    Args:
        item: The item.

    Returns:
        Its key among the constants above.
    """
    return item.kind, None if item.kind is ItemKind.MANIFEST else item.name


def statuses(report: VerifyReport) -> dict[tuple[ItemKind, str | None], ItemStatus]:
    """Give each item's status, by its key.

    Args:
        report: The report.

    Returns:
        The statuses.
    """
    return {key(item): item.status for item in report.items}


def item(report: VerifyReport, wanted: tuple[ItemKind, str | None]) -> VerifiedItem:
    """Find one item of a report.

    Args:
        report: The report.
        wanted: The item's key.

    Returns:
        The item.
    """
    (found,) = [one for one in report.items if key(one) == wanted]
    return found


def file_of(
    home: Home, report: VerifyReport, wanted: tuple[ItemKind, str | None]
) -> Path:
    """Give the store's file of one item.

    Args:
        home: The home.
        report: A report that lists the item.
        wanted: The item's key.

    Returns:
        The file: a blob's, a table's, or the manifest.
    """
    if wanted == MANIFEST:
        return home.manifest()
    found = item(report, wanted)
    if found.kind is ItemKind.TABLE:
        return home.store / table_path(found.digest)
    if found.kind is ItemKind.BLOB:
        return home.store / blob_path(found.digest)
    rows = [json.loads(line) for line in home.manifest().read_text().splitlines()]
    (raw,) = [row["raw_sha256"] for row in rows if row["artifact"] == found.name]
    return home.store / blob_path(raw)


def flip(path: Path, at: int = -1) -> None:
    """Flip the lowest bit of one byte of a file, which may be read-only.

    Args:
        path: The file.
        at: The byte's offset; the last by default.
    """
    mode = path.stat().st_mode & 0o777
    path.chmod(0o600)
    data = bytearray(path.read_bytes())
    data[at] ^= 1
    path.write_bytes(bytes(data))
    path.chmod(mode)


def flip_page(path: Path) -> None:
    """Flip a byte inside a data page of a table, as its metadata locates it.

    The byte is the last of the first row group's first column chunk, which
    lies in the body of its last data page.

    Args:
        path: The table's file.
    """
    metadata = pq.ParquetFile(
        path, pre_buffer=False, page_checksum_verification=True
    ).metadata
    column = metadata.row_group(0).column(0)
    start = (
        column.dictionary_page_offset
        if column.has_dictionary_page
        else column.data_page_offset
    )
    flip(path, start + column.total_compressed_size - 1)


ALL = [ARTIFACT, ITEMS, NOTES, MANIFEST, RELEASES, OBSERVED, INDEX]


async def test_a_lock_verifies_against_its_store(home: Home) -> None:
    """Every item is `ok`, in the report's order: content, manifest, blobs."""
    report = await home.verify()
    assert report.ok
    assert report.store == home.store
    assert report.notices == ()
    assert [key(one) for one in report.items] == [
        ARTIFACT,
        ITEMS,
        NOTES,
        MANIFEST,
        RELEASES,
        OBSERVED,
        INDEX,
    ]
    assert set(statuses(report).values()) == {ItemStatus.OK}
    assert item(report, MANIFEST).name == home.manifest().name


@pytest.mark.parametrize(
    "flipped",
    [ARTIFACT, ITEMS, NOTES, MANIFEST, RELEASES, OBSERVED, INDEX],
    ids=["pinned", "items", "notes", "manifest", "releases", "observed", "index"],
)
async def test_one_flipped_byte_fails_with_exit_4_naming_that_item(
    home: Home, flipped: tuple[ItemKind, str | None]
) -> None:
    """The item is a `mismatch`, and no other item fails."""
    before = await home.verify()
    path = file_of(home, before, flipped)
    if flipped[0] is ItemKind.TABLE:
        flip_page(path)
    else:
        flip(path)
    error, report = await home.failed()
    assert exit_status(error) == 4
    failed = [key(one) for one in report.items if one.status is not ItemStatus.OK]
    assert failed == [flipped]
    assert item(report, flipped).code == error.code


async def test_a_truncated_pinned_blob_is_a_mismatch(home: Home) -> None:
    """Exit 4, with the blob's mismatch."""
    path = file_of(home, await home.verify(), ARTIFACT)
    path.chmod(0o600)
    path.write_bytes(path.read_bytes()[:-1])
    error, report = await home.failed()
    assert type(error) is BlobMismatchError
    assert exit_status(error) == 4
    assert statuses(report)[ARTIFACT] is ItemStatus.MISMATCH


@pytest.mark.parametrize("deleted", [ARTIFACT, ITEMS, NOTES], ids=str)
async def test_a_deleted_item_of_the_content_is_absent_with_exit_5(
    home: Home, deleted: tuple[ItemKind, str | None]
) -> None:
    """`verify.absent`, and the item reported `absent`."""
    path = file_of(home, await home.verify(), deleted)
    path.unlink()
    with raises_exactly(
        VerifyAbsentError, "the store lacks 1 item that the lock's content names"
    ):
        await home.verify()
    error, report = await home.failed()
    assert exit_status(error) == 5
    found = statuses(report)
    assert found[deleted] is ItemStatus.ABSENT
    assert [status for status in found.values() if status is not ItemStatus.OK] == [
        ItemStatus.ABSENT
    ]


@pytest.mark.parametrize("deleted", [MANIFEST, OBSERVED], ids=str)
async def test_a_deleted_manifest_or_observed_blob_is_reported_absent(
    home: Home, deleted: tuple[ItemKind, str | None]
) -> None:
    """Exit 0: neither is content that the lock pins."""
    path = file_of(home, await home.verify(), deleted)
    path.unlink()
    report = await home.verify()
    found = statuses(report)
    assert found.pop(deleted) is ItemStatus.ABSENT
    assert set(found.values()) <= {ItemStatus.OK}
    assert report.ok


async def test_a_mismatch_ranks_before_an_absent_item(home: Home) -> None:
    """A flipped blob and a deleted table: exit 4, with both in the report."""
    before = await home.verify()
    flip(file_of(home, before, ARTIFACT))
    file_of(home, before, NOTES).unlink()
    error, report = await home.failed()
    assert type(error) is BlobMismatchError
    assert (statuses(report)[ARTIFACT], statuses(report)[NOTES]) == (
        ItemStatus.MISMATCH,
        ItemStatus.ABSENT,
    )


async def test_a_lock_from_a_second_home_verifies_without_its_manifest(
    home: Home, tmp_path: Path
) -> None:
    """The same snapshot, written by another run: its manifest is `absent`."""
    second = Home(tmp_path / "second")
    second.make()
    second.run_lock()
    report = await home.verify(second.lock)
    found = statuses(report)
    assert found.pop(MANIFEST) is ItemStatus.ABSENT
    assert set(found.values()) == {ItemStatus.OK}
    assert read_lock(second.lock.read_bytes()).snapshot_id == report.snapshot_id


async def test_another_expected_id_fails_before_the_store_opens(
    home: Home, tmp_path: Path
) -> None:
    """Exit 4, while the store's location could not even be opened."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory\n", encoding="utf-8")
    snapshot_id = read_lock(home.lock.read_bytes()).snapshot_id
    other = "sha256:" + "0" * 64
    with raises_exactly(
        UnexpectedSnapshotIdError,
        f"the lock's snapshot ID is {snapshot_id}, not the one expected",
    ):
        await home.verify(
            environ={**home.environ, "PROVSNAP_HOME": str(blocked)}, expect_id=other
        )


async def test_the_expected_id_passes(home: Home) -> None:
    """The lock's own ID."""
    snapshot_id = read_lock(home.lock.read_bytes()).snapshot_id
    assert (await home.verify(expect_id=snapshot_id)).ok


async def test_an_oversize_lock_is_refused_at_once(home: Home, tmp_path: Path) -> None:
    """Exit 2, before anything parses it."""
    oversize = tmp_path / "oversize.lock"
    with oversize.open("wb") as handle:
        handle.truncate(MAX_LOCK_SIZE + 1)
    with raises_exactly(
        LockTooLargeError,
        f"the lock '{oversize}' has {MAX_LOCK_SIZE + 1} bytes, and the cap is"
        f" {MAX_LOCK_SIZE}",
    ):
        await home.verify(oversize)


async def test_a_fifo_as_the_lock_is_refused_at_once(
    home: Home, tmp_path: Path
) -> None:
    """Exit 2, without a wait for a writer."""
    fifo = tmp_path / "lock.fifo"
    os.mkfifo(fifo)
    with raises_exactly(
        InputFileRefusedError, f"the lock '{fifo}' is refused: it is a FIFO"
    ):
        await home.verify(fifo)


async def test_a_missing_store_reports_every_item_absent(
    home: Home, tmp_path: Path
) -> None:
    """Exit 5, the store's location, and nothing is created."""
    missing = tmp_path / "nowhere" / "store"
    environ = {**home.environ, "PROVSNAP_HOME": str(missing)}
    with pytest.raises(VerifyAbsentError) as caught:
        await home.verify(environ=environ)
    report = report_of(caught.value)
    assert report is not None
    assert report.store == missing
    assert set(statuses(report).values()) == {ItemStatus.ABSENT}
    assert [key(one) for one in report.items] == [ARTIFACT, ITEMS, NOTES, MANIFEST]
    assert report.notices == (
        (
            f"no store lies at {missing}, so every item is absent; provsnap store"
            " rebuild restores a store's catalog from its files"
        ),
    )
    assert exit_status(caught.value) == 5
    assert not (tmp_path / "nowhere").exists()


async def test_a_store_without_its_catalog_finds_no_artifact(home: Home) -> None:
    """The tables still verify; the artifact and the blobs are absent."""
    (home.store / CATALOG).unlink()
    error, report = await home.failed()
    assert type(error) is VerifyAbsentError
    found = statuses(report)
    assert (found[ARTIFACT], found[ITEMS], found[NOTES]) == (
        ItemStatus.ABSENT,
        ItemStatus.OK,
        ItemStatus.OK,
    )
    assert report.notices == (
        (
            f"the store at {home.store} has no catalog, so no blob can be found;"
            " provsnap store rebuild restores it from the store's files"
        ),
    )


async def test_a_manifest_that_disagrees_with_the_lock_is_a_mismatch(
    home: Home,
) -> None:
    """A manifest of other bytes under the lock's name: exit 4."""
    path = home.manifest()
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b"\n")
    error, report = await home.failed()
    assert type(error) is ManifestMismatchError
    assert statuses(report)[MANIFEST] is ItemStatus.MISMATCH


async def test_a_version_one_catalog_is_migrated(home: Home) -> None:
    """The blobs' rows, in a catalog of version 1, are found after its migration."""
    disk, access = SystemDisk(), Access(user=os.geteuid())
    raws = [
        f"sha256:{path.name}"
        for path in (home.store / "blobs").rglob("*")
        if path.is_file()
    ]
    rows: list[tuple[BlobRecord, frozenset[ContentEncoding]]] = []
    root = StoreRoot.open(disk, home.store, access)
    try:
        async with await SqliteCatalog.open(
            root, home.store, clock=SystemClock()
        ) as catalog:
            for raw in raws:
                record = await catalog.blob(raw)
                assert record is not None
                rows.append((record, await catalog.encodings(raw)))
        (home.store / CATALOG).unlink()
        first = CatalogSettings(history=(SCHEMA,))
        async with await SqliteCatalog.open(
            root, home.store, clock=SystemClock(), settings=first
        ) as catalog:
            for record, encodings in rows:
                for encoding in encodings:
                    await catalog.add_blob(record, encoding)
    finally:
        root.close()
    assert _user_version(home.store / CATALOG) == 1
    report = await home.verify()
    assert set(statuses(report).values()) == {ItemStatus.OK}
    assert _user_version(home.store / CATALOG) == 2


def _user_version(path: Path) -> int:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        (version,) = connection.execute("PRAGMA user_version").fetchone()
    return int(version)


async def test_verify_sends_nothing_to_a_url_in_the_lock_s_context(
    home: Home,
) -> None:
    """A canary URL as the upstream state: the canary sees no connection."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as canary:
        canary.bind(("127.0.0.1", 0))
        canary.listen()
        url = f"http://127.0.0.1:{canary.getsockname()[1]}/canary"
        text = home.lock.read_text(encoding="utf-8")
        assert text.count('"upstream_state": "serial 2"') == 1
        home.lock.write_text(
            text.replace('"upstream_state": "serial 2"', f'"upstream_state": "{url}"'),
            encoding="utf-8",
        )
        report = await home.verify()
        assert set(statuses(report).values()) == {ItemStatus.OK}
        canary.settimeout(0)
        with pytest.raises(BlockingIOError):
            canary.accept()


# The command.


def _command(args: list[str], environ: Mapping[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = run(args, printer=Printer(out, err), environ=environ)
    return status, out.getvalue(), err.getvalue()


def test_the_command_prints_each_item(home: Home) -> None:
    """One line for each item, its status first, and exit 0."""
    status, out, err = _command(["verify", str(home.lock)], home.environ)
    assert (status, err) == (0, "")
    lines = out.splitlines()
    snapshot_id = read_lock(home.lock.read_bytes()).snapshot_id
    assert lines[:2] == [f"snapshot {snapshot_id}", f"store {home.store}"]
    assert [line.split(" ")[:2] for line in lines[2:]] == [
        ["ok", "artifact"],
        ["ok", "table"],
        ["ok", "table"],
        ["ok", "manifest"],
        ["ok", "blob"],
        ["ok", "blob"],
        ["ok", "blob"],
    ]


def test_the_command_prints_the_report_of_a_failure(home: Home) -> None:
    """The items, then the failure, with exit 5; and the same in JSON."""
    run_blocking(home.verify)
    (home.store / CATALOG).unlink()
    status, out, err = _command(["verify", str(home.lock)], home.environ)
    assert status == 5
    assert "absent artifact " in out
    assert "verify.absent" in err
    status, out, _ = _command(["verify", "--json", str(home.lock)], home.environ)
    shown = json.loads(out)
    assert (status, shown["exit_code"]) == (5, 5)
    statuses_shown = [one["status"] for one in shown["result"]["items"]]
    assert statuses_shown[:3] == ["absent", "ok", "ok"]

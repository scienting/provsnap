# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `gc` and `store rebuild`, `provsnap._engine.upkeep` (ADR 0080).

One `lock` of the fixture's recipe runs once for the module, in a home of
its own: the user's home, the state directory, the store, and a working
directory, all read from an environment that the test builds. Each test
copies that home and works on its copy.
"""

import ast
import hashlib
import importlib
import inspect
import io
import json
import os
import pwd
import random
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath

import pyarrow.parquet as pq
import pytest
from exact_errors import raises_exactly

from provsnap._clock import SystemClock
from provsnap._core.errors import IntegrityError
from provsnap._core.reader import read_lock
from provsnap._engine.api import one_of
from provsnap._engine.bridge import run_blocking
from provsnap._engine.locking import lock_run
from provsnap._engine.upkeep import (
    GRACE_PERIOD,
    gc_run,
    manifest_digests,
    rebuild_run,
    user_home,
)
from provsnap._engine.verifying import verify_run
from provsnap._store.disk import Access
from provsnap._store.errors import StoreLockedError, StoreUnusableError
from provsnap._store.layout import CATALOG, blob_path
from provsnap._store.maintenance import SkipReason
from provsnap._store.store import open_run
from provsnap.cli.app import run
from provsnap.cli.output import Printer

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

IDS = "a001\na002\na000\nz999\n"

UNREFERENCED = b"a blob that no snapshot references\n"
RAW = f"sha256:{hashlib.sha256(UNREFERENCED).hexdigest()}"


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

    def blobs(self) -> set[str]:
        """The `raw_sha256` of each blob file in the store.

        Returns:
            The digests.
        """
        return {
            f"sha256:{path.name}"
            for path in (self.store / "blobs").rglob("*")
            if path.is_file()
        }

    def plant(self) -> None:
        """Put a blob that no snapshot references in the store, as a run would."""
        path = self.store / blob_path(RAW)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.parent.chmod(0o700)
        path.write_bytes(UNREFERENCED)
        path.chmod(0o444)

    async def verified(self) -> bool:
        """Whether the home's lock verifies against its store.

        Returns:
            Whether it does.
        """
        report = await one_of(lambda: verify_run(self.lock, environ=self.environ))
        return report.ok


@pytest.fixture(scope="module")
def locked(tmp_path_factory: pytest.TempPathFactory) -> Home:
    """A home where `lock` ran once on the fixture's recipe."""
    home = Home(tmp_path_factory.mktemp("locked"))
    for name in ("home", "state", "work"):
        (home.base / name).mkdir()
    (home.base / "work" / "ids.txt").write_text(IDS, encoding="utf-8")
    recipe = home.base / "work" / "recipe.toml"
    recipe.write_text(RECIPE, encoding="utf-8")
    environ = home.environ
    run_blocking(
        lambda: one_of(lambda: lock_run(recipe, environ=environ, output=home.lock))
    )
    return home


@pytest.fixture
def home(locked: Home, tmp_path: Path) -> Home:
    """A copy of the locked home, for one test to change."""
    copy = Home(tmp_path / "home")
    shutil.copytree(locked.base, copy.base, symlinks=True)
    return copy


def test_the_grace_period_is_two_weeks() -> None:
    """The default of ADR 0080."""
    assert timedelta(days=14) == GRACE_PERIOD


def test_the_home_comes_from_the_mapping_or_the_user_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`HOME` from the mapping passed; else the user database, never the process."""
    monkeypatch.setenv("HOME", str(tmp_path / "process"))
    database = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    assert database != tmp_path / "process"
    assert user_home({"HOME": str(tmp_path / "passed")}) == tmp_path / "passed"
    assert user_home({}) == database
    assert user_home({"HOME": ""}) == database


RUNS = ("locking", "verifying", "upkeep")
"""The modules of the runs, which read the home from the mapping passed."""


@pytest.mark.parametrize("name", RUNS)
def test_no_run_reads_the_process_s_environment(name: str) -> None:
    """No `os.environ`, `os.getenv`, or `Path.home`, which reads `HOME` from it."""
    module = importlib.import_module(f"provsnap._engine.{name}")
    read = {
        (node.value.id, node.attr)
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    }
    assert read.isdisjoint(
        {("os", "environ"), ("os", "environb"), ("os", "getenv"), ("Path", "home")}
    )


def test_a_manifest_s_digests_are_its_rows_raw_digests() -> None:
    """One `raw_sha256` for each row, in order."""
    rows = [
        {
            "artifact": None,
            "content_encoding": "identity",
            "content_sha256": f"sha256:{digit * 64}",
            "finished_at": "2026-12-07T00:00:00Z",
            "kind": "planning",
            "raw_sha256": f"sha256:{digit * 64}",
            "size": 1,
            "source": "fixture",
            "started_at": "2026-12-07T00:00:00Z",
            "url": f"https://fixtures.provsnap.invalid/{digit}.json",
        }
        for digit in "ab"
    ]
    data = "".join(
        json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows
    ).encode()
    assert manifest_digests(data) == [f"sha256:{'a' * 64}", f"sha256:{'b' * 64}"]


def test_a_manifest_that_is_not_one_is_refused() -> None:
    """The core's strict reader refuses it."""
    with raises_exactly(
        IntegrityError,
        "line 1 of the retrieval manifest is not JSON as a lock's text is read:"
        " lock.invalid_json",
    ):
        manifest_digests(b"not a manifest\n")


async def test_gc_keeps_every_referenced_blob_and_removes_another(home: Home) -> None:
    """With no grace, the planted blob goes, and the lock still verifies."""
    before = home.blobs()
    home.plant()
    collected = await gc_run(environ=home.environ, grace=timedelta(0))
    assert collected.blobs == (RAW,)
    assert home.blobs() == before
    assert await home.verified()


async def test_gc_keeps_a_blob_within_its_grace(home: Home) -> None:
    """The default grace keeps the planted blob, which was just written."""
    home.plant()
    collected = await gc_run(environ=home.environ)
    assert collected.blobs == ()
    assert RAW in home.blobs()


async def test_gc_with_a_damaged_manifest_removes_nothing(home: Home) -> None:
    """Exit 7: no blob can be known to be unused."""
    home.plant()
    lock = read_lock(home.lock.read_bytes())
    named = lock.context.retrieval_manifest
    assert named is not None
    directory = home.store / "snapshots" / lock.snapshot_id.removeprefix("sha256:")
    manifest = directory / named.name
    manifest.chmod(0o600)
    manifest.write_bytes(b"not a manifest\n")
    with raises_exactly(
        StoreUnusableError,
        f"the store's {manifest.relative_to(home.store)} is not the retrieval"
        " manifest that snapshot.lock names, so the blobs that the snapshot"
        " references cannot be told",
    ):
        await gc_run(environ=home.environ, grace=timedelta(0))
    assert RAW in home.blobs()


HELD = (
    "another provsnap process holds the store's store.lock, so the store cannot be"
    " held exclusively; try again once no other provsnap process uses it"
)
"""The message of `store.locked` for a store that a run holds."""


async def test_gc_and_the_rebuild_fail_at_once_while_a_run_holds_the_store(
    home: Home,
) -> None:
    """Each fails with `store.locked`, exit 7, and removes nothing."""
    home.plant()
    noticed: list[str] = []
    async with open_run(
        home.environ,
        platform=sys.platform,
        home=home.base / "home",
        access=Access(user=os.geteuid()),
        clock=SystemClock(),
        source=random.SystemRandom(),
        notice=noticed.append,
    ):
        with raises_exactly(StoreLockedError, HELD):
            await gc_run(environ=home.environ, grace=timedelta(0))
        with raises_exactly(StoreLockedError, HELD):
            await rebuild_run(environ=home.environ)
    assert RAW in home.blobs()
    assert noticed == []


async def test_a_deleted_catalog_is_rebuilt_from_the_files(home: Home) -> None:
    """Every blob, table, and snapshot gets its rows, and the lock verifies."""
    (home.store / CATALOG).unlink()
    rebuilt = await rebuild_run(environ=home.environ)
    assert (rebuilt.indexed, rebuilt.record_sets, rebuilt.snapshots) == (4, 2, 1)
    assert rebuilt.skipped == ()
    assert await home.verified()


async def test_the_rebuild_skips_a_damaged_table_with_its_name(home: Home) -> None:
    """The table that fails its verification gets no row, and is named."""
    (table,) = [
        path
        for path in (home.store / "tables").rglob("records.parquet")
        if pq.ParquetFile(
            path, pre_buffer=False, page_checksum_verification=True
        ).metadata.num_rows
    ][:1]
    data = bytearray(table.read_bytes())
    metadata = (
        pq.ParquetFile(table, pre_buffer=False, page_checksum_verification=True)
        .metadata.row_group(0)
        .column(0)
    )
    start = (
        metadata.dictionary_page_offset
        if metadata.has_dictionary_page
        else metadata.data_page_offset
    )
    data[start + metadata.total_compressed_size - 1] ^= 1
    table.chmod(0o600)
    table.write_bytes(bytes(data))
    rebuilt = await rebuild_run(environ=home.environ)
    assert rebuilt.record_sets == 1
    (skipped,) = rebuilt.skipped
    assert skipped.path == PurePosixPath(table.relative_to(home.store).as_posix())
    assert skipped.reason is SkipReason.TABLE_INVALID


# The commands.


def _command(args: list[str], environ: Mapping[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = run(args, printer=Printer(out, err), environ=environ)
    return status, out.getvalue(), err.getvalue()


def test_the_gc_command_prints_what_it_removed(home: Home) -> None:
    """A line of counts and one for the blob; the same in JSON."""
    home.plant()
    status, out, err = _command(["gc", "--grace-days", "0"], home.environ)
    assert (status, err) == (0, "")
    assert out.splitlines() == [
        "removed 1 blobs and 0 temporary files",
        f"blob {RAW}",
    ]
    status, out, _ = _command(["gc", "--json"], home.environ)
    assert status == 0
    assert json.loads(out)["result"] == {"blobs": [], "temporaries": []}


@pytest.mark.parametrize(
    ("days", "bound"),
    [
        ("-1", "greater than or equal to 0"),
        ("1000000000", "less than or equal to 999999999"),
    ],
)
def test_a_grace_out_of_range_is_a_usage_error(
    home: Home, days: str, bound: str
) -> None:
    """Exit 2, from the parsing: below zero, or past the days of a `timedelta`."""
    status, out, err = _command(["gc", "--grace-days", days], home.environ)
    assert (status, out) == (2, "")
    assert err == (
        "Usage: provsnap gc [OPTIONS]\n"
        "Try 'provsnap gc --help' for help.\n"
        f"error: usage: Invalid value for '--grace-days': Input should be {bound}\n"
    )


def test_the_longest_grace_runs_and_removes_nothing(home: Home) -> None:
    """The bound itself is a grace that no file's age passes."""
    home.plant()
    status, out, err = _command(["gc", "--grace-days", "999999999"], home.environ)
    assert (status, out, err) == (0, "removed 0 blobs and 0 temporary files\n", "")


def test_the_rebuild_command_prints_its_counts(home: Home) -> None:
    """A line of counts, and each skipped entry with its reason."""
    (home.store / "tables" / "stray").write_bytes(b"")
    status, out, err = _command(["store", "rebuild"], home.environ)
    assert (status, err) == (0, "")
    assert out.splitlines() == [
        "indexed 4 blobs, 2 record sets, and 1 snapshots",
        "skipped tables/stray (unexpected)",
    ]
    status, out, _ = _command(["store", "rebuild", "--json"], home.environ)
    assert status == 0
    assert json.loads(out)["result"] == {
        "blobs": 4,
        "record_sets": 2,
        "snapshots": 1,
        "skipped": [{"path": "tables/stray", "reason": "unexpected"}],
    }

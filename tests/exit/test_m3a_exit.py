# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The engine milestone's exit tests: one recipe, locked, verified, and kept.

The exit recipe beside this module selects the fixture's two record sets,
from an ID file with a removed and an absent ID, at a past `as_of`. Each
test runs `python -m provsnap` in a child process with a new and empty
home, state directory, and store, and the network guard of the session. The
two locks that give the recipe's ID run through the launcher of
`fault.test_engine_interrupt`, which also reports each Internet socket,
connection, and name lookup that the child made. The tests show:

- Two locks of the recipe in two homes of their own give one snapshot ID,
  the one committed here, and open no socket. `test-all` runs this file on
  every Python minor, so the ID is the same on each.
- `verify` catches one flipped byte in any item, and names that item and no
  other: each blob, pinned, observed, and read while planning, the retrieval
  manifest, and a data page of each table, which the table's metadata
  locates (`data_page_offset`). An untouched store verifies, and so does
  the second home's lock against the first home's store, its manifest
  absent (ADR 0088).
- Each record set's license counts sum to its records and equal the counts
  of its table's `_license` column.
- The witnesses, `python -m storecheck` and `python -m tablecheck`, the
  latter running the blind verifier, find no violation.
- A repeated `lock` keeps the first valid `snapshot.lock`, adds its own
  manifest and journal link beside it, and writes its own bytes to the
  output, which then verifies (ADR 0088).
- A request ceiling above the planning reads and below them and the planned
  requests together fails the run with `plan.over_ceiling`, exit 2, before
  any planned request (ADR 0089).
- `gc` with a grace of zero days removes no referenced blob, and removes
  the one blob that a failed run left; a rebuild of a deleted catalog
  restores every row (ADR 0080).
- `provsnap.lock` and `provsnap.aio.lock` give the committed ID.

Each test that changes a store works on a store of its own: a copy of the
first home's, or one that it locks itself.
"""

import io
import json
import shutil
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

import provsnap
from fault.harness import HANG_GUARD
from fault.store_child import catalog_rows
from fault.test_engine_interrupt import (
    OWN_SETTINGS,
    child_environment,
    journal_events,
    json_object,
    launched,
    run_provsnap,
)
from provsnap import aio
from provsnap._net.events import AttemptEvent
from provsnap._store.layout import (
    BLOBS,
    CATALOG,
    HOME_VARIABLE,
    MANIFEST_PREFIX,
    MANIFEST_SUFFIX,
    SNAPSHOT_LOCK_NAME,
    TABLE_NAME,
    TABLES,
    blob_path,
    catalog_journal,
    catalog_side_files,
    journal_path,
    snapshot_directory,
    snapshot_journal_path,
)
from provsnap._store.tables import RECORD_SET_KEY
from provsnap.sources.fixture.adapter import (
    ITEMS,
    LISTING_URL,
    NOTES,
    NOTES_URL,
    ORIGIN,
    index_url,
    items_url,
)
from tablecheck import read_pages

SNAPSHOT_ID = "sha256:272951932eabcecfb953eba276c7113f478c1197ec4f4985686f80edc45756c1"
"""The snapshot ID of the exit recipe, the same on every Python minor."""

EXIT = Path(__file__).resolve().parent
"""This directory, which holds the exit recipe and its ID file."""

RECIPE = EXIT / "recipe.toml"
"""The exit recipe."""

RELEASE = "2026.1"
"""The fixture's release that the recipe's `as_of` resolves to."""

BLOB_URLS = (LISTING_URL, index_url(RELEASE), items_url(RELEASE), NOTES_URL)
"""The URL of each blob that a lock of the recipe reads: the release listing
and the release's index while planning, the pinned items file, and the
observed notes."""

LICENSES = {
    ITEMS: {"CC0-1.0": 4},
    NOTES: {"CC0-1.0": 4},
}
"""The license counts of each record set of the exit recipe's lock. The
fixture's release 2026.1 holds four of the requested items, `a001` to
`a004`, and its notes hold four, `a001`, `a002`, `a004`, and `a005`. The
registry tags the records of both record sets `CC0-1.0`, as the fixture's
data are dedicated."""

REPORTED = len(BLOB_URLS) + 3
"""The items of a `verify` report of the exit recipe's lock: its blobs, its
retrieval manifest, and the tables of its two record sets."""

REPORTED_WITHOUT_MANIFEST = 4
"""The items of that report when the manifest fails its check: the pinned
artifact, the two tables, and the manifest. The blobs that only the manifest
lists are not reported, since their digests come from the manifest."""

PLANNING_READS = 2
"""The requests that planning sends: the release listing and the index."""

LATER_RECIPE = """\
name = "m3a-exit-later"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-09-01

[source.select]
ids = ["a001"]
"""
"""A recipe of the fixture's later release, 2026.2, whose index no lock of the
exit recipe reads. Its `as_of` is that release's date, also the newest
release's, since a lock refuses an `as_of` after the newest release."""

STATUSES = frozenset({"ok", "absent", "mismatch"})
"""The statuses of an item of a `verify` report."""

DATA_PAGES = frozenset({0, 3})
"""The kinds of a Parquet data page, of the first and the second version."""

CATALOG_QUERIES = (
    "SELECT * FROM blobs",
    "SELECT * FROM record_sets",
    "SELECT * FROM snapshots",
    "SELECT * FROM snapshot_record_sets",
)
"""The rows of each of the catalog's tables that the rebuild restores from
the files: the blobs, the record sets, the snapshots, and their record sets."""


@dataclass(frozen=True, slots=True)
class Home:
    """A home in which the exit recipe was locked.

    Attributes:
        base: The test's directory, which holds the home, state, and store.
        store: The store's root.
        lock: The lock that the run wrote.
        sockets: Each use of the network that the run's process made.
    """

    base: Path
    store: Path
    lock: Path
    sockets: list[str]


def _locked(base: Path) -> Home:
    lock = base / "exit.lock"
    with launched(base, ["lock", str(RECIPE), "--output", str(lock)]) as child:
        status, _, err = child.wait()
    assert status == 0, err
    return Home(base=base, store=base / "store", lock=lock, sockets=child.sockets())


@pytest.fixture(scope="module")
def homes(tmp_path_factory: pytest.TempPathFactory) -> tuple[Home, Home]:
    """Lock the exit recipe in two homes of their own, one after the other.

    Args:
        tmp_path_factory: Makes each home's directory.

    Returns:
        The two homes.
    """
    first = _locked(tmp_path_factory.mktemp("first"))
    second = _locked(tmp_path_factory.mktemp("second"))
    return first, second


def _lock(path: Path) -> dict[str, object]:
    return json_object(json.loads(path.read_bytes()))


def _member(value: object, *keys: str) -> object:
    for key in keys:
        assert isinstance(value, dict)
        value = value[key]
    return value


def _snapshot_id(path: Path) -> str:
    found = _member(_lock(path), "snapshot_id")
    assert isinstance(found, str)
    return found


def _manifest_name(path: Path) -> str:
    found = _member(_lock(path), "context", "retrieval_manifest", "name")
    assert isinstance(found, str)
    return found


def _run_id(manifest: str) -> str:
    assert manifest.startswith(MANIFEST_PREFIX)
    assert manifest.endswith(MANIFEST_SUFFIX)
    return manifest.removeprefix(MANIFEST_PREFIX).removesuffix(MANIFEST_SUFFIX)


def _snapshot(store: Path, lock: Path) -> Path:
    return store / snapshot_directory(_snapshot_id(lock))


def _manifest_rows(store: Path, lock: Path) -> list[dict[str, object]]:
    path = _snapshot(store, lock) / _manifest_name(lock)
    return [json_object(json.loads(line)) for line in path.read_bytes().splitlines()]


def _blob(store: Path, lock: Path, url: str) -> Path:
    # The blob of the manifest's one row for a URL.
    (row,) = [row for row in _manifest_rows(store, lock) if row["url"] == url]
    raw = row["raw_sha256"]
    assert isinstance(raw, str)
    return store / blob_path(raw)


def _parquet(data: bytes) -> pq.ParquetFile:
    return pq.ParquetFile(
        io.BytesIO(data), pre_buffer=False, page_checksum_verification=True
    )


def _tables(store: Path) -> dict[str, Path]:
    # Each table of the store, by the record-set name in its metadata.
    found: dict[str, Path] = {}
    for path in sorted((store / TABLES).glob(f"*/{TABLE_NAME}")):
        metadata = _parquet(path.read_bytes()).schema_arrow.metadata
        assert metadata is not None
        found[metadata[RECORD_SET_KEY].decode()] = path
    return found


def _blob_files(store: Path) -> set[Path]:
    return {path for path in (store / BLOBS).rglob("*") if path.is_file()}


def _copy(store: Path, base: Path) -> Path:
    # A copy of a store at rest, as the test's own store.
    copy = base / "store"
    shutil.copytree(store, copy, symlinks=True)
    return copy


def _flip(path: Path, offset: int) -> None:
    # Flips the lowest bit of one byte, and keeps the file's mode.
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode | stat.S_IWUSR)
    with path.open("r+b") as file:
        file.seek(offset)
        (byte,) = file.read(1)
        file.seek(offset)
        file.write(bytes([byte ^ 1]))
    path.chmod(mode)


def _data_page_byte(path: Path) -> int:
    # The first byte of the data of the first column's first data page, which
    # the column chunk's metadata locates.
    data = path.read_bytes()
    column = _parquet(data).metadata.row_group(0).column(0)
    start = column.dictionary_page_offset or column.data_page_offset
    pages = read_pages(
        lambda size, offset: data[offset : offset + size],
        start,
        column.total_compressed_size,
    )
    (page,) = [page for page in pages if page.offset == column.data_page_offset]
    assert page.kind in DATA_PAGES
    assert page.compressed_size > 0
    return page.offset + page.header_size


def _items(value: object) -> list[dict[str, object]]:
    # Each item of a `verify` report: an object whose status is one of the
    # report's, holding no such object itself.
    if isinstance(value, list):
        return [item for member in value for item in _items(member)]
    if not isinstance(value, dict):
        return []
    inner = [item for member in value.values() for item in _items(member)]
    if inner:
        return inner
    return [json_object(value)] if value.get("status") in STATUSES else []


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for member in value for text in _strings(member)]
    if isinstance(value, dict):
        return [text for member in value.values() for text in _strings(member)]
    return []


def _names(item: dict[str, object], token: str) -> bool:
    return any(token in text for text in _strings(item))


def _verified(
    base: Path, lock: Path, store: Path
) -> tuple[int, dict[str, object], list[dict[str, object]]]:
    # `verify --json` of a lock against a store; its status, its object, and
    # the items of its report.
    done = run_provsnap(
        base, ["verify", str(lock), "--json"], added={HOME_VARIABLE: str(store)}
    )
    assert done.stderr == "", done.stderr
    shown = json_object(json.loads(done.stdout))
    return done.returncode, shown, _items(shown.get("result"))


def test_two_fresh_homes_lock_the_exit_recipe_to_the_committed_id(
    homes: tuple[Home, Home],
) -> None:
    """Both IDs equal the constant, and neither run made a socket of the Internet."""
    first, second = homes
    assert (_snapshot_id(first.lock), _snapshot_id(second.lock)) == (
        SNAPSHOT_ID,
        SNAPSHOT_ID,
    )
    assert (first.sockets, second.sockets) == ([], [])


@dataclass(frozen=True, slots=True)
class Flip:
    """One item whose byte a test flips.

    Attributes:
        file: Finds the item's file in a store, from the lock.
        offset: Finds the byte to flip in the file.
        token: Text that the report's item for it holds: a URL's last part,
            the manifest's name, or a record set's name.
        code: The code of the error that `verify` fails with.
        reported: How many items the report then holds.
    """

    file: Callable[[Path, Path], Path]
    offset: Callable[[Path], int]
    token: Callable[[Path], str]
    code: str
    reported: int = REPORTED


def _blob_flip(url: str) -> Flip:
    return Flip(
        file=lambda store, lock: _blob(store, lock, url),
        offset=lambda path: path.stat().st_size // 2,
        token=lambda _lock: url.rsplit("/", 1)[1],
        code="store.blob_mismatch",
    )


def _table_flip(name: str) -> Flip:
    return Flip(
        file=lambda store, _lock: _tables(store)[name],
        offset=_data_page_byte,
        token=lambda _lock: name,
        code="store.table_unreadable",
    )


FLIPS = {
    "listing": _blob_flip(LISTING_URL),
    "index": _blob_flip(index_url(RELEASE)),
    "items-file": _blob_flip(items_url(RELEASE)),
    "notes-response": _blob_flip(NOTES_URL),
    "manifest": Flip(
        file=lambda store, lock: _snapshot(store, lock) / _manifest_name(lock),
        offset=lambda path: path.stat().st_size // 2,
        token=_manifest_name,
        code="store.manifest_mismatch",
        reported=REPORTED_WITHOUT_MANIFEST,
    ),
    "items-table": _table_flip(ITEMS),
    "notes-table": _table_flip(NOTES),
}
"""Each item of the first home's lock, by a name of the test's own."""


@pytest.mark.parametrize("item", list(FLIPS))
def test_verify_catches_one_flipped_byte_and_names_its_item(
    tmp_path: Path, homes: tuple[Home, Home], item: str
) -> None:
    """Exit 4, with the item's code, one mismatch, that item's, and every other `ok`.

    Every item is reported, except the blobs listed only by a manifest that
    fails its check.
    """
    first, _ = homes
    flip = FLIPS[item]
    store = _copy(first.store, tmp_path)
    path = flip.file(store, first.lock)
    _flip(path, flip.offset(path))
    status, shown, items = _verified(tmp_path, first.lock, store)
    assert (status, _member(shown, "error", "code")) == (4, flip.code)
    assert len(items) == flip.reported, items
    mismatched = [found for found in items if found["status"] != "ok"]
    assert len(mismatched) == 1, mismatched
    assert mismatched[0]["status"] == "mismatch", mismatched
    assert _names(mismatched[0], flip.token(first.lock)), mismatched


def test_verify_of_an_untouched_store_reports_every_item_ok(
    tmp_path: Path, homes: tuple[Home, Home]
) -> None:
    """Four blobs, the manifest, and two tables, all `ok`: exit 0."""
    first, _ = homes
    status, shown, items = _verified(tmp_path, first.lock, first.store)
    assert (status, shown["ok"]) == (0, True)
    assert [found["status"] for found in items] == ["ok"] * REPORTED


def test_the_second_home_s_lock_verifies_against_the_first_home_s_store(
    tmp_path: Path, homes: tuple[Home, Home]
) -> None:
    """Exit 0, with the second run's manifest absent and every other item `ok`."""
    first, second = homes
    assert _manifest_name(second.lock) != _manifest_name(first.lock)
    status, _, items = _verified(tmp_path, second.lock, first.store)
    assert status == 0
    assert len(items) == REPORTED_WITHOUT_MANIFEST, items
    absent = [found for found in items if found["status"] == "absent"]
    assert len(absent) == 1, items
    assert _names(absent[0], _manifest_name(second.lock))
    assert all(found["status"] == "ok" for found in items if found not in absent)


def _by_name(entries: object, key: str) -> dict[str, Any]:
    # One member of each entry of a list of the lock's, by the entry's name.
    assert isinstance(entries, list)
    found: dict[str, Any] = {}
    for entry in entries:
        assert isinstance(entry, dict)
        found[entry["name"]] = entry[key]
    return found


def test_license_counts_sum_to_the_records_and_count_the_license_column(
    homes: tuple[Home, Home],
) -> None:
    """For each record set: the lock's records, its licenses, and its table agree."""
    first, _ = homes
    lock = _lock(first.lock)
    counts = _by_name(_member(lock, "content", "record_sets"), "records")
    licenses = _by_name(_member(lock, "licensing", "record_sets"), "licenses")
    tables = _tables(first.store)
    assert licenses == LICENSES
    assert set(counts) == set(tables) == set(LICENSES)
    for name, path in tables.items():
        table = _parquet(path.read_bytes())
        column = Counter[str]()
        for batch in table.iter_batches(columns=["_license"], use_threads=False):
            column.update(batch.column(0).to_pylist())
        assert sum(licenses[name].values()) == counts[name] == table.metadata.num_rows
        assert dict(column) == licenses[name]


def _witness(base: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    # The command is this interpreter running a witness of the tests' own on
    # paths that the test chose.
    return subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-m", module, *args],
        env=child_environment(base),
        cwd=base,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HANG_GUARD,
        check=False,
    )


def test_the_witnesses_find_no_violation(
    tmp_path: Path, homes: tuple[Home, Home]
) -> None:
    """`storecheck` on the first home's store, and `tablecheck` on its lock."""
    first, _ = homes
    stored = _witness(tmp_path, "storecheck", str(first.store), "--root-created")
    assert stored.returncode == 0, stored.stdout + stored.stderr
    tabled = _witness(tmp_path, "tablecheck", str(first.lock), str(first.store))
    assert tabled.returncode == 0, tabled.stdout + tabled.stderr


def test_a_repeated_lock_keeps_the_first_lock_and_adds_its_own_manifest(
    tmp_path: Path,
) -> None:
    """The ID holds; `snapshot.lock` is the first run's; each run has its files."""
    first = tmp_path / "first.lock"
    second = tmp_path / "second.lock"
    for output in (first, second):
        done = run_provsnap(tmp_path, ["lock", str(RECIPE), "--output", str(output)])
        assert done.returncode == 0, done.stderr
    assert _snapshot_id(first) == _snapshot_id(second) == SNAPSHOT_ID
    store = tmp_path / "store"
    snapshot = _snapshot(store, first)
    assert (snapshot / SNAPSHOT_LOCK_NAME).read_bytes() == first.read_bytes()
    assert second.read_bytes() != first.read_bytes()
    manifests = [_manifest_name(first), _manifest_name(second)]
    assert sorted(manifests) == sorted(
        path.name for path in snapshot.glob(f"{MANIFEST_PREFIX}*")
    )
    for manifest in manifests:
        run_id = _run_id(manifest)
        link = store / snapshot_journal_path(_snapshot_id(first), run_id)
        assert link.samefile(store / journal_path(run_id))
    for output in (first, second):
        status, _, _ = _verified(tmp_path, output, store)
        assert status == 0


@pytest.mark.parametrize("ceiling", [PLANNING_READS, PLANNING_READS + 1])
def test_a_ceiling_below_the_plan_exits_2_before_any_planned_request(
    tmp_path: Path, ceiling: int
) -> None:
    """`plan.over_ceiling`, no lock written, and only the planning reads sent."""
    output = tmp_path / "over.lock"
    flag = f"{ORIGIN}={ceiling}"
    args = ["lock", str(RECIPE), "--output", str(output), "--max-requests", flag]
    done = run_provsnap(tmp_path, [*args, "--json"])
    assert done.returncode == 2, done.stderr
    assert _member(json.loads(done.stdout), "error", "code") == "plan.over_ceiling"
    assert not output.exists()
    sent = [
        event.target
        for event in journal_events(tmp_path / "store")
        if isinstance(event, AttemptEvent)
    ]
    assert sent == [
        LISTING_URL.removeprefix(ORIGIN),
        index_url(RELEASE).removeprefix(ORIGIN),
    ]


def test_gc_keeps_every_referenced_blob_and_removes_one_that_a_failed_run_left(
    tmp_path: Path,
) -> None:
    """A run over its ceiling stores the later index, which nothing references."""
    lock = tmp_path / "exit.lock"
    done = run_provsnap(tmp_path, ["lock", str(RECIPE), "--output", str(lock)])
    assert done.returncode == 0, done.stderr
    store = tmp_path / "store"
    referenced = _blob_files(store)
    assert referenced == {_blob(store, lock, url) for url in BLOB_URLS}
    later = tmp_path / "later.toml"
    later.write_text(LATER_RECIPE)
    flag = f"{ORIGIN}={PLANNING_READS}"
    args = ["lock", str(later), "--max-requests", flag, "--json"]
    done = run_provsnap(tmp_path, args)
    assert done.returncode == 2, done.stderr
    assert _member(json.loads(done.stdout), "error", "code") == "plan.over_ceiling"
    left = _blob_files(store) - referenced
    assert len(left) == 1
    done = run_provsnap(tmp_path, ["gc", "--grace-days", "0", "--json"])
    assert done.returncode == 0, done.stderr
    assert _blob_files(store) == referenced


def test_a_rebuild_of_a_deleted_catalog_restores_every_row(
    tmp_path: Path, homes: tuple[Home, Home]
) -> None:
    """The blobs, the record sets, the snapshot, and its record sets."""
    first, _ = homes
    store = _copy(first.store, tmp_path)

    def rows(scratch: str) -> list[list[tuple[object, ...]]]:
        # Each table's rows in an order of their own, each read from a copy.
        return [
            sorted(catalog_rows(store, tmp_path / f"{scratch}-{n}", query), key=repr)
            for n, query in enumerate(CATALOG_QUERIES)
        ]

    before = rows("before")
    assert [len(found) for found in before] == [len(BLOB_URLS), 2, 1, 2]
    for path in (CATALOG, *catalog_side_files(CATALOG), catalog_journal(CATALOG)):
        (store / path).unlink(missing_ok=True)
    done = run_provsnap(
        tmp_path, ["store", "rebuild", "--json"], added={HOME_VARIABLE: str(store)}
    )
    assert done.returncode == 0, done.stderr
    assert rows("after") == before


def _own_settings(monkeypatch: pytest.MonkeyPatch, base: Path) -> Path:
    # A new and empty home, state directory, and store for this process, and
    # no setting of provsnap's own, for a call of the Python API.
    for name in OWN_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for variable, name in [("HOME", "home"), ("XDG_STATE_HOME", "state")]:
        (base / name).mkdir()
        monkeypatch.setenv(variable, str(base / name))
    monkeypatch.setenv(HOME_VARIABLE, str(base / "store"))
    return base / "api.lock"


def test_the_python_api_locks_the_exit_recipe_to_the_committed_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.lock` writes the lock of the committed ID."""
    output = _own_settings(monkeypatch, tmp_path)
    provsnap.lock(RECIPE, output=output)
    assert _snapshot_id(output) == SNAPSHOT_ID


@pytest.mark.anyio
async def test_the_async_api_locks_the_exit_recipe_to_the_committed_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`provsnap.aio.lock` writes the lock of the committed ID, on each backend."""
    output = _own_settings(monkeypatch, tmp_path)
    await aio.lock(RECIPE, output=output)
    assert _snapshot_id(output) == SNAPSHOT_ID

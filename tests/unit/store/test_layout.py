# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the store's pure path rules, `provsnap._store.layout`.

The location is a function of the environment, the platform, and the home
directory, tested with no disk, and a run ID is tested over a fixed clock
and a seeded source. Every path below the root is tested over strings of
every kind, valid or not, so that no string leads a path outside its
directory.
"""

import random
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.errors import InternalError
from provsnap._store.errors import StoreUnusableError
from provsnap._store.layout import (
    APP_DIRECTORY,
    BLOBS,
    CATALOG,
    DATA_VARIABLE,
    HOME_VARIABLE,
    JOURNAL_NAME,
    JOURNAL_SUFFIX,
    MACOS,
    MANIFEST_PREFIX,
    MANIFEST_SUFFIX,
    NAME_BITS,
    NAME_DRAWS,
    ROOT,
    RUN_BITS,
    RUN_ID_PATTERN,
    RUNS,
    SIDE_SUFFIXES,
    SNAPSHOT_LOCK_NAME,
    SNAPSHOT_RUNS_NAME,
    SNAPSHOTS,
    STORE_DIRECTORY,
    STORE_LOCK,
    TABLE_NAME,
    TABLES,
    TMP,
    TemporaryKind,
    blob_digest,
    blob_path,
    catalog_journal,
    catalog_side_files,
    fan_out_directory,
    is_fan_out_name,
    is_run_id,
    is_temporary_name,
    journal_path,
    make_run_id,
    manifest_name,
    manifest_path,
    manifest_run_id,
    run_directory,
    snapshot_digest,
    snapshot_directory,
    snapshot_journal_path,
    snapshot_lock_path,
    store_location,
    table_digest,
    table_directory,
    table_path,
    temporary_name,
    temporary_path,
)

HOME = Path("/home/ada")
HEX = "0123456789abcdef" * 4
DIGEST = f"sha256:{HEX}"
RUN_ID = "20261203T101500Z-1a2b3c4d"
NAME = f"partial-{HEX[:32]}"

BAD_DIGESTS = [
    HEX,
    f"sha256:{HEX.upper()}",
    f"sha256:{HEX[:63]}",
    f"sha256:{HEX}0",
    f"sha512:{HEX}",
    f"SHA256:{HEX}",
    f" sha256:{HEX}",
    f"sha256:{HEX}\n",
    "sha256:" + "\u0660" * 64,
    "sha256:../../../../../../../../../../../../../../../../../../../../x",
    "sha256:" + "/" * 64,
    "",
    untyped(None),
    untyped(b"sha256:" + HEX.encode()),
]
"""Strings that are no digest string: no prefix, uppercase, wrong length,
another algorithm, whitespace, non-ASCII digits, and path syntax."""

BAD_RUN_IDS = [
    "20261203T101500Z-1a2b3c4",
    "20261203T101500Z-1a2b3c4d0",
    "20261203T101500Z-1A2B3C4D",
    "20261203t101500z-1a2b3c4d",
    "2026120T101500Z-1a2b3c4d",
    "20261203T101500Z_1a2b3c4d",
    "20261203T101500Z-1a2b3c4d\n",
    "\uff120261203T101500Z-1a2b3c4d",
    "../20261203T101500Z-1a2b3c4d",
    "",
    untyped(20261203),
]
"""Strings that are no run ID."""

BAD_NAMES = [
    f"partial-{HEX[:31]}",
    f"partial-{HEX[:33]}",
    f"partial-{HEX[:32].upper()}",
    f"other-{HEX[:32]}",
    f"partial{HEX[:32]}",
    f"put-{HEX[:32]}-wal",
    f"snapshot-{HEX[:32]}-shm",
    f"table-{HEX[:32]}-wal",
    f"run-{HEX[:32]}-journal",
    f"manifest-{HEX[:31]}",
    f"tables-{HEX[:32]}",
    f"runs-{HEX[:32]}",
    f"manifests-{HEX[:32]}",
    f"retrieval-{HEX[:32]}",
    f"catalog-{HEX[:32]}-log",
    f"catalog-{HEX[:32]}-wal-shm",
    f"partial-{HEX[:32]}\n",
    f"../partial-{HEX[:32]}",
    f"tmp/partial-{HEX[:32]}",
    "",
    untyped(None),
]
"""Strings that are no temporary name."""


class _Clock:
    """A clock fixed at one wall-clock time; nothing here waits on it."""

    def __init__(self, wall: datetime) -> None:
        self._wall = wall

    def monotonic(self) -> float:
        return 0.0

    def wall(self) -> datetime:
        return self._wall

    async def wait_until(self, when: float) -> None:
        del when


class _Bits:
    """A source that gives fixed numbers and records how many bits were asked."""

    def __init__(self, *values: int) -> None:
        self._values = list(values)
        self.asked: list[int] = []

    def getrandbits(self, k: int, /) -> int:
        self.asked.append(k)
        return self._values.pop(0)


# The location.


def test_the_layout_s_names() -> None:
    """The names below the root, as the store's layout gives them."""
    assert (HOME_VARIABLE, DATA_VARIABLE, MACOS) == (
        "PROVSNAP_HOME",
        "XDG_DATA_HOME",
        "darwin",
    )
    assert (APP_DIRECTORY, STORE_DIRECTORY) == ("provsnap", "store")
    assert PurePosixPath() == ROOT
    assert ROOT.parts == ()
    assert PurePosixPath("store.lock") == STORE_LOCK
    assert PurePosixPath("catalog.sqlite") == CATALOG
    assert PurePosixPath("blobs/sha256") == BLOBS
    assert (
        PurePosixPath("tmp"),
        PurePosixPath("runs"),
        PurePosixPath("snapshots"),
        PurePosixPath("tables"),
    ) == (TMP, RUNS, SNAPSHOTS, TABLES)
    assert (JOURNAL_NAME, SNAPSHOT_LOCK_NAME, SNAPSHOT_RUNS_NAME) == (
        "run.jsonl",
        "snapshot.lock",
        "runs",
    )
    assert SIDE_SUFFIXES == ("-wal", "-shm")
    assert JOURNAL_SUFFIX == "-journal"
    assert TABLE_NAME == "records.parquet"
    assert (MANIFEST_PREFIX, MANIFEST_SUFFIX) == ("retrieval-", ".jsonl")
    assert (RUN_BITS, NAME_BITS, NAME_DRAWS) == (32, 128, 8)
    assert [kind.value for kind in TemporaryKind] == [
        "partial",
        "put",
        "snapshot",
        "catalog",
        "table",
        "run",
        "manifest",
    ]


@pytest.mark.parametrize(
    ("environ", "platform", "expected"),
    [
        ({}, "linux", "/home/ada/.local/share/provsnap/store"),
        ({"XDG_DATA_HOME": ""}, "linux", "/home/ada/.local/share/provsnap/store"),
        (
            {"XDG_DATA_HOME": "data"},
            "linux",
            "/home/ada/.local/share/provsnap/store",
        ),
        ({"XDG_DATA_HOME": "/data"}, "linux", "/data/provsnap/store"),
        ({"XDG_DATA_HOME": "/data"}, "freebsd14", "/data/provsnap/store"),
        (
            {"XDG_DATA_HOME": "/data"},
            "darwin",
            "/home/ada/Library/Application Support/provsnap/store",
        ),
        ({}, "darwin", "/home/ada/Library/Application Support/provsnap/store"),
        ({"PROVSNAP_HOME": "/srv/store"}, "linux", "/srv/store"),
        ({"PROVSNAP_HOME": "/srv/store"}, "darwin", "/srv/store"),
        (
            {"PROVSNAP_HOME": "/srv/store", "XDG_DATA_HOME": "/data"},
            "linux",
            "/srv/store",
        ),
        ({"PROVSNAP_HOME": ""}, "linux", "/home/ada/.local/share/provsnap/store"),
        ({"PROVSNAP_HOME": "/a/../b/"}, "linux", "/a/../b"),
    ],
)
def test_the_store_s_location(
    environ: dict[str, str], platform: str, expected: str
) -> None:
    """`PROVSNAP_HOME` when set, else the user's data directory."""
    assert store_location(environ, platform, HOME) == Path(expected)


@pytest.mark.parametrize(
    ("environ", "platform"),
    [
        ({}, "linux"),
        ({"PROVSNAP_HOME": ""}, "linux"),
        ({"XDG_DATA_HOME": "data"}, "linux"),
        ({"XDG_DATA_HOME": "/data"}, "darwin"),
        ({}, "darwin"),
    ],
)
def test_a_default_on_a_relative_home_is_refused(
    environ: dict[str, str], platform: str
) -> None:
    """A home directory that is not absolute is the user's setting, not a defect."""
    with raises_exactly(
        StoreUnusableError,
        "the home directory is not an absolute path, so where the store lies"
        " would depend on the working directory",
    ):
        store_location(environ, platform, Path("relative/home"))


def test_a_relative_home_is_not_read_when_the_location_is_given() -> None:
    """`PROVSNAP_HOME`, or an absolute data directory, leaves the home unread."""
    home = Path("relative/home")
    named = {"PROVSNAP_HOME": "/srv/store"}
    assert store_location(named, "darwin", home) == Path("/srv/store")
    data = {"XDG_DATA_HOME": "/data"}
    assert store_location(data, "linux", home) == Path("/data/provsnap/store")


@pytest.mark.parametrize("value", ["store", "./store", "~/store", "C:\\store"])
def test_a_relative_provsnap_home_is_refused(value: str) -> None:
    """Where the store lies never depends on the working directory."""
    with raises_exactly(
        StoreUnusableError,
        "PROVSNAP_HOME is not an absolute path, so where the store lies would"
        " depend on the working directory",
    ):
        store_location({"PROVSNAP_HOME": value}, "linux", HOME)


@pytest.mark.parametrize(
    ("environ", "home"),
    [
        ({"PROVSNAP_HOME": "/srv/st\0re"}, HOME),
        ({"XDG_DATA_HOME": "/da\0ta"}, HOME),
        ({}, Path("/home/a\0da")),
    ],
)
def test_a_location_with_a_null_character_is_refused(
    environ: dict[str, str], home: Path
) -> None:
    """No path holds a null character, wherever it came from."""
    with raises_exactly(
        StoreUnusableError,
        "the store's location holds a null character, which no path may",
    ):
        store_location(environ, "linux", home)


@given(
    st.dictionaries(
        st.sampled_from(["PROVSNAP_HOME", "XDG_DATA_HOME", "HOME", "OTHER"]),
        st.one_of(
            st.sampled_from(["", "/", "/srv/store", "rel", "/a b/c"]),
            st.text(alphabet="/abc.\0", max_size=8),
        ),
    ),
    st.sampled_from(["linux", "darwin", "freebsd14"]),
)
def test_the_location_is_absolute_or_refused(
    environ: dict[str, str], platform: str
) -> None:
    """Every mapping gives an absolute path free of null characters, or a refusal."""
    try:
        location = store_location(environ, platform, HOME)
    except StoreUnusableError:
        named = environ.get("PROVSNAP_HOME", "")
        assert (named and not named.startswith("/")) or "\0" in "".join(
            environ.values()
        )
        return
    assert location.is_absolute()
    assert "\0" not in str(location)
    named = environ.get("PROVSNAP_HOME", "")
    if named:
        assert location == Path(named)
    else:
        assert location.parts[-2:] == ("provsnap", "store")


# Blobs.


def test_a_blob_lies_under_its_digits() -> None:
    """Two levels of two digits, then all 64."""
    assert blob_path(DIGEST) == PurePosixPath("blobs", "sha256", "01", "23", HEX)
    zeros = "sha256:" + "0" * 64
    assert blob_path(zeros).parts[2:4] == ("00", "00")


@pytest.mark.parametrize("value", BAD_DIGESTS)
def test_a_blob_needs_a_digest_string(value: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    with raises_exactly(InternalError, "a blob's raw_sha256 must be a digest string"):
        blob_path(value)


def test_the_directories_between_blobs_and_their_files() -> None:
    """Each level's directory is two lowercase hexadecimal digits."""
    assert fan_out_directory("0a") == PurePosixPath("blobs/sha256/0a")
    assert fan_out_directory("0a", "ff") == PurePosixPath("blobs/sha256/0a/ff")
    assert is_fan_out_name("9f")
    for name in ("0", "0ab", "0A", "g0", "..", "", "\u0660\u0660", untyped(10), "0a\n"):
        assert not is_fan_out_name(name)
        with raises_exactly(
            InternalError,
            "a directory of blobs/sha256/ is named by two hexadecimal digits",
        ):
            fan_out_directory(name)
        with raises_exactly(
            InternalError,
            "a directory of blobs/sha256/ is named by two hexadecimal digits",
        ):
            fan_out_directory("0a", name)


def test_a_listed_blob_stands_for_its_digest() -> None:
    """A file is a blob only under the directories that its name starts with."""
    assert blob_digest("01", "23", HEX) == DIGEST
    assert blob_digest("01", "24", HEX) is None
    assert blob_digest("00", "23", HEX) is None
    assert blob_digest("01", "23", HEX[:63]) is None
    assert blob_digest("01", "23", HEX + "0") is None
    assert blob_digest("01", "23", HEX.upper()) is None
    assert blob_digest("01", "23", f"{HEX}.tmp") is None
    assert blob_digest(untyped(1), "23", HEX) is None
    assert blob_digest("01", untyped(None), HEX) is None
    assert blob_digest("01", "23", untyped(HEX.encode())) is None


# Temporary files.


def test_a_temporary_name_holds_128_random_bits() -> None:
    """The kind, a hyphen, and the bits as 32 lowercase digits, zeros kept."""
    source = _Bits(0, (1 << 128) - 1, 0xABC)
    assert temporary_name(TemporaryKind.PARTIAL, source) == "partial-" + "0" * 32
    assert temporary_name(TemporaryKind.PUT, source) == "put-" + "f" * 32
    assert (
        temporary_name(TemporaryKind.CATALOG, source) == "catalog-" + "0" * 29 + "abc"
    )
    assert source.asked == [128, 128, 128]


@pytest.mark.parametrize("kind", list(TemporaryKind))
def test_every_kind_draws_a_temporary_name(kind: TemporaryKind) -> None:
    """Each kind's name, the new ones of tables and manifests among them."""
    name = temporary_name(kind, _Bits(0xABC))
    assert name == f"{kind.value}-" + "0" * 29 + "abc"
    assert is_temporary_name(name)
    assert temporary_path(name) == PurePosixPath("tmp", name)


def test_a_seeded_source_draws_the_same_names() -> None:
    """A test that knows the seed knows the names that the store will draw."""
    first = [temporary_name(TemporaryKind.SNAPSHOT, random.Random(7)) for _ in "ab"]  # noqa: S311 - a seeded source for a test, not a secret
    seeded = random.Random(7)  # noqa: S311 - a seeded source for a test, not a secret
    assert first == [f"snapshot-{seeded.getrandbits(128):032x}"] * 2
    assert is_temporary_name(first[0])


@pytest.mark.parametrize(
    "drawn", [-1, 1 << 128, untyped(value=True), untyped(1.0), None]
)
def test_a_source_that_gives_no_number_of_its_bits_is_refused(drawn: object) -> None:
    """A draw out of range, or of another type, is a defect of the source."""
    with raises_exactly(
        InternalError,
        "a source of random bits must give a whole number of 128 bits",
    ):
        temporary_name(TemporaryKind.PARTIAL, _Bits(untyped(drawn)))


@pytest.mark.parametrize("kind", [untyped("partial"), untyped(None)])
def test_a_temporary_name_has_a_kind(kind: TemporaryKind) -> None:
    """A string that names a kind is not one."""
    with raises_exactly(InternalError, "a temporary name's kind is a TemporaryKind"):
        temporary_name(kind, _Bits(0))


@pytest.mark.parametrize(
    "name",
    [
        NAME,
        f"put-{HEX[:32]}",
        f"snapshot-{HEX[:32]}",
        f"catalog-{HEX[:32]}",
        f"table-{HEX[:32]}",
        f"run-{HEX[:32]}",
        f"manifest-{HEX[:32]}",
        f"catalog-{HEX[:32]}-wal",
        f"catalog-{HEX[:32]}-shm",
        f"catalog-{HEX[:32]}-journal",
    ],
)
def test_a_temporary_file_lies_in_tmp(name: str) -> None:
    """Each kind, and a rebuild's catalog with SQLite's side files."""
    assert is_temporary_name(name)
    assert temporary_path(name) == PurePosixPath("tmp", name)


@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_temporary_file_needs_a_temporary_name(name: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    assert not is_temporary_name(name)
    with raises_exactly(
        InternalError,
        "a temporary file's name must be a kind and 32 hexadecimal digits",
    ):
        temporary_path(name)


def test_a_catalog_has_its_side_files() -> None:
    """The catalog's, and a rebuild's new catalog's, `-wal` and `-shm` files."""
    assert catalog_side_files(CATALOG) == (
        PurePosixPath("catalog.sqlite-wal"),
        PurePosixPath("catalog.sqlite-shm"),
    )
    new = temporary_path(f"catalog-{HEX[:32]}")
    assert catalog_side_files(new) == (
        PurePosixPath(f"tmp/catalog-{HEX[:32]}-wal"),
        PurePosixPath(f"tmp/catalog-{HEX[:32]}-shm"),
    )


def test_a_catalog_has_its_rollback_journal() -> None:
    """The catalog's, and a rebuild's new catalog's, `-journal` file."""
    assert catalog_journal(CATALOG) == PurePosixPath("catalog.sqlite-journal")
    new = temporary_path(f"catalog-{HEX[:32]}")
    assert catalog_journal(new) == PurePosixPath(f"tmp/catalog-{HEX[:32]}-journal")
    assert is_temporary_name(catalog_journal(new).name)


@pytest.mark.parametrize(
    "path",
    [
        PurePosixPath(f"tmp/catalog-{HEX[:32]}-wal"),
        PurePosixPath(f"tmp/partial-{HEX[:32]}"),
        PurePosixPath(f"tmp/catalog-{HEX[:31]}"),
        PurePosixPath(f"catalog-{HEX[:32]}"),
        PurePosixPath(f"x/tmp/catalog-{HEX[:32]}"),
        PurePosixPath("/") / TMP / f"catalog-{HEX[:32]}",
        PurePosixPath("catalog.sqlite-wal"),
        PurePosixPath("store.lock"),
        untyped(f"tmp/catalog-{HEX[:32]}"),
    ],
)
def test_only_a_catalog_has_side_files(path: PurePosixPath) -> None:
    """Any other path is a defect, for its side files and for its journal."""
    with raises_exactly(
        InternalError, "only the catalog or a rebuild's new catalog has side files"
    ):
        catalog_side_files(path)
    with raises_exactly(
        InternalError, "only the catalog or a rebuild's new catalog has side files"
    ):
        catalog_journal(path)


# Runs.


@pytest.mark.parametrize(
    ("wall", "bits", "expected"),
    [
        (datetime(2026, 12, 3, 10, 15, 0, tzinfo=UTC), 0x1A2B3C4D, RUN_ID),
        (
            datetime(2026, 1, 2, 3, 4, 5, 999_999, tzinfo=UTC),
            0,
            "20260102T030405Z-00000000",
        ),
        (
            datetime(2026, 12, 3, 11, 15, 0, tzinfo=timezone(timedelta(hours=1))),
            (1 << 32) - 1,
            "20261203T101500Z-ffffffff",
        ),
        (datetime(999, 9, 9, 9, 9, 9, tzinfo=UTC), 1, "09990909T090909Z-00000001"),
        (
            datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=-1))),
            2,
            "00010101T010000Z-00000002",
        ),
    ],
)
def test_a_run_id_is_its_utc_start_and_32_random_bits(
    wall: datetime, bits: int, expected: str
) -> None:
    """The time in UTC to the second, every field at its full width."""
    source = _Bits(bits)
    run_id = make_run_id(_Clock(wall), source)
    assert run_id == expected
    assert source.asked == [32]
    assert is_run_id(run_id)
    assert re.fullmatch(RUN_ID_PATTERN, run_id)


def test_a_seeded_source_makes_the_same_run_ids() -> None:
    """Two runs that start in one second differ by their bits."""
    clock = _Clock(datetime(2026, 12, 3, 10, 15, tzinfo=UTC))
    seeded = random.Random(3)  # noqa: S311 - a seeded source for a test, not a secret
    ids = [make_run_id(clock, seeded) for _ in range(3)]
    again = random.Random(3)  # noqa: S311 - a seeded source for a test, not a secret
    assert ids == [f"20261203T101500Z-{again.getrandbits(32):08x}" for _ in range(3)]


@pytest.mark.parametrize("wall", [datetime(2026, 12, 3), untyped("2026"), None])  # noqa: DTZ001 - a naive time is the case
def test_a_run_starts_at_an_aware_time(wall: object) -> None:
    """A clock that gives a naive time, or none, is a defect."""
    with raises_exactly(InternalError, "a run's start is an aware datetime"):
        make_run_id(_Clock(untyped(wall)), _Bits(0))


def test_a_run_starts_within_utc_s_range() -> None:
    """A time whose UTC lies outside the years of `datetime` is a defect."""
    wall = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1)))
    with raises_exactly(InternalError, "a run's start must lie within UTC's range"):
        make_run_id(_Clock(untyped(wall)), _Bits(0))


@pytest.mark.parametrize("drawn", [-1, 1 << 32, untyped(value=False), untyped("1")])
def test_a_run_id_needs_its_32_bits(drawn: object) -> None:
    """A draw out of range, or of another type, is a defect of the source."""
    clock = _Clock(datetime(2026, 12, 3, tzinfo=UTC))
    with raises_exactly(
        InternalError, "a source of random bits must give a whole number of 32 bits"
    ):
        make_run_id(clock, _Bits(untyped(drawn)))


def test_a_run_s_paths() -> None:
    """A run's directory and its journal, named by its ID."""
    assert run_directory(RUN_ID) == PurePosixPath("runs", RUN_ID)
    assert journal_path(RUN_ID) == PurePosixPath("runs", RUN_ID, "run.jsonl")


@pytest.mark.parametrize("value", BAD_RUN_IDS)
def test_a_run_s_paths_need_a_run_id(value: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    assert not is_run_id(value)
    message = "a run ID must be a UTC time to the second and 8 hexadecimal digits"
    with raises_exactly(InternalError, message):
        run_directory(value)
    with raises_exactly(InternalError, message):
        journal_path(value)
    with raises_exactly(InternalError, message):
        snapshot_journal_path(DIGEST, value)


# Snapshots.


def test_a_snapshot_s_paths() -> None:
    """Named by the snapshot ID's 64 digits, with no colon."""
    assert snapshot_directory(DIGEST) == PurePosixPath("snapshots", HEX)
    assert snapshot_lock_path(DIGEST) == PurePosixPath(
        "snapshots", HEX, "snapshot.lock"
    )
    assert snapshot_journal_path(DIGEST, RUN_ID) == PurePosixPath(
        "snapshots", HEX, "runs", f"{RUN_ID}.jsonl"
    )


@pytest.mark.parametrize("value", BAD_DIGESTS)
def test_a_snapshot_s_paths_need_a_digest_string(value: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    message = "a snapshot's ID must be a digest string"
    with raises_exactly(InternalError, message):
        snapshot_directory(value)
    with raises_exactly(InternalError, message):
        snapshot_lock_path(value)
    with raises_exactly(InternalError, message):
        snapshot_journal_path(value, RUN_ID)


# Tables.


def test_a_table_lies_under_its_digits() -> None:
    """One directory per record-set digest, named by its 64 digits, with one file."""
    assert table_directory(DIGEST) == PurePosixPath("tables", HEX)
    assert table_path(DIGEST) == PurePosixPath("tables", HEX, "records.parquet")


@pytest.mark.parametrize("value", BAD_DIGESTS)
def test_a_table_needs_a_digest_string(value: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    message = "a record set's digest must be a digest string"
    with raises_exactly(InternalError, message):
        table_directory(value)
    with raises_exactly(InternalError, message):
        table_path(value)


@pytest.mark.parametrize("parse", [table_digest, snapshot_digest])
def test_a_listed_directory_stands_for_its_digest(
    parse: Callable[[object], str | None],
) -> None:
    """A directory below `tables/` or `snapshots/` is named by 64 digits alone."""
    assert parse(HEX) == DIGEST
    assert parse("0" * 64) == "sha256:" + "0" * 64
    for name in [
        HEX[:63],
        HEX + "0",
        HEX.upper(),
        DIGEST,
        f"{HEX}.tmp",
        f"{HEX}\n",
        "\u0660" * 64,
        "..",
        "",
        untyped(None),
        untyped(HEX.encode()),
    ]:
        assert parse(name) is None


# Retrieval manifests.


def test_a_manifest_is_named_by_its_run() -> None:
    """`retrieval-<run_id>.jsonl`, in the snapshot's directory."""
    name = f"retrieval-{RUN_ID}.jsonl"
    assert manifest_name(RUN_ID) == name
    assert manifest_path(DIGEST, RUN_ID) == PurePosixPath("snapshots", HEX, name)
    assert manifest_run_id(name) == RUN_ID


@pytest.mark.parametrize("value", BAD_RUN_IDS)
def test_a_manifest_needs_a_run_id(value: str) -> None:
    """Anything else is a defect, and the message does not echo it."""
    message = "a run ID must be a UTC time to the second and 8 hexadecimal digits"
    with raises_exactly(InternalError, message):
        manifest_name(value)
    with raises_exactly(InternalError, message):
        manifest_path(DIGEST, value)


@pytest.mark.parametrize("value", BAD_DIGESTS)
def test_a_manifest_needs_a_snapshot_id(value: str) -> None:
    """Its snapshot ID is a digest string, as every snapshot's path needs."""
    with raises_exactly(InternalError, "a snapshot's ID must be a digest string"):
        manifest_path(value, RUN_ID)


@pytest.mark.parametrize(
    "name",
    [
        f"retrieval-{RUN_ID}",
        f"{RUN_ID}.jsonl",
        f"retrieval-{RUN_ID}.json",
        f"retrieval-{RUN_ID}.jsonl.tmp",
        f"retrieval_{RUN_ID}.jsonl",
        f"Retrieval-{RUN_ID}.jsonl",
        f"retrieval-{RUN_ID}.JSONL",
        f"retrieval-{RUN_ID}xjsonl",
        f"xretrieval-{RUN_ID}.jsonl",
        f"retrieval-{RUN_ID[:-1]}.jsonl",
        f"retrieval-{RUN_ID}0.jsonl",
        f"retrieval-{RUN_ID.upper()}.jsonl",
        f"retrieval-{RUN_ID}.jsonl\n",
        f"../retrieval-{RUN_ID}.jsonl",
        "retrieval-.jsonl",
        "snapshot.lock",
        "runs",
        "",
        untyped(None),
        untyped(f"retrieval-{RUN_ID}.jsonl".encode()),
    ],
)
def test_a_name_that_holds_no_run_id_is_no_manifest_s(name: str) -> None:
    """A lock's or a listing's name is a manifest's only in its exact form."""
    assert manifest_run_id(name) is None


@given(
    st.one_of(
        st.text(max_size=60),
        st.builds(
            lambda middle: f"retrieval-{middle}.jsonl",
            st.one_of(
                st.just(RUN_ID),
                st.text(alphabet="0123456789abcdefTZ-.", max_size=30),
            ),
        ),
    )
)
def test_a_manifest_s_name_gives_back_its_run_id(text: str) -> None:
    """A name is a manifest's exactly when it is the name that a run ID makes."""
    middle = text.removeprefix(MANIFEST_PREFIX).removesuffix(MANIFEST_SUFFIX)
    exact = text == f"{MANIFEST_PREFIX}{middle}{MANIFEST_SUFFIX}"
    expected = middle if exact and is_run_id(middle) else None
    assert manifest_run_id(text) == expected
    if expected is not None:
        assert manifest_name(expected) == text


# No string leads a path out of its directory.

_PART = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)

STRINGS = st.one_of(
    st.just(DIGEST),
    st.builds(
        lambda digits: f"sha256:{digits}",
        st.text("0123456789abcdef", min_size=64, max_size=64),
    ),
    st.just(RUN_ID),
    st.just(NAME),
    st.sampled_from([f"{kind.value}-{HEX[:32]}" for kind in TemporaryKind]),
    st.sampled_from(
        [
            "../x",
            "..",
            ".",
            "/etc/passwd",
            "/",
            "\0",
            "a/b",
            "sha256:../x",
            f"sha256:{HEX[:62]}/x",
            f"sha256:{HEX.upper()}",
            "sha256:" + "\u0663" * 64,
            HEX,
            f"partial-{HEX[:30]}/..",
            "0a",
            "../",
        ]
    ),
    st.text(max_size=80),
    st.text(alphabet="./\0abcdef0123456789-sha:TZ", max_size=80),
)


def _below(path: PurePosixPath, directory: tuple[str, ...], depth: int) -> None:
    assert not path.is_absolute()
    assert path.parts[: len(directory)] == directory
    assert len(path.parts) == depth
    for part in path.parts:
        assert part not in {".", ".."}
        assert _PART.fullmatch(part), part


@given(STRINGS, STRINGS)
def test_no_string_leads_a_path_out_of_its_directory(first: str, second: str) -> None:
    """Each builder gives a path below its directory, or refuses as a defect."""
    builders = [
        (lambda: blob_path(first), ("blobs", "sha256"), 5),
        (lambda: fan_out_directory(first), ("blobs", "sha256"), 3),
        (lambda: fan_out_directory(first, second), ("blobs", "sha256"), 4),
        (lambda: temporary_path(first), ("tmp",), 2),
        (lambda: run_directory(first), ("runs",), 2),
        (lambda: journal_path(first), ("runs",), 3),
        (lambda: snapshot_directory(first), ("snapshots",), 2),
        (lambda: snapshot_lock_path(first), ("snapshots",), 3),
        (lambda: snapshot_journal_path(first, second), ("snapshots",), 4),
        (lambda: table_directory(first), ("tables",), 2),
        (lambda: table_path(first), ("tables",), 3),
        (lambda: manifest_path(first, second), ("snapshots",), 3),
    ]
    for build, directory, depth in builders:
        try:
            path = build()
        except InternalError:
            continue
        _below(path, directory, depth)

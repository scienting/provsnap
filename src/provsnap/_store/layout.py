# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The store's location and every path below its root, as pure rules.

ADR 0037 puts the store in one directory, `$PROVSNAP_HOME`, and this module
says where that directory is and what lies inside it. It reads no disk, no
clock but the one it is given, and no randomness but the source it is
given, so its rules can be tested as functions.

**The location.**
`store_location` takes the directory that `PROVSNAP_HOME` names. When the
variable is unset or empty, it takes the default in the user's data
directory: `$XDG_DATA_HOME/provsnap/store`, or
`~/.local/share/provsnap/store` when that variable is unset, empty, or not
an absolute path, as the XDG Base Directory Specification asks; on macOS,
`~/Library/Application Support/provsnap/store`. A `PROVSNAP_HOME` that is
not an absolute path is refused, so that where the store lies never
depends on the working directory, and so is a home directory that is not
absolute when the default rests on it.

**The layout.**
Below the root lie `store.lock`, the store lock's file, and
`catalog.sqlite`, the catalog, with SQLite's `-wal` and `-shm` files beside
it. Each raw file lies once in `blobs/sha256/<h0h1>/<h2h3>/<hex>`, under its
64 hexadecimal digits, in two levels of directories named by its first
four. Each record set's table lies once in `tables/<hex>/records.parquet`,
under the 64 hexadecimal digits of its record-set digest (ADR 0023). The
temporary files lie in `tmp/`, and each run's journal in
`runs/<run_id>/run.jsonl`. Each snapshot's directory, `snapshots/<hex>/`,
is named by its snapshot ID's digits. It holds the snapshot's
`snapshot.lock`, the retrieval manifest `retrieval-<run_id>.jsonl` of each
run that wrote the snapshot, and a hard link `runs/<run_id>.jsonl` to the
journal of each of its successful runs.

**The grammar of every path.**
Every path below the root is built here, as a relative `PurePosixPath`,
from one of three kinds of name and from nothing else, so that no string
can lead a path outside its directory:

- A digest string is `sha256:` and 64 lowercase hexadecimal digits, as
  "SHA-256 and Digest Strings" in the lock specification defines it, and
  it becomes its 64 digits.
- A run ID is the UTC time at which the run started, to the second, and 32
  random bits in hexadecimal, as `20261203T101500Z-1a2b3c4d`.
- A temporary name is a kind and 128 random bits in hexadecimal, as
  `partial-` and 32 digits for a download. The other kinds are `put-` for
  an API body, `snapshot-` for a snapshot's lock being written, and
  `catalog-` for a rebuild's new catalog. A table's are `table-` for a
  record set's table being written and `run-` for a sorted run of its rows,
  and `manifest-` is for a retrieval manifest being written. SQLite names
  the side files of a rebuild's catalog by adding `-wal`, `-shm`, or
  `-journal`.

Anything else handed to a function here is a defect in provsnap, so it is
refused with an `InternalError`, whose message does not echo it. The lock
reader refuses a malformed digest from a lock long before, so this is the
second line.

Random bits come from a source that the caller passes in, with the method
`getrandbits` of `random.Random`: the process passes a
`random.SystemRandom`, and a test a seeded `random.Random` (ADR 0008).
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Protocol

from provsnap._core.canonical import DIGEST_PREFIX, is_digest_string
from provsnap._core.errors import InternalError
from provsnap._ports import Clock
from provsnap._store.errors import StoreUnusableError

HOME_VARIABLE = "PROVSNAP_HOME"
"""The variable that names the store's directory in place of the default."""

DATA_VARIABLE = "XDG_DATA_HOME"
"""The variable that names the user's data directory, outside macOS."""

MACOS = "darwin"
"""How `sys.platform` names macOS."""

APP_DIRECTORY = "provsnap"
"""The directory of provsnap's own in the user's data directory."""

STORE_DIRECTORY = "store"
"""The store's directory inside provsnap's own."""

ROOT = PurePosixPath()
"""The store's root itself, as a path relative to the root."""

STORE_LOCK = PurePosixPath("store.lock")
"""The store lock's file."""

CATALOG = PurePosixPath("catalog.sqlite")
"""The catalog's file."""

BLOBS = PurePosixPath("blobs", "sha256")
"""The directory of the blobs, below which each lies under its digits."""

TMP = PurePosixPath("tmp")
"""The directory of the temporary files."""

RUNS = PurePosixPath("runs")
"""The directory of the runs' journals."""

SNAPSHOTS = PurePosixPath("snapshots")
"""The directory of the snapshots."""

TABLES = PurePosixPath("tables")
"""The directory of the tables, below which each lies under its digest's digits."""

JOURNAL_NAME = "run.jsonl"
"""The name of a run's journal in the run's directory."""

SNAPSHOT_LOCK_NAME = "snapshot.lock"
"""The name of a snapshot's lock in the snapshot's directory."""

SNAPSHOT_RUNS_NAME = "runs"
"""The directory, in a snapshot's directory, of the links to its runs' journals."""

TABLE_NAME = "records.parquet"
"""The name of a table's file in the table's directory."""

MANIFEST_PREFIX = "retrieval-"
"""What starts the name of a retrieval manifest, before its run's ID."""

MANIFEST_SUFFIX = ".jsonl"
"""What ends the name of a retrieval manifest, after its run's ID."""

SIDE_SUFFIXES = ("-wal", "-shm")
"""What SQLite adds to a catalog's name to name its side files in WAL mode."""

JOURNAL_SUFFIX = "-journal"
"""What SQLite adds to a catalog's name to name its rollback journal, which a
new catalog has while its schema is created, before WAL mode is set."""

RUN_ID_PATTERN = r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}"
"""The grammar of a run ID, which matches it whole."""

RUN_BITS = 32
"""The random bits of a run ID."""

NAME_BITS = 128
"""The random bits of a temporary name."""

NAME_DRAWS = 8
"""The most draws of a temporary name, or of a run ID, before the store is
unusable.

A name that is still taken after so many draws of 128 bits, or a time and
32 bits, means a broken source of random bits, which more draws would only
hide. The caller that makes the file or the directory counts its draws."""


class TemporaryKind(StrEnum):
    """What a temporary file holds, which starts its name."""

    PARTIAL = "partial"
    """A download in progress."""

    PUT = "put"
    """An API body being written."""

    SNAPSHOT = "snapshot"
    """A snapshot's lock being written."""

    CATALOG = "catalog"
    """A rebuild's new catalog."""

    TABLE = "table"
    """A record set's table being written."""

    RUN = "run"
    """A sorted run of a table's rows, which the table's merge reads."""

    MANIFEST = "manifest"
    """A retrieval manifest being written."""


class RandomSource(Protocol):
    """A source of random bits, such as `random.Random`."""

    def getrandbits(self, k: int, /) -> int:
        """Return a whole number of `k` random bits.

        Args:
            k: The number of bits, at least 1.

        Returns:
            A number from 0 to `2**k - 1`.
        """
        ...


_FAN_OUT = 2
_RUN_ID = re.compile(RUN_ID_PATTERN, re.ASCII)
_MANIFEST_NAME = re.compile(
    re.escape(MANIFEST_PREFIX) + RUN_ID_PATTERN + re.escape(MANIFEST_SUFFIX),
    re.ASCII,
)
_TEMPORARY = re.compile(
    r"(?:(?:partial|put|snapshot|table|run|manifest)-[0-9a-f]{32})"
    r"|(?:catalog-[0-9a-f]{32}(?:-wal|-shm|-journal)?)",
    re.ASCII,
)
_CATALOG_NAME = re.compile(r"catalog-[0-9a-f]{32}", re.ASCII)
_FAN_OUT_NAME = re.compile(r"[0-9a-f]{2}", re.ASCII)
_DIGITS = re.compile(r"[0-9a-f]{64}", re.ASCII)


def store_location(environ: Mapping[str, str], platform: str, home: Path) -> Path:
    """Return the store's directory (ADR 0037).

    The function reads no disk: the environment, the platform, and the home
    directory alone decide.

    Args:
        environ: The environment's variables.
        platform: The platform, as `sys.platform` names it.
        home: The user's home directory.

    Returns:
        The directory that `PROVSNAP_HOME` names, or the default when it is
        unset or empty.

    Raises:
        StoreUnusableError: If `PROVSNAP_HOME` is not an absolute path, or
            the default rests on a home directory that is not one, or the
            directory's path holds a null character, which no path may.

    Examples:
        >>> home = Path("/home/ada")
        >>> store_location({}, "linux", home).as_posix()
        '/home/ada/.local/share/provsnap/store'
        >>> store_location({"XDG_DATA_HOME": "/data"}, "linux", home).as_posix()
        '/data/provsnap/store'
        >>> store_location({}, "darwin", home).as_posix()
        '/home/ada/Library/Application Support/provsnap/store'
        >>> store_location({"PROVSNAP_HOME": "/srv/store"}, "linux", home).as_posix()
        '/srv/store'
    """
    named = environ.get(HOME_VARIABLE)
    if named is not None and named != "":
        location = Path(named)
        if not location.is_absolute():
            msg = (
                f"{HOME_VARIABLE} is not an absolute path, so where the store lies"
                " would depend on the working directory"
            )
            raise StoreUnusableError(msg)
    else:
        if platform == MACOS:
            data = home / "Library" / "Application Support"
        else:
            given = environ.get(DATA_VARIABLE)
            if given is not None and Path(given).is_absolute():
                data = Path(given)
            else:
                data = home / ".local" / "share"
        location = data / APP_DIRECTORY / STORE_DIRECTORY
        if not location.is_absolute():
            msg = (
                "the home directory is not an absolute path, so where the store"
                " lies would depend on the working directory"
            )
            raise StoreUnusableError(msg)
    if "\0" in str(location):
        msg = "the store's location holds a null character, which no path may"
        raise StoreUnusableError(msg)
    return location


def blob_path(raw_sha256: str) -> PurePosixPath:
    """Return the path of a blob's file.

    Args:
        raw_sha256: The digest string of the blob's bytes as served.

    Returns:
        `blobs/sha256/<h0h1>/<h2h3>/<hex>`, where `<hex>` is the digest's 64
        digits.

    Raises:
        InternalError: If `raw_sha256` is not a digest string.

    Examples:
        >>> blob_path("sha256:" + "0123456789abcdef" * 4).parts[:4]
        ('blobs', 'sha256', '01', '23')
    """
    digits = _digits(raw_sha256, "a blob's raw_sha256")
    return BLOBS / digits[:_FAN_OUT] / digits[_FAN_OUT : 2 * _FAN_OUT] / digits


def fan_out_directory(first: str, second: str | None = None) -> PurePosixPath:
    """Return the path of a directory between `blobs/sha256/` and the blobs.

    Args:
        first: The name of the first level's directory: two lowercase
            hexadecimal digits.
        second: The name of the second level's directory, likewise, or
            `None` for the first level's directory itself.

    Returns:
        `blobs/sha256/<first>`, or `blobs/sha256/<first>/<second>`.

    Raises:
        InternalError: If a name is not two lowercase hexadecimal digits.
    """
    path = BLOBS / _fan_out_name(first)
    if second is None:
        return path
    return path / _fan_out_name(second)


def blob_digest(first: str, second: str, name: str) -> str | None:
    """Return the digest that a blob's file stands for, as a listing finds it.

    A file below `blobs/sha256/` is a blob only when its name is 64
    lowercase hexadecimal digits that start with the names of the two
    directories above it.

    Args:
        first: The name of the first level's directory, as listed.
        second: The name of the second level's directory, as listed.
        name: The file's name, as listed.

    Returns:
        The digest string that names the blob, or `None` when the three
        names do not form a blob's path.
    """
    if not all(type(part) is str for part in (first, second, name)):
        return None
    if _DIGITS.fullmatch(name) is None:
        return None
    if name[:_FAN_OUT] != first or name[_FAN_OUT : 2 * _FAN_OUT] != second:
        return None
    return DIGEST_PREFIX + name


def is_fan_out_name(name: object) -> bool:
    """Say whether a name, as listed, is one of a directory below `blobs/sha256/`.

    Args:
        name: Any value.

    Returns:
        Whether it is two lowercase hexadecimal digits.
    """
    return type(name) is str and _FAN_OUT_NAME.fullmatch(name) is not None


def temporary_name(kind: TemporaryKind, source: RandomSource) -> str:
    """Draw a temporary file's name.

    Args:
        kind: What the file will hold.
        source: The source of random bits.

    Returns:
        The kind, a hyphen, and 128 random bits as 32 lowercase hexadecimal
        digits.

    Raises:
        InternalError: If `kind` is not a `TemporaryKind`, or the source does
            not give a whole number of 128 bits.
    """
    if type(kind) is not TemporaryKind:
        msg = "a temporary name's kind is a TemporaryKind"
        raise InternalError(msg)
    bits = _draw(source, NAME_BITS)
    return f"{kind.value}-{bits:032x}"


def is_temporary_name(name: object) -> bool:
    """Say whether a name, as drawn or listed, is a temporary file's.

    Args:
        name: Any value.

    Returns:
        Whether it is a kind, a hyphen, and 32 lowercase hexadecimal digits,
        or a rebuild's catalog with one of SQLite's side-file suffixes.
    """
    return type(name) is str and _TEMPORARY.fullmatch(name) is not None


def temporary_path(name: str) -> PurePosixPath:
    """Return the path of a temporary file.

    Args:
        name: The file's name, as `temporary_name` draws it.

    Returns:
        `tmp/<name>`.

    Raises:
        InternalError: If `name` is not a temporary name.
    """
    if not is_temporary_name(name):
        msg = "a temporary file's name must be a kind and 32 hexadecimal digits"
        raise InternalError(msg)
    return TMP / name


def catalog_side_files(catalog: PurePosixPath) -> tuple[PurePosixPath, PurePosixPath]:
    """Return the paths of a catalog's `-wal` and `-shm` files.

    Args:
        catalog: `CATALOG`, or the path of a rebuild's new catalog in `tmp/`.

    Returns:
        The catalog's path with `-wal`, then with `-shm`, added to its name.

    Raises:
        InternalError: If `catalog` is neither.
    """
    _check_catalog(catalog)
    wal, shm = SIDE_SUFFIXES
    return (
        catalog.with_name(catalog.name + wal),
        catalog.with_name(catalog.name + shm),
    )


def catalog_journal(catalog: PurePosixPath) -> PurePosixPath:
    """Return the path of a catalog's rollback journal.

    Args:
        catalog: `CATALOG`, or the path of a rebuild's new catalog in `tmp/`.

    Returns:
        The catalog's path with `-journal` added to its name.

    Raises:
        InternalError: If `catalog` is neither.
    """
    _check_catalog(catalog)
    return catalog.with_name(catalog.name + JOURNAL_SUFFIX)


def make_run_id(clock: Clock, source: RandomSource) -> str:
    """Make a run's ID from the time at which it starts and 32 random bits.

    Args:
        clock: The clock, whose wall-clock time is the run's start.
        source: The source of random bits.

    Returns:
        The UTC time to the second, as `20261203T101500Z`, a hyphen, and 32
        random bits as 8 lowercase hexadecimal digits.

    Raises:
        InternalError: If the clock does not give an aware `datetime` that
            lies within the range of UTC, or the source does not give a whole
            number of 32 bits.
    """
    now = clock.wall()
    if not isinstance(now, datetime) or now.utcoffset() is None:
        msg = "a run's start is an aware datetime"
        raise InternalError(msg)
    try:
        start = now.astimezone(UTC)
    except OverflowError:
        msg = "a run's start must lie within UTC's range"
        raise InternalError(msg) from None
    bits = _draw(source, RUN_BITS)
    return (
        f"{start.year:04d}{start.month:02d}{start.day:02d}T{start.hour:02d}"
        f"{start.minute:02d}{start.second:02d}Z-{bits:08x}"
    )


def is_run_id(text: object) -> bool:
    """Say whether a value is a run ID.

    Args:
        text: Any value.

    Returns:
        Whether it is a string that matches `RUN_ID_PATTERN` whole.
    """
    return type(text) is str and _RUN_ID.fullmatch(text) is not None


def run_directory(run_id: str) -> PurePosixPath:
    """Return the path of a run's directory.

    Args:
        run_id: The run's ID.

    Returns:
        `runs/<run_id>`.

    Raises:
        InternalError: If `run_id` is not a run ID.
    """
    return RUNS / _run_id(run_id)


def journal_path(run_id: str) -> PurePosixPath:
    """Return the path of a run's journal.

    Args:
        run_id: The run's ID.

    Returns:
        `runs/<run_id>/run.jsonl`.

    Raises:
        InternalError: If `run_id` is not a run ID.
    """
    return run_directory(run_id) / JOURNAL_NAME


def snapshot_directory(snapshot_id: str) -> PurePosixPath:
    """Return the path of a snapshot's directory.

    Args:
        snapshot_id: The snapshot's ID, a digest string.

    Returns:
        `snapshots/<hex>`, where `<hex>` is the ID's 64 digits.

    Raises:
        InternalError: If `snapshot_id` is not a digest string.
    """
    return SNAPSHOTS / _digits(snapshot_id, "a snapshot's ID")


def snapshot_lock_path(snapshot_id: str) -> PurePosixPath:
    """Return the path of a snapshot's lock.

    Args:
        snapshot_id: The snapshot's ID, a digest string.

    Returns:
        `snapshots/<hex>/snapshot.lock`.

    Raises:
        InternalError: If `snapshot_id` is not a digest string.
    """
    return snapshot_directory(snapshot_id) / SNAPSHOT_LOCK_NAME


def snapshot_journal_path(snapshot_id: str, run_id: str) -> PurePosixPath:
    """Return the path of the link, in a snapshot's directory, to a run's journal.

    Args:
        snapshot_id: The snapshot's ID, a digest string.
        run_id: The ID of one of the snapshot's successful runs.

    Returns:
        `snapshots/<hex>/runs/<run_id>.jsonl`.

    Raises:
        InternalError: If `snapshot_id` is not a digest string, or `run_id`
            is not a run ID.
    """
    directory = snapshot_directory(snapshot_id) / SNAPSHOT_RUNS_NAME
    return directory / f"{_run_id(run_id)}.jsonl"


def table_directory(digest: str) -> PurePosixPath:
    """Return the path of a table's directory.

    Args:
        digest: The record set's digest, a digest string.

    Returns:
        `tables/<hex>`, where `<hex>` is the digest's 64 digits.

    Raises:
        InternalError: If `digest` is not a digest string.

    Examples:
        >>> table_directory("sha256:" + "0123456789abcdef" * 4).parts[0]
        'tables'
    """
    return TABLES / _digits(digest, "a record set's digest")


def table_path(digest: str) -> PurePosixPath:
    """Return the path of a table's file.

    Args:
        digest: The record set's digest, a digest string.

    Returns:
        `tables/<hex>/records.parquet`.

    Raises:
        InternalError: If `digest` is not a digest string.
    """
    return table_directory(digest) / TABLE_NAME


def table_digest(name: object) -> str | None:
    """Return the digest that a directory below `tables/` stands for, as listed.

    Args:
        name: The directory's name, as a listing of `tables/` finds it.

    Returns:
        The digest string whose 64 digits the name is, or `None` when the
        name is not 64 lowercase hexadecimal digits.
    """
    return _listed_digest(name)


def snapshot_digest(name: object) -> str | None:
    """Return the snapshot ID that a directory below `snapshots/` stands for.

    Args:
        name: The directory's name, as a listing of `snapshots/` finds it.

    Returns:
        The snapshot ID, a digest string whose 64 digits the name is, or
        `None` when the name is not 64 lowercase hexadecimal digits.
    """
    return _listed_digest(name)


def manifest_name(run_id: str) -> str:
    """Return the filename of the retrieval manifest of a run.

    The name is the one that a lock's `context` records for the manifest
    ("`context`" in the lock specification).

    Args:
        run_id: The ID of the run that read what the manifest lists.

    Returns:
        `retrieval-<run_id>.jsonl`.

    Raises:
        InternalError: If `run_id` is not a run ID.

    Examples:
        >>> manifest_name("20261203T101500Z-1a2b3c4d")
        'retrieval-20261203T101500Z-1a2b3c4d.jsonl'
    """
    return f"{MANIFEST_PREFIX}{_run_id(run_id)}{MANIFEST_SUFFIX}"


def manifest_run_id(name: object) -> str | None:
    """Return the run ID that the filename of a retrieval manifest holds.

    A name from a lock, or from a listing of a snapshot's directory, is a
    manifest's only when it is `retrieval-<run_id>.jsonl` for a run ID.

    Args:
        name: The filename, as a lock records it or a listing finds it.

    Returns:
        The run ID, or `None` when the name is no manifest's.
    """
    if type(name) is not str or _MANIFEST_NAME.fullmatch(name) is None:
        return None
    return name[len(MANIFEST_PREFIX) : -len(MANIFEST_SUFFIX)]


def manifest_path(snapshot_id: str, run_id: str) -> PurePosixPath:
    """Return the path of a run's retrieval manifest in a snapshot's directory.

    Args:
        snapshot_id: The snapshot's ID, a digest string.
        run_id: The ID of the run that wrote the manifest.

    Returns:
        `snapshots/<hex>/retrieval-<run_id>.jsonl`.

    Raises:
        InternalError: If `snapshot_id` is not a digest string, or `run_id`
            is not a run ID.
    """
    return snapshot_directory(snapshot_id) / manifest_name(run_id)


def _listed_digest(name: object) -> str | None:
    if type(name) is not str or _DIGITS.fullmatch(name) is None:
        return None
    return DIGEST_PREFIX + name


def _digits(digest: str, what: str) -> str:
    if not is_digest_string(digest):
        msg = f"{what} must be a digest string"
        raise InternalError(msg)
    return digest.removeprefix(DIGEST_PREFIX)


def _check_catalog(catalog: PurePosixPath) -> None:
    if catalog != CATALOG and not (
        type(catalog) is PurePosixPath
        and catalog.parent == TMP
        and _CATALOG_NAME.fullmatch(catalog.name) is not None
    ):
        msg = "only the catalog or a rebuild's new catalog has side files"
        raise InternalError(msg)


def _fan_out_name(name: str) -> str:
    if not is_fan_out_name(name):
        msg = "a directory of blobs/sha256/ is named by two hexadecimal digits"
        raise InternalError(msg)
    return name


def _run_id(run_id: str) -> str:
    if not is_run_id(run_id):
        msg = "a run ID must be a UTC time to the second and 8 hexadecimal digits"
        raise InternalError(msg)
    return run_id


def _draw(source: RandomSource, bits: int) -> int:
    drawn = source.getrandbits(bits)
    if type(drawn) is not int or not 0 <= drawn < 1 << bits:
        msg = f"a source of random bits must give a whole number of {bits} bits"
        raise InternalError(msg)
    return drawn

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the store checker, on stores built by hand.

Each test builds a store in a fresh temporary directory as the store's
design describes one at rest, with exact modes whatever the umask, then
breaks one rule and expects the checker to report exactly that. The tests
import nothing of provsnap, as the checker does not.
"""

import errno
import fcntl
import gzip
import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Generator, Iterable
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from oracle.lockv1 import record_set_digest
from storecheck import (
    BLOB_COLUMNS,
    BLOB_TABLE,
    ENCODING_COLUMNS,
    ENCODING_TABLE,
    PARTIAL_COLUMNS,
    PARTIAL_TABLE,
    RECORD_SET_COLUMNS,
    RECORD_SET_TABLE,
    REVALIDATION_COLUMNS,
    REVALIDATION_TABLE,
    SNAPSHOT_COLUMNS,
    SNAPSHOT_RECORD_SET_COLUMNS,
    SNAPSHOT_RECORD_SET_TABLE,
    SNAPSHOT_TABLE,
    Rule,
    Temporary,
    Violation,
    check_store,
)
from storecheck.cli import main

PLAIN = b"a plain file, stored as it was served\n"
PACKED = gzip.compress(b"a table of records\n" * 50, mtime=0)
OTHER = b"another file\n"
RUN = "20261203T101500Z-1a2b3c4d"
SECOND_RUN = "20261203T101501Z-00ff00ff"
SNAPSHOT = "ab" * 32
PARTIAL = "partial-" + "0" * 32
LINKED = "is a symbolic link, which the store never follows"
ODD = "is not part of the store's layout"
SCHEMA = {
    BLOB_TABLE: BLOB_COLUMNS,
    ENCODING_TABLE: ENCODING_COLUMNS,
    PARTIAL_TABLE: PARTIAL_COLUMNS,
    REVALIDATION_TABLE: REVALIDATION_COLUMNS,
}
"""The catalog's tables and columns, without the constraints that the store
adds, so that a test can plant a row that the store would refuse."""
REQUEST = "sha256:" + "5" * 64
"""A request's key."""
ROOT = "sha256:" + "6" * 64
SCHEMA_HASH = "sha256:" + "7" * 64
LICENSE_ROOT = "sha256:" + "8" * 64
"""A record set's data root, schema hash, and license root."""
RECORD_SET = record_set_digest(ROOT, SCHEMA_HASH, LICENSE_ROOT)
TABLE = f"tables/{RECORD_SET.removeprefix('sha256:')}/records.parquet"
"""The record set's digest, and the path of its table."""
RECORD_SET_ROW = (RECORD_SET, "test.records", 2, ROOT, LICENSE_ROOT, SCHEMA_HASH)
"""The record set's row, a value for each column in the catalog's order."""
SNAPSHOT_ID = f"sha256:{SNAPSHOT}"
"""The ID of the snapshot whose directory is named by `SNAPSHOT`."""
VERSION_2 = {
    RECORD_SET_TABLE: RECORD_SET_COLUMNS,
    SNAPSHOT_TABLE: SNAPSHOT_COLUMNS,
    SNAPSHOT_RECORD_SET_TABLE: SNAPSHOT_RECORD_SET_COLUMNS,
}
"""The tables that the catalog's version 2 adds, without their constraints."""
TESTS = Path(__file__).resolve().parent.parent


def digest(data: bytes) -> str:
    """Give the digest string of some bytes.

    Args:
        data: The bytes.

    Returns:
        `sha256:` and the 64 hexadecimal digits of their SHA-256.
    """
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def content(data: bytes) -> str:
    """Give the content digest of a file, with one layer of gzip removed.

    Args:
        data: The file's bytes.

    Returns:
        The digest string of its content.
    """
    if data[:2] == b"\x1f\x8b":
        return digest(gzip.decompress(data))
    return digest(data)


def blob_path(data: bytes) -> str:
    """Give the path of a blob below the root.

    Args:
        data: The blob's bytes.

    Returns:
        `blobs/sha256/<h0h1>/<h2h3>/<hex>`.
    """
    hexes = hashlib.sha256(data).hexdigest()
    return f"blobs/sha256/{hexes[:2]}/{hexes[2:4]}/{hexes}"


class Store:
    """A store built by hand, with the modes that the design gives it."""

    def __init__(
        self, root: Path, *, shared: bool = False, setgid: bool = False
    ) -> None:
        """Build the root, its lock, its directories, and an empty catalog.

        Args:
            root: Where the root goes; it must not exist.
            shared: Whether the store is declared shared.
            setgid: Whether the root has the `setgid` bit, as an administrator
                may set it on a shared directory.
        """
        self.root = root
        self.shared = shared
        self.directory_mode = 0o770 if shared else 0o700
        self.catalog_mode = 0o660 if shared else 0o600
        root.mkdir()
        root.chmod(self.directory_mode | (stat.S_ISGID if setgid else 0))
        self.write("store.lock", b"", self.catalog_mode)
        for name in ("blobs/sha256", "tmp", "runs", "snapshots"):
            self.mkdir(name)
        catalog = root / "catalog.sqlite"
        with closing(sqlite3.connect(catalog, autocommit=True)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            for table, columns in SCHEMA.items():
                connection.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
        catalog.chmod(self.catalog_mode)

    def mkdir(self, name: str) -> Path:
        """Make a directory and its missing parents below the root.

        Each new directory gets the store's directory mode exactly, with the
        `setgid` bit that it inherited.

        Args:
            name: Its path below the root.

        Returns:
            The directory.
        """
        path = self.root / name
        for part in reversed([path, *path.relative_to(self.root).parents]):
            here = self.root / part
            if not here.exists():
                here.mkdir()
                inherited = here.parent.stat().st_mode & stat.S_ISGID
                here.chmod(self.directory_mode | inherited)
        return path

    def write(self, name: str, data: bytes, mode: int) -> Path:
        """Write a file below the root, making its directories.

        Args:
            name: Its path below the root.
            data: Its bytes.
            mode: Its mode, set exactly.

        Returns:
            The file.
        """
        path = self.root / name
        if path.parent != self.root:
            self.mkdir(str(path.parent.relative_to(self.root)))
        path.write_bytes(data)
        path.chmod(mode)
        return path

    def blob(self, data: bytes, *, row: bool = True) -> Path:
        """Store a blob, and its row unless told not to.

        Args:
            data: The blob's bytes.
            row: Whether the catalog gains its row.

        Returns:
            The blob's file.
        """
        path = self.write(blob_path(data), data, 0o444)
        if row:
            self.rows((digest(data), len(data), content(data)))
        return path

    def rows(self, *rows: tuple[object, object, object]) -> None:
        """Add rows to the catalog's table of blobs.

        Args:
            *rows: Each row's raw digest, size, and content digest.
        """
        self.insert(BLOB_TABLE, *rows)

    def insert(self, table: str, *rows: tuple[object, ...]) -> None:
        """Add rows to one of the catalog's tables.

        Args:
            table: The table.
            *rows: Each row, a value for each of the table's columns.
        """
        marks = ", ".join("?" for _ in (SCHEMA | VERSION_2)[table])
        query = f"INSERT INTO {table} VALUES ({marks})"  # noqa: S608 - fixed names
        with closing(sqlite3.connect(self.root / "catalog.sqlite")) as connection:
            connection.executemany(query, rows)
            connection.commit()

    def journal(self, run: str) -> Path:
        """Write a run's journal.

        Args:
            run: The run's ID.

        Returns:
            The journal.
        """
        return self.write(f"runs/{run}/run.jsonl", b'{"format": 1}\n', 0o600)

    def snapshot(self, runs: Iterable[str]) -> Path:
        """Write a snapshot's directory, with a hard link of each run's journal.

        Args:
            runs: The IDs of the runs whose journals it links.

        Returns:
            The snapshot's directory.
        """
        directory = self.mkdir(f"snapshots/{SNAPSHOT}/runs").parent
        self.write(f"snapshots/{SNAPSHOT}/snapshot.lock", b"{}\n", 0o444)
        for run in runs:
            (directory / "runs" / f"{run}.jsonl").hardlink_to(
                self.root / "runs" / run / "run.jsonl"
            )
        return directory

    def table(self, data: bytes = b"PAR1") -> Path:
        """Store the record set's table under its digest.

        Args:
            data: The table's bytes, which the store checker never reads.

        Returns:
            The table's file.
        """
        return self.write(TABLE, data, 0o444)

    def migrate(self, version: int = 2) -> None:
        """Give the catalog the tables of version 2, and a version.

        Args:
            version: The catalog's new `user_version`.
        """
        catalog = self.root / "catalog.sqlite"
        with closing(sqlite3.connect(catalog, autocommit=True)) as connection:
            for table, columns in VERSION_2.items():
                connection.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
            connection.execute(f"PRAGMA user_version = {version}")

    def check(
        self,
        *,
        shared: bool | None = None,
        temporaries: Iterable[Temporary] = (),
        root_created: bool = False,
        uid: int | None = None,
    ) -> list[Violation]:
        """Check the store as it was built.

        Args:
            shared: Whether to check it as a shared store; by default, as the
                kind it was built as.
            temporaries: The kinds of temporary file that `tmp/` may hold.
            root_created: Whether to check the root's mode exactly.
            uid: The user whose store it is.

        Returns:
            The violations.
        """
        return check_store(
            self.root,
            shared=self.shared if shared is None else shared,
            temporaries=tuple(temporaries),
            root_created=root_created,
            uid=uid,
        )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """Build a private store in a fresh directory.

    Args:
        tmp_path: The test's own directory.

    Returns:
        The store.
    """
    return Store(tmp_path / "store")


@pytest.fixture
def shared(tmp_path: Path) -> Store:
    """Build a store declared shared in a fresh directory.

    Args:
        tmp_path: The test's own directory.

    Returns:
        The store.
    """
    return Store(tmp_path / "store", shared=True)


def tree(root: Path) -> dict[str, tuple[int, int, int, str]]:
    """Read every entry below a root without following a link.

    Args:
        root: The root.

    Returns:
        Each entry's mode, size, modification time, and a digest of a regular
        file's bytes, by its path below the root.
    """
    entries: dict[str, tuple[int, int, int, str]] = {}
    for directory, names, files in os.walk(root):
        for name in [*names, *files]:
            path = Path(directory, name)
            status = path.lstat()
            data = digest(path.read_bytes()) if stat.S_ISREG(status.st_mode) else ""
            entries[str(path.relative_to(root))] = (
                status.st_mode,
                status.st_size,
                status.st_mtime_ns,
                data,
            )
    return entries


def rewrite(path: Path, data: bytes) -> None:
    """Change a read-only file's bytes and keep its mode.

    Args:
        path: The file.
        data: Its new bytes.
    """
    mode = path.stat().st_mode & 0o7777
    path.chmod(0o600)
    path.write_bytes(data)
    path.chmod(mode)


@contextmanager
def umask(mask: int) -> Generator[None]:
    """Set the process's umask for a block.

    Args:
        mask: The umask.

    Yields:
        Nothing; the block runs inside.
    """
    old = os.umask(mask)
    try:
        yield
    finally:
        os.umask(old)


def test_a_private_store_with_blobs_runs_and_a_snapshot_passes(store: Store) -> None:
    """A private store built as the design says has no violation."""
    store.blob(PLAIN)
    store.blob(PACKED)
    store.journal(RUN)
    store.journal(SECOND_RUN)
    store.snapshot([RUN, SECOND_RUN])
    assert store.check() == []


def test_a_shared_store_passes(tmp_path: Path) -> None:
    """A store declared shared, built while the umask is 022, has no violation."""
    with umask(0o022):
        built = Store(tmp_path / "store", shared=True)
        built.blob(PACKED)
        built.journal(RUN)
        built.snapshot([RUN])
    assert built.check() == []


def test_directories_under_a_setgid_root_keep_the_bit(tmp_path: Path) -> None:
    """A shared store's directories keep the `setgid` bit of a root that has it."""
    built = Store(tmp_path / "store", shared=True, setgid=True)
    built.blob(PLAIN)
    fan_out = (built.root / blob_path(PLAIN)).parent
    assert fan_out.stat().st_mode & 0o7777 == 0o2770
    assert built.check() == []


def test_a_blob_without_a_row_passes(store: Store) -> None:
    """A file with no row, as a removal cut short leaves one, is no violation."""
    store.blob(PLAIN, row=False)
    assert store.check() == []


def test_the_check_changes_nothing(store: Store) -> None:
    """The check leaves every entry of the store as it found it."""
    store.blob(PLAIN)
    store.blob(PACKED, row=False)
    store.journal(RUN)
    store.snapshot([RUN])
    before = tree(store.root)
    assert store.check() == []
    assert tree(store.root) == before


def test_the_check_lets_the_store_lock_go(store: Store) -> None:
    """Once the check returns, another holder can take the store lock."""
    assert store.check() == []
    fd = os.open(store.root / "store.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_the_root_may_be_reached_through_a_link(store: Store, tmp_path: Path) -> None:
    """A link on the path to the root is the user's own, and is followed."""
    link = tmp_path / "home"
    link.symlink_to(store.root)
    assert check_store(link) == []


def test_a_missing_root(tmp_path: Path) -> None:
    """A root that does not exist is reported."""
    assert check_store(tmp_path / "absent") == [
        Violation(".", Rule.MISSING, "is missing")
    ]


def test_a_root_that_is_a_file(tmp_path: Path) -> None:
    """A root that is no directory is reported."""
    (tmp_path / "file").write_bytes(b"")
    assert check_store(tmp_path / "file") == [
        Violation(".", Rule.KIND, "is not a directory")
    ]


def test_a_private_root_that_others_can_write(store: Store) -> None:
    """A private store's root that group or others can write is reported."""
    store.root.chmod(0o777)
    assert store.check() == [
        Violation(
            ".",
            Rule.WRITABLE,
            "can be written by group or others, with mode 0777, in a store not"
            " declared shared",
        )
    ]
    shared_check = store.check(shared=True)
    assert [violation for violation in shared_check if violation.path == "."] == []


def test_an_existing_root_of_mode_0755_passes(store: Store) -> None:
    """A root that other users can only read passes the write-bit check."""
    store.root.chmod(0o755)
    assert store.check() == []


def test_a_root_that_provsnap_created_has_its_mode_exactly(store: Store) -> None:
    """A root that provsnap created has the directories' mode, 0700 when private."""
    assert store.check(root_created=True) == []
    store.root.chmod(0o755)
    assert store.check(root_created=True) == [
        Violation(".", Rule.MODE, "has mode 0755, not 0700")
    ]


def test_a_missing_lock_and_catalog(store: Store) -> None:
    """A store at rest holds `store.lock` and `catalog.sqlite`."""
    (store.root / "store.lock").unlink()
    (store.root / "catalog.sqlite").unlink()
    assert store.check() == [
        Violation("catalog.sqlite", Rule.MISSING, "is missing"),
        Violation("store.lock", Rule.MISSING, "is missing"),
    ]


def test_a_store_lock_that_another_holder_has(store: Store) -> None:
    """A store lock held by another open file is reported as a run that may be open."""
    fd = os.open(store.root / "store.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        assert store.check() == [
            Violation(
                "store.lock",
                Rule.LOCKED,
                "is held by another process, so a run may be open",
            )
        ]
    finally:
        os.close(fd)


def test_entries_that_another_user_owns(store: Store) -> None:
    """In a private store every entry is the user's own; a shared store asks not."""
    store.blob(PLAIN)
    other = os.getuid() + 1
    violations = store.check(uid=other)
    assert {violation.rule for violation in violations} == {Rule.OWNER}
    assert {violation.detail for violation in violations} == {
        f"is owned by user {os.getuid()}, not {other}"
    }
    fan_out = Path(blob_path(PLAIN)).parent
    assert {violation.path for violation in violations} == {
        ".",
        "store.lock",
        "catalog.sqlite",
        "blobs",
        "blobs/sha256",
        str(fan_out.parent),
        str(fan_out),
        blob_path(PLAIN),
        "tmp",
        "runs",
        "snapshots",
    }
    shared_check = store.check(uid=other, shared=True)
    assert [v for v in shared_check if v.rule is Rule.OWNER] == []


def test_names_outside_the_layout(store: Store) -> None:
    """A name that the layout does not give is reported."""
    store.write("notes.txt", b"", 0o600)
    store.mkdir("blobs/md5")
    store.write("catalog.sqlite-backup", b"", 0o600)
    assert store.check() == [
        Violation("blobs/md5", Rule.UNEXPECTED, ODD),
        Violation("catalog.sqlite-backup", Rule.UNEXPECTED, ODD),
        Violation("notes.txt", Rule.UNEXPECTED, ODD),
    ]


def test_the_catalog_side_files_have_the_catalog_mode(store: Store) -> None:
    """SQLite's side files beside the catalog have the catalog's mode."""
    store.write("catalog.sqlite-shm", b"", 0o644)
    store.write("catalog.sqlite-journal", b"", 0o600)
    assert store.check() == [
        Violation("catalog.sqlite-shm", Rule.MODE, "has mode 0644, not 0600")
    ]


def test_a_private_check_of_a_shared_store(shared: Store) -> None:
    """A shared store's modes break a private store's rules."""
    violations = shared.check(shared=False)
    for expected in (
        Violation("blobs", Rule.MODE, "has mode 0770, not 0700"),
        Violation("store.lock", Rule.MODE, "has mode 0660, not 0600"),
        Violation("catalog.sqlite", Rule.MODE, "has mode 0660, not 0600"),
        Violation(
            ".",
            Rule.WRITABLE,
            "can be written by group or others, with mode 0770, in a store not"
            " declared shared",
        ),
    ):
        assert expected in violations


def test_a_directory_that_drops_its_inherited_setgid_bit(tmp_path: Path) -> None:
    """A directory under a `setgid` parent that lost the bit is reported."""
    built = Store(tmp_path / "store", shared=True, setgid=True)
    (built.root / "tmp").chmod(0o770)
    assert built.check() == [Violation("tmp", Rule.MODE, "has mode 0770, not 2770")]


def test_a_directory_that_gains_a_setgid_bit(shared: Store) -> None:
    """A directory whose parent has no `setgid` bit has none either."""
    (shared.root / "runs").chmod(0o2770)
    assert shared.check() == [Violation("runs", Rule.MODE, "has mode 2770, not 0770")]


def test_a_directory_left_to_the_umask(store: Store) -> None:
    """A directory whose mode the umask set is reported."""
    (store.root / "tmp").chmod(0o755)
    assert store.check() == [Violation("tmp", Rule.MODE, "has mode 0755, not 0700")]


def test_a_blob_that_can_be_written(store: Store) -> None:
    """A blob is read-only."""
    store.blob(PLAIN).chmod(0o644)
    assert store.check() == [
        Violation(blob_path(PLAIN), Rule.MODE, "has mode 0644, not 0444")
    ]


def test_a_journal_and_a_snapshot_lock_with_other_modes(store: Store) -> None:
    """A journal is the user's alone, and a snapshot's lock is read-only."""
    store.journal(RUN).chmod(0o644)
    directory = store.snapshot([RUN])
    (directory / "snapshot.lock").chmod(0o600)
    assert store.check() == [
        Violation(f"runs/{RUN}/run.jsonl", Rule.MODE, "has mode 0644, not 0600"),
        Violation(
            f"snapshots/{SNAPSHOT}/runs/{RUN}.jsonl",
            Rule.MODE,
            "has mode 0644, not 0600",
        ),
        Violation(
            f"snapshots/{SNAPSHOT}/snapshot.lock",
            Rule.MODE,
            "has mode 0600, not 0444",
        ),
    ]


def test_an_unreadable_directory(store: Store) -> None:
    """A directory that the checker cannot open is reported, with its mode."""
    (store.root / "runs").chmod(0o000)
    try:
        violations = store.check()
    finally:
        (store.root / "runs").chmod(0o700)
    expected = [Violation("runs", Rule.MODE, "has mode 0000, not 0700")]
    if os.geteuid() != 0:
        # The superuser opens it all the same.
        denied = errno.errorcode[errno.EACCES]
        expected.append(
            Violation("runs", Rule.UNREADABLE, f"cannot be opened or read: {denied}")
        )
    assert violations == expected


def test_a_blob_with_a_changed_byte(store: Store) -> None:
    """A blob whose bytes do not hash to its name is reported."""
    changed = bytearray(PLAIN)
    changed[3] ^= 0x01
    rewrite(store.blob(PLAIN), bytes(changed))
    assert store.check() == [
        Violation(
            blob_path(PLAIN),
            Rule.HASH,
            f"hashes to {digest(bytes(changed))}, not to its name",
        )
    ]


def test_a_blob_under_the_wrong_fan_out_directories(store: Store) -> None:
    """A blob not at the path of its name is reported, and its row has no file."""
    hexes = digest(PLAIN).removeprefix("sha256:")
    wrong = "00" if hexes[:2] != "00" else "11"
    misplaced = f"blobs/sha256/{wrong}/{hexes[2:4]}/{hexes}"
    store.write(misplaced, PLAIN, 0o444)
    store.rows((digest(PLAIN), len(PLAIN), digest(PLAIN)))
    assert store.check() == [
        Violation(
            misplaced,
            Rule.MISPLACED,
            f"is not at the path of its name, {blob_path(PLAIN)}",
        ),
        Violation(
            "catalog.sqlite", Rule.ROW, f"the row of {digest(PLAIN)} has no file"
        ),
    ]


def test_names_that_break_the_blob_grammar(store: Store) -> None:
    """Only fan-out directories and 64-digit names lie under `blobs/sha256`."""
    hexes = digest(PLAIN).removeprefix("sha256:")
    upper = f"blobs/sha256/{hexes[:2]}/{hexes[2:4]}/{hexes.upper()}"
    store.write(upper, PLAIN, 0o444)
    store.mkdir("blobs/sha256/zz")
    store.write("blobs/sha256/ab/cd/short", b"", 0o444)
    store.write("blobs/sha256/ab/file", b"", 0o444)
    odd = [
        "blobs/sha256/ab/cd/short",
        "blobs/sha256/ab/file",
        upper,
        "blobs/sha256/zz",
    ]
    assert store.check() == sorted(
        Violation(path, Rule.UNEXPECTED, ODD) for path in odd
    )


def test_a_directory_and_a_fifo_under_a_digest(store: Store) -> None:
    """Only a regular file holds a blob, and a FIFO is never opened."""
    store.mkdir(blob_path(PLAIN))
    store.mkdir(str(Path(blob_path(OTHER)).parent))
    os.mkfifo(store.root / blob_path(OTHER))
    assert store.check() == sorted(
        [
            Violation(blob_path(OTHER), Rule.KIND, "is not a regular file"),
            Violation(blob_path(PLAIN), Rule.KIND, "is not a regular file"),
        ]
    )


def test_links_are_reported_and_never_followed(store: Store, tmp_path: Path) -> None:
    """A link below the root is reported, and nothing it names is read."""
    outside = tmp_path / "outside"
    outside.mkdir()
    fifo = outside / "fifo"
    os.mkfifo(fifo)
    target = outside / "copy"
    target.write_bytes(PLAIN)
    before = tree(outside)
    store.mkdir(str(Path(blob_path(PLAIN)).parent))
    (store.root / blob_path(PLAIN)).symlink_to(target)
    fan_out = Path(blob_path(OTHER)).parent.parent
    (store.root / fan_out).symlink_to(outside)
    (store.root / "tmp").rmdir()
    (store.root / "tmp").symlink_to(outside)
    (store.root / "snapshots" / SNAPSHOT).symlink_to(fifo)
    store.rows((digest(PLAIN), len(PLAIN), digest(PLAIN)))
    assert store.check() == sorted(
        [
            Violation(blob_path(PLAIN), Rule.LINK, LINKED),
            Violation(str(fan_out), Rule.LINK, LINKED),
            Violation(
                "catalog.sqlite", Rule.ROW, f"the row of {digest(PLAIN)} has no file"
            ),
            Violation(f"snapshots/{SNAPSHOT}", Rule.LINK, LINKED),
            Violation("tmp", Rule.LINK, LINKED),
        ]
    )
    assert tree(outside) == before


def test_links_in_place_of_the_lock_the_catalog_and_the_blobs(
    store: Store, tmp_path: Path
) -> None:
    """A link in place of the store lock, the catalog, or `blobs/` is reported."""
    for name in ("store.lock", "catalog.sqlite", "blobs"):
        moved = tmp_path / name
        (store.root / name).rename(moved)
        (store.root / name).symlink_to(moved)
    assert store.check() == [
        Violation("blobs", Rule.LINK, LINKED),
        Violation("catalog.sqlite", Rule.LINK, LINKED),
        Violation("store.lock", Rule.LINK, LINKED),
    ]


def test_rows_still_in_the_write_ahead_log_are_read(store: Store) -> None:
    """Rows still in the write-ahead log are checked, and nothing changes."""
    store.blob(PLAIN, row=False)
    insert = f"INSERT INTO {BLOB_TABLE} VALUES (?, ?, ?)"  # noqa: S608 - fixed names
    # An open connection keeps its writes in the log, as a killed run leaves
    # them.
    writer = sqlite3.connect(store.root / "catalog.sqlite", autocommit=True)
    with closing(writer):
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(insert, (digest(PLAIN), len(PLAIN), digest(PLAIN)))
        writer.execute(insert, (digest(OTHER), len(OTHER), digest(OTHER)))
        assert (store.root / "catalog.sqlite-wal").stat().st_size > 0
        before = tree(store.root)
        assert store.check() == [
            Violation(
                "catalog.sqlite", Rule.ROW, f"the row of {digest(OTHER)} has no file"
            )
        ]
        assert tree(store.root) == before


def test_a_row_without_its_file(store: Store) -> None:
    """Every blob row has its file."""
    store.rows((digest(PLAIN), len(PLAIN), digest(PLAIN)))
    assert store.check() == [
        Violation("catalog.sqlite", Rule.ROW, f"the row of {digest(PLAIN)} has no file")
    ]


def test_a_row_of_another_size(store: Store) -> None:
    """A row's size is its file's."""
    store.blob(PLAIN, row=False)
    store.rows((digest(PLAIN), len(PLAIN) + 1, digest(PLAIN)))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"the row of {digest(PLAIN)} gives a size of {len(PLAIN) + 1} bytes, but"
            f" its file holds {len(PLAIN)}",
        )
    ]


def test_a_gzip_row_whose_content_digest_is_the_raw_one(store: Store) -> None:
    """A gzip file's content digest is that of its decoded data."""
    store.blob(PACKED, row=False)
    store.rows((digest(PACKED), len(PACKED), digest(PACKED)))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"the row of {digest(PACKED)} gives content_sha256 {digest(PACKED)}, but"
            f" its file's content hashes to {content(PACKED)}",
        )
    ]


def test_a_row_of_gzip_that_the_decoder_rejects(store: Store) -> None:
    """No row agrees with a gzip file that the blind verifier's decoder rejects."""
    broken = PACKED[:-3]
    store.blob(broken, row=False)
    store.rows((digest(broken), len(broken), digest(broken)))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"the row of {digest(broken)} gives content_sha256 {digest(broken)}, but"
            " its file is gzip that the decoder rejects",
        )
    ]


@pytest.mark.parametrize(
    ("row", "detail"),
    [
        (
            (digest(PLAIN).upper(), 1, digest(PLAIN)),
            (
                "a blob row's raw_sha256 is not a digest string: it is a str of"
                " another form"
            ),
        ),
        (
            (b"raw", 1, digest(PLAIN)),
            (
                "a blob row's raw_sha256 is not a digest string: it is a bytes of"
                " another form"
            ),
        ),
        (
            (digest(PLAIN), -1, digest(PLAIN)),
            f"the row of {digest(PLAIN)} gives a size that is no count of bytes",
        ),
        (
            (digest(PLAIN), "38", digest(PLAIN)),
            f"the row of {digest(PLAIN)} gives a size that is no count of bytes",
        ),
        (
            (digest(PLAIN), len(PLAIN), "sha256:0"),
            (
                f"the row of {digest(PLAIN)} gives a content_sha256 that is no"
                " digest string"
            ),
        ),
    ],
    ids=["uppercase", "bytes", "negative-size", "text-size", "short-content"],
)
def test_a_malformed_row(
    store: Store, row: tuple[object, object, object], detail: str
) -> None:
    """A row whose columns break their grammar is reported."""
    store.blob(PLAIN, row=False)
    store.rows(row)
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


def test_a_row_for_a_file_that_fails_its_hash_is_reported_once(store: Store) -> None:
    """A row's file that fails its hash is reported as the file's violation alone."""
    rewrite(store.blob(PLAIN), OTHER)
    assert store.check() == [
        Violation(
            blob_path(PLAIN), Rule.HASH, f"hashes to {digest(OTHER)}, not to its name"
        )
    ]


def test_a_catalog_that_fails_quick_check(store: Store) -> None:
    """A catalog that `PRAGMA quick_check` faults is reported with its findings."""
    catalog = store.root / "catalog.sqlite"
    data = bytearray(catalog.read_bytes())
    # The header's count of free pages, where the file has none.
    data[36:40] = (5).to_bytes(4, "big")
    catalog.write_bytes(bytes(data))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.CATALOG,
            "fails PRAGMA quick_check: *** in database main ***; Freelist: size is 0"
            " but should be 5",
        )
    ]


def test_a_row_that_breaks_a_check_constraint(store: Store) -> None:
    """A catalog whose row breaks its own `CHECK` constraint fails `quick_check`."""
    catalog = store.root / "catalog.sqlite"
    catalog.unlink()
    size = "size CHECK (typeof(size) = 'integer' AND size >= 0)"
    with closing(sqlite3.connect(catalog, autocommit=True)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            f"CREATE TABLE {BLOB_TABLE} (raw_sha256, {size}, content_sha256)"
        )
        # Written as a scratch copy that skips the constraints would write it.
        connection.execute("PRAGMA ignore_check_constraints=ON")
        insert = f"INSERT INTO {BLOB_TABLE} VALUES (?, ?, ?)"  # noqa: S608 - fixed names
        connection.execute(insert, (digest(PLAIN), -1, digest(PLAIN)))
    catalog.chmod(0o600)
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.CATALOG,
            f"fails PRAGMA quick_check: CHECK constraint failed in {BLOB_TABLE}",
        )
    ]


def test_a_catalog_with_its_schema_and_no_rows_passes(store: Store) -> None:
    """A catalog that holds its schema and not a row has no violation."""
    assert store.check() == []


def test_a_new_catalog_with_no_schema_yet_passes(store: Store) -> None:
    """A zero-length catalog, left between its creation and its schema, is new."""
    catalog = store.root / "catalog.sqlite"
    catalog.unlink()
    catalog.write_bytes(b"")
    catalog.chmod(0o600)
    before = tree(store.root)
    assert store.check() == []
    assert tree(store.root) == before


def test_a_new_catalog_whose_schema_is_still_being_created_passes(
    store: Store,
) -> None:
    """A creation not yet committed, with its rollback journal, leaves a new catalog."""
    catalog = store.root / "catalog.sqlite"
    catalog.unlink()
    catalog.write_bytes(b"")
    catalog.chmod(0o600)
    writer = sqlite3.connect(catalog, autocommit=True)
    with closing(writer):
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN IMMEDIATE")
        for table, columns in SCHEMA.items():
            writer.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
        assert (store.root / "catalog.sqlite-journal").stat().st_size > 0
        before = tree(store.root)
        assert store.check() == []
        assert tree(store.root) == before
        writer.execute("ROLLBACK")


def test_a_catalog_with_no_schema_and_another_version(store: Store) -> None:
    """A catalog with no schema but a version is not new, and cannot be read."""
    catalog = store.root / "catalog.sqlite"
    catalog.unlink()
    with closing(sqlite3.connect(catalog)) as connection:
        connection.execute("PRAGMA user_version=1")
    catalog.chmod(0o600)
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.CATALOG,
            f"cannot be read: no such table: {BLOB_TABLE}",
        )
    ]


def test_a_catalog_that_is_no_database(store: Store) -> None:
    """A catalog that SQLite cannot read is reported."""
    (store.root / "catalog.sqlite").write_bytes(b"not a database, " * 100)
    assert store.check() == [
        Violation(
            "catalog.sqlite", Rule.CATALOG, "cannot be read: file is not a database"
        )
    ]


def partial_row(name: str = PARTIAL) -> tuple[object, ...]:
    """Give a partial row, for a partial file of a 10-byte file.

    Args:
        name: The partial file's name.

    Returns:
        The row's values, in the order of the table's columns.
    """
    return (name, REQUEST, 10, '"v1"', None, REQUEST, 1_796_083_200_000_000)


def test_rows_about_blobs_that_have_rows_pass(store: Store) -> None:
    """Encoding, revalidation, and partial rows that agree with the store pass."""
    store.blob(PLAIN)
    store.blob(PACKED)
    store.insert(ENCODING_TABLE, (digest(PLAIN), "identity"), (digest(PACKED), "gzip"))
    store.insert(REVALIDATION_TABLE, (REQUEST, digest(PLAIN), '"v1"'))
    store.write(f"tmp/{PARTIAL}", b"half", 0o600)
    store.insert(PARTIAL_TABLE, partial_row())
    assert store.check(temporaries=[Temporary.PARTIAL]) == []


def test_an_encoding_row_without_its_blob_row(store: Store) -> None:
    """Every encoding row names a blob that has a row, even one whose file is left."""
    store.blob(PLAIN, row=False)
    store.insert(ENCODING_TABLE, (digest(PLAIN), "identity"), (digest(PLAIN), "gzip"))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"an encoding row names {digest(PLAIN)}, which has no blob row",
        )
    ]


def test_a_revalidation_row_without_its_blob_row(store: Store) -> None:
    """Every revalidation row names a blob that has a row."""
    store.insert(REVALIDATION_TABLE, (REQUEST, digest(PLAIN), '"v1"'))
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"the revalidation row of {REQUEST} names {digest(PLAIN)}, which has no"
            " blob row",
        )
    ]


@pytest.mark.parametrize(
    ("table", "row", "detail"),
    [
        (
            ENCODING_TABLE,
            ("sha256:0", "identity"),
            "an encoding row's raw_sha256 is not a digest string",
        ),
        (
            REVALIDATION_TABLE,
            ("https://files.example.org/a.bin", "sha256:" + "0" * 64, '"v1"'),
            "a revalidation row's request_key or raw_sha256 is not a digest string",
        ),
        (
            REVALIDATION_TABLE,
            (REQUEST, None, '"v1"'),
            "a revalidation row's request_key or raw_sha256 is not a digest string",
        ),
        (
            PARTIAL_TABLE,
            partial_row("../partial-" + "0" * 32),
            "a partial row's name is not the name of a partial file",
        ),
    ],
    ids=["encoding", "revalidation-key", "revalidation-blob", "partial-name"],
)
def test_a_malformed_row_about_a_blob_or_a_partial(
    store: Store, table: str, row: tuple[object, ...], detail: str
) -> None:
    """A row whose key breaks its grammar is reported, whatever `tmp/` may hold."""
    store.insert(table, row)
    assert store.check(temporaries=list(Temporary)) == [
        Violation("catalog.sqlite", Rule.ROW, detail)
    ]


def test_a_partial_row_without_its_file(store: Store) -> None:
    """A partial row that lost its file is reported only where `tmp/` must be empty."""
    store.insert(PARTIAL_TABLE, partial_row())
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.ROW,
            f"the partial row of {PARTIAL} has no file at tmp/{PARTIAL}",
        )
    ]
    assert store.check(temporaries=[Temporary.PARTIAL]) == []
    assert store.check(temporaries=[Temporary.PUT]) == []


def test_a_partial_row_whose_file_is_left_is_reported_through_the_file(
    store: Store,
) -> None:
    """Where `tmp/` must be empty, a partial left with its row is one violation."""
    store.write(f"tmp/{PARTIAL}", b"half", 0o600)
    store.insert(PARTIAL_TABLE, partial_row())
    assert store.check() == [
        Violation(
            f"tmp/{PARTIAL}",
            Rule.TEMPORARY,
            "is a temporary file of the kind partial, which this check does not allow",
        )
    ]


@pytest.mark.parametrize("table", [ENCODING_TABLE, PARTIAL_TABLE, REVALIDATION_TABLE])
def test_a_catalog_without_one_of_its_tables(store: Store, table: str) -> None:
    """A catalog that lacks a table of its schema cannot be read."""
    with closing(sqlite3.connect(store.root / "catalog.sqlite")) as connection:
        connection.execute(f"DROP TABLE {table}")
    assert store.check() == [
        Violation(
            "catalog.sqlite", Rule.CATALOG, f"cannot be read: no such table: {table}"
        )
    ]


def test_a_catalog_without_the_table_of_blobs(store: Store) -> None:
    """A catalog without the table of blobs is reported."""
    catalog = store.root / "catalog.sqlite"
    catalog.unlink()
    with closing(sqlite3.connect(catalog)) as connection:
        connection.execute("CREATE TABLE other (x)")
    catalog.chmod(0o600)
    assert store.check() == [
        Violation(
            "catalog.sqlite",
            Rule.CATALOG,
            f"cannot be read: no such table: {BLOB_TABLE}",
        )
    ]


def test_a_partial_that_the_check_does_not_allow(store: Store) -> None:
    """A temporary of a kind that the check does not allow is reported."""
    store.write(f"tmp/{PARTIAL}", b"half", 0o600)
    assert store.check() == [
        Violation(
            f"tmp/{PARTIAL}",
            Rule.TEMPORARY,
            "is a temporary file of the kind partial, which this check does not allow",
        )
    ]
    assert store.check(temporaries=[Temporary.PARTIAL]) == []


def test_temporaries_of_every_kind_with_their_modes(store: Store) -> None:
    """Each kind of temporary, read-only or not, with a new catalog's side file."""
    store.write(f"tmp/{PARTIAL}", b"whole", 0o444)
    store.write("tmp/put-" + "1" * 32, b"body", 0o600)
    store.write("tmp/snapshot-" + "2" * 32, b"{}", 0o444)
    store.write("tmp/catalog-" + "3" * 32, b"", 0o600)
    store.write("tmp/catalog-" + "3" * 32 + "-wal", b"", 0o600)
    store.write("tmp/table-" + "4" * 32, b"PAR1", 0o444)
    store.write("tmp/run-" + "5" * 32, b"PAR1", 0o600)
    store.write("tmp/manifest-" + "6" * 32, b"", 0o600)
    assert store.check(temporaries=list(Temporary)) == []


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (Temporary.TABLE, "table-" + "a" * 32),
        (Temporary.RUN, "run-" + "b" * 32),
        (Temporary.MANIFEST, "manifest-" + "c" * 32),
    ],
)
def test_the_temporaries_of_tables_and_manifests(
    store: Store, kind: Temporary, name: str
) -> None:
    """A table, a sorted run, and a manifest being written are temporaries."""
    store.write(f"tmp/{name}", b"", 0o644)
    assert store.check(temporaries=[kind]) == [
        Violation(f"tmp/{name}", Rule.MODE, "has mode 0644, not 0600 or 0444")
    ]
    assert store.check() == sorted(
        [
            Violation(f"tmp/{name}", Rule.MODE, "has mode 0644, not 0600 or 0444"),
            Violation(
                f"tmp/{name}",
                Rule.TEMPORARY,
                f"is a temporary file of the kind {kind}, which this check does not"
                " allow",
            ),
        ]
    )


def test_temporaries_with_other_modes(shared: Store) -> None:
    """A new catalog has the catalog's mode, and any other temporary 0600 or 0444."""
    shared.write(f"tmp/{PARTIAL}", b"half", 0o640)
    shared.write("tmp/catalog-" + "3" * 32, b"", 0o600)
    assert shared.check(temporaries=list(Temporary)) == [
        Violation("tmp/catalog-" + "3" * 32, Rule.MODE, "has mode 0600, not 0660"),
        Violation(f"tmp/{PARTIAL}", Rule.MODE, "has mode 0640, not 0600 or 0444"),
    ]


def test_names_that_break_the_temporary_grammar(store: Store) -> None:
    """Only names of the temporary grammar lie in `tmp/`, which `gc` leaves."""
    names = [
        "partial-" + "0" * 31,
        "partial-" + "A" * 32,
        "partial-" + "0" * 32 + "-wal",
        "unpack-" + "0" * 32,
        ".partial-" + "0" * 32,
        "table-" + "0" * 32 + "-journal",
        "run-" + "0" * 33,
        "manifest-" + "0" * 32 + ".jsonl",
        "runs-" + "0" * 32,
    ]
    for name in names:
        store.write(f"tmp/{name}", b"", 0o600)
    store.mkdir("tmp/staged")
    assert store.check(temporaries=list(Temporary)) == sorted(
        Violation(f"tmp/{name}", Rule.UNEXPECTED, ODD) for name in [*names, "staged"]
    )


def test_a_snapshot_link_that_is_not_the_run_journal(store: Store) -> None:
    """A snapshot's journal is a hard link of its run's journal."""
    store.journal(RUN)
    store.snapshot([])
    store.write(f"snapshots/{SNAPSHOT}/runs/{RUN}.jsonl", b'{"format": 1}\n', 0o600)
    assert store.check() == [
        Violation(
            f"snapshots/{SNAPSHOT}/runs/{RUN}.jsonl",
            Rule.JOURNAL,
            f"is not a hard link of runs/{RUN}/run.jsonl",
        )
    ]


def test_a_snapshot_link_outlives_its_run(store: Store) -> None:
    """A snapshot's journal stays when its run's directory goes."""
    store.journal(RUN)
    store.snapshot([RUN])
    (store.root / "runs" / RUN / "run.jsonl").unlink()
    (store.root / "runs" / RUN).rmdir()
    assert store.check() == []


def test_a_run_directory_without_its_journal(store: Store) -> None:
    """A run's directory may hold no journal yet."""
    store.mkdir(f"runs/{RUN}")
    assert store.check() == []


def test_names_that_break_the_grammar_of_runs_and_snapshots(store: Store) -> None:
    """Runs and snapshots hold only names of their grammars."""
    store.journal(RUN)
    store.write(f"runs/{RUN}/notes.txt", b"", 0o600)
    store.mkdir("runs/20261203-1a2b3c4d")
    store.mkdir("snapshots/sha256:" + SNAPSHOT)
    directory = store.snapshot([RUN])
    store.write(f"snapshots/{SNAPSHOT}/lock.json", b"", 0o444)
    (directory / "runs" / "latest.jsonl").hardlink_to(
        directory / "runs" / f"{RUN}.jsonl"
    )
    odd = [
        "runs/20261203-1a2b3c4d",
        f"runs/{RUN}/notes.txt",
        f"snapshots/sha256:{SNAPSHOT}",
        f"snapshots/{SNAPSHOT}/lock.json",
        f"snapshots/{SNAPSHOT}/runs/latest.jsonl",
    ]
    assert store.check() == sorted(
        Violation(path, Rule.UNEXPECTED, ODD) for path in odd
    )


def test_a_snapshot_with_its_retrieval_manifests_passes(store: Store) -> None:
    """A snapshot's directory holds a read-only manifest for each of its runs."""
    store.journal(RUN)
    store.snapshot([RUN])
    store.write(f"snapshots/{SNAPSHOT}/retrieval-{RUN}.jsonl", b"", 0o444)
    store.write(f"snapshots/{SNAPSHOT}/retrieval-{SECOND_RUN}.jsonl", b"{}\n", 0o444)
    assert store.check() == []


def test_retrieval_manifests_with_other_modes_or_names(
    store: Store, tmp_path: Path
) -> None:
    """A manifest is read-only, named by a run's ID, and never a link."""
    store.snapshot([])
    here = f"snapshots/{SNAPSHOT}"
    store.write(f"{here}/retrieval-{RUN}.jsonl", b"", 0o644)
    store.mkdir(f"{here}/retrieval-{SECOND_RUN}.jsonl")
    (store.root / here / "retrieval-20261203T101502Z-00000000.jsonl").symlink_to(
        tmp_path
    )
    odd = [
        "retrieval.jsonl",
        f"retrieval-{RUN}.json",
        f"retrieval-{RUN}.jsonl.tmp",
        f"Retrieval-{RUN}.jsonl",
        "retrieval-20261203-1a2b3c4d.jsonl",
    ]
    for name in odd:
        store.write(f"{here}/{name}", b"", 0o444)
    assert store.check() == sorted(
        [
            Violation(
                f"{here}/retrieval-{RUN}.jsonl", Rule.MODE, "has mode 0644, not 0444"
            ),
            Violation(
                f"{here}/retrieval-{SECOND_RUN}.jsonl",
                Rule.KIND,
                "is not a regular file",
            ),
            Violation(
                f"{here}/retrieval-20261203T101502Z-00000000.jsonl", Rule.LINK, LINKED
            ),
            *(Violation(f"{here}/{name}", Rule.UNEXPECTED, ODD) for name in odd),
        ]
    )


def test_a_table_and_an_empty_table_directory_pass(store: Store) -> None:
    """A table lies under its digest, and a crash may leave its directory empty."""
    store.table()
    store.mkdir("tables/" + "d" * 64)
    assert store.check() == []


def test_tables_with_other_modes_names_or_kinds(store: Store, tmp_path: Path) -> None:
    """Each table is the one read-only file of its digest's directory."""
    hexes = "c" * 64
    store.write(f"tables/{hexes}/records.parquet", b"", 0o644)
    store.write(f"tables/{hexes}/part-0.parquet", b"", 0o444)
    store.mkdir("tables/" + "e" * 64 + "/records.parquet")
    store.write("tables/" + "f" * 64, b"", 0o444)
    store.write("tables/notes.txt", b"", 0o600)
    store.mkdir("tables/" + "C" * 64)
    (store.root / "tables" / "linked").symlink_to(tmp_path)
    (store.root / "tables" / ("1" * 64)).symlink_to(tmp_path)
    (store.root / "tables" / hexes / "records.jsonl").symlink_to(tmp_path)
    store.root.joinpath("tables", "9" * 64).mkdir(mode=0o755)
    store.root.joinpath("tables", "9" * 64).chmod(0o755)
    assert store.check() == sorted(
        [
            Violation(
                f"tables/{hexes}/records.parquet", Rule.MODE, "has mode 0644, not 0444"
            ),
            Violation(f"tables/{hexes}/part-0.parquet", Rule.UNEXPECTED, ODD),
            Violation(f"tables/{hexes}/records.jsonl", Rule.LINK, LINKED),
            Violation(
                "tables/" + "e" * 64 + "/records.parquet",
                Rule.KIND,
                "is not a regular file",
            ),
            Violation("tables/" + "f" * 64, Rule.KIND, "is not a directory"),
            Violation("tables/notes.txt", Rule.UNEXPECTED, ODD),
            Violation("tables/" + "C" * 64, Rule.UNEXPECTED, ODD),
            Violation("tables/linked", Rule.LINK, LINKED),
            Violation("tables/" + "1" * 64, Rule.LINK, LINKED),
            Violation("tables/" + "9" * 64, Rule.MODE, "has mode 0755, not 0700"),
        ]
    )


def test_rows_of_tables_and_snapshots_with_their_files_pass(store: Store) -> None:
    """Each row of a catalog at version 2 whose file is there has no violation."""
    store.table()
    store.journal(RUN)
    store.snapshot([RUN])
    store.migrate()
    store.insert(RECORD_SET_TABLE, RECORD_SET_ROW)
    store.insert(SNAPSHOT_TABLE, (SNAPSHOT_ID,))
    store.insert(SNAPSHOT_RECORD_SET_TABLE, (SNAPSHOT_ID, RECORD_SET))
    assert store.check() == []


def test_a_snapshot_may_name_a_record_set_without_a_row(store: Store) -> None:
    """A rebuild restores a snapshot's rows, but no row for a failed table."""
    store.snapshot([])
    store.migrate()
    store.insert(SNAPSHOT_TABLE, (SNAPSHOT_ID,))
    store.insert(SNAPSHOT_RECORD_SET_TABLE, (SNAPSHOT_ID, RECORD_SET))
    assert store.check() == []


def test_a_table_and_a_snapshot_need_no_row(store: Store) -> None:
    """Files without rows pass, at version 2 as at version 1."""
    store.table()
    store.snapshot([])
    assert store.check() == []
    store.migrate()
    assert store.check() == []


def test_rows_of_version_2_in_a_catalog_of_version_1_are_not_read(
    store: Store,
) -> None:
    """Below version 2, the checker reads none of the new tables."""
    store.migrate(version=1)
    store.insert(RECORD_SET_TABLE, RECORD_SET_ROW)
    assert store.check() == []


@pytest.mark.parametrize("table", list(VERSION_2))
def test_a_catalog_of_version_2_without_one_of_its_tables(
    store: Store, table: str
) -> None:
    """A catalog at version 2 has every table of that version."""
    store.migrate()
    with closing(sqlite3.connect(store.root / "catalog.sqlite")) as connection:
        connection.execute(f"DROP TABLE {table}")
    assert store.check() == [
        Violation(
            "catalog.sqlite", Rule.CATALOG, f"cannot be read: no such table: {table}"
        )
    ]


def test_a_record_set_row_without_its_table(store: Store) -> None:
    """A record-set row written before its table is reported."""
    store.migrate()
    store.insert(RECORD_SET_TABLE, RECORD_SET_ROW)
    detail = f"the record_sets row of {RECORD_SET} has no table at {TABLE}"
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]
    store.mkdir(TABLE)
    assert store.check() == [
        Violation("catalog.sqlite", Rule.ROW, detail),
        Violation(TABLE, Rule.KIND, "is not a regular file"),
    ]


def test_a_record_set_row_whose_table_fails_its_mode(store: Store) -> None:
    """A table that fails its mode is reported there, and still counts as there."""
    store.write(TABLE, b"", 0o600)
    store.migrate()
    store.insert(RECORD_SET_TABLE, RECORD_SET_ROW)
    assert store.check() == [Violation(TABLE, Rule.MODE, "has mode 0600, not 0444")]


def _changed(column: str, value: object) -> tuple[object, ...]:
    return tuple(
        value if name == column else given
        for name, given in zip(RECORD_SET_COLUMNS, RECORD_SET_ROW, strict=True)
    )


@pytest.mark.parametrize(
    ("column", "value", "detail"),
    [
        (
            "digest",
            RECORD_SET.upper(),
            "a record_sets row's digest is not a digest string",
        ),
        (
            "root_sha256",
            "sha256:" + "A" * 64,
            "a record_sets row's root_sha256 is not a digest string",
        ),
        (
            "license_root_sha256",
            b"sha256:" + b"8" * 64,
            "a record_sets row's license_root_sha256 is not a digest string",
        ),
        (
            "schema_sha256",
            None,
            "a record_sets row's schema_sha256 is not a digest string",
        ),
        (
            "name",
            "Test.records",
            (
                f"the record_sets row of {RECORD_SET} gives a name that is no record"
                " set's name"
            ),
        ),
        (
            "name",
            None,
            (
                f"the record_sets row of {RECORD_SET} gives a name that is no record"
                " set's name"
            ),
        ),
        (
            "records",
            -1,
            f"the record_sets row of {RECORD_SET} gives records that are no count",
        ),
        (
            "records",
            "2",
            f"the record_sets row of {RECORD_SET} gives records that are no count",
        ),
    ],
    ids=[
        "digest",
        "root",
        "license-root",
        "schema",
        "name",
        "null-name",
        "negative",
        "text",
    ],
)
def test_a_malformed_record_set_row(
    store: Store, column: str, value: object, detail: str
) -> None:
    """A record-set row with a value outside its column's form is reported."""
    store.table()
    store.migrate()
    store.insert(RECORD_SET_TABLE, _changed(column, value))
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


def test_a_record_set_row_whose_digest_disagrees_with_its_roots(store: Store) -> None:
    """A row's digest is the record-set digest of its three other digests."""
    store.table()
    store.migrate()
    store.insert(RECORD_SET_TABLE, _changed("license_root_sha256", ROOT))
    other = record_set_digest(ROOT, SCHEMA_HASH, ROOT)
    detail = (
        f"the record_sets row of {RECORD_SET} gives three digests whose record-set"
        f" digest is {other}"
    )
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


def test_a_snapshot_row_without_its_lock(store: Store) -> None:
    """A snapshot row written before its `snapshot.lock` is reported."""
    store.migrate()
    store.insert(SNAPSHOT_TABLE, (SNAPSHOT_ID,))
    lock = f"snapshots/{SNAPSHOT}/snapshot.lock"
    detail = f"the snapshots row of {SNAPSHOT_ID} has no {lock}"
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]
    store.mkdir(lock)
    assert store.check() == [
        Violation("catalog.sqlite", Rule.ROW, detail),
        Violation(lock, Rule.KIND, "is not a regular file"),
    ]


@pytest.mark.parametrize("snapshot", [SNAPSHOT, None, SNAPSHOT_ID + "\n"])
def test_a_malformed_snapshot_row(store: Store, snapshot: object) -> None:
    """A snapshot row's ID is a digest string."""
    store.snapshot([])
    store.migrate()
    store.insert(SNAPSHOT_TABLE, (snapshot,))
    detail = "a snapshots row's snapshot_id is not a digest string"
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


def test_a_snapshot_record_set_row_without_its_snapshot_row(store: Store) -> None:
    """A snapshot's record-set row names a snapshot row."""
    store.snapshot([])
    store.migrate()
    store.insert(SNAPSHOT_RECORD_SET_TABLE, (SNAPSHOT_ID, RECORD_SET))
    detail = (
        f"the snapshot_record_sets row of {SNAPSHOT_ID} and {RECORD_SET} names no"
        " snapshots row"
    )
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


@pytest.mark.parametrize(
    "row",
    [(SNAPSHOT, RECORD_SET), (SNAPSHOT_ID, RECORD_SET[7:]), (SNAPSHOT_ID, None)],
    ids=["snapshot", "digest", "null"],
)
def test_a_malformed_snapshot_record_set_row(
    store: Store, row: tuple[object, object]
) -> None:
    """A snapshot's record-set row holds two digest strings."""
    store.snapshot([])
    store.migrate()
    store.insert(SNAPSHOT_TABLE, (SNAPSHOT_ID,))
    store.insert(SNAPSHOT_RECORD_SET_TABLE, row)
    detail = "a snapshot_record_sets row's snapshot_id or digest is not a digest string"
    assert store.check() == [Violation("catalog.sqlite", Rule.ROW, detail)]


def test_the_program_on_a_store_without_violations(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """The program exits with 0 and says so for a store without violations."""
    assert main([str(store.root)]) == 0
    assert capsys.readouterr().out == "storecheck: the store has no violation\n"


def test_the_program_on_a_store_with_violations(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """The program prints each violation and their count, and exits with 1."""
    store.write(f"tmp/{PARTIAL}", b"half", 0o600)
    store.write("notes.txt", b"", 0o600)
    assert main([str(store.root)]) == 1
    assert capsys.readouterr().out == (
        f"notes.txt: unexpected: {ODD}\n"
        f"tmp/{PARTIAL}: temporary: is a temporary file of the kind partial, which"
        " this check does not allow\n"
        "storecheck: 2 violations\n"
    )
    assert main([str(store.root), "--temporary", "partial"]) == 1
    assert capsys.readouterr().out.endswith("storecheck: 1 violation\n")


def test_the_program_options(shared: Store, capsys: pytest.CaptureFixture[str]) -> None:
    """The program takes a shared store and a created root, and refuses an odd kind."""
    assert main([str(shared.root), "--shared", "--root-created"]) == 0
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        main([str(shared.root), "--temporary", "unpack"])
    assert exited.value.code == 2


def _program_environment() -> dict[str, str]:
    # Nothing of the test's environment but `PATH` and the session's
    # `PYTHONPATH`, which leads with the network guard's `sitecustomize.py`,
    # so that the program installs the guard as every child of a test must.
    return {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }


def test_the_program_runs_from_the_tests_directory(store: Store) -> None:
    """`python -m storecheck` runs from `tests/`, given only the session's path."""
    done = subprocess.run(  # noqa: S603 - the interpreter that runs these tests
        [sys.executable, "-m", "storecheck", str(store.root)],
        cwd=TESTS,
        env=_program_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (
        0,
        "storecheck: the store has no violation\n",
        "",
    )


def test_the_program_keeps_the_network_guard() -> None:
    """The program's environment keeps the session's path, which installs the guard."""
    probe = (
        "from _guards.network import process_guard; print(process_guard().installed)"
    )
    done = subprocess.run(  # noqa: S603 - the interpreter that runs these tests
        [sys.executable, "-c", probe],
        cwd=TESTS,
        env=_program_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "True\n"), done.stderr

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Check a store directory at rest, from the outside.

The checker reads a store as the store's design describes one at rest, with
no run open, and reports every way in which it differs; it changes nothing.
It is the store's independent witness, modeled on the blind verifier of
ADR 0016, so it is written from the design and the decision records alone,
without reading the store's code, and it imports nothing of provsnap. It
hashes each file with `hashlib` and decodes gzip with the blind verifier's
decoder, `oracle.lockv1`, which follows "Artifacts" in the lock
specification, and computes a record-set digest with the same verifier.

It checks these rules:

- **The lock.** `store.lock` is a regular file, and the checker holds its
  `flock` exclusively for the whole check, so that no run can be open
  (ADR 0080). A lock that another process holds is reported.
- **The layout** (ADR 0078). The root holds `store.lock`, `catalog.sqlite`
  with SQLite's side files, `blobs/`, `tmp/`, `runs/`, `snapshots/`, and
  `tables/`, and nothing else. A blob lies at
  `blobs/sha256/<h0h1>/<h2h3>/<hex>`, named by the 64 hexadecimal digits of
  its own SHA-256. A run's journal is `runs/<run_id>/run.jsonl`. A
  snapshot's directory is named by its ID's 64 digits and holds
  `snapshot.lock`, the retrieval manifest of each run that wrote or reused
  it at `retrieval-<run_id>.jsonl`, and, at `runs/<run_id>.jsonl`, a hard
  link of each of its runs' journals. A record-set table lies at
  `tables/<hex>/records.parquet`, named by the 64 digits of its record-set
  digest; a table's directory holds nothing else, and may be empty, as a
  crash before the table's promotion leaves it.
- **No link** (ADR 0073). Nothing below the root is a symbolic link, and
  the checker follows none: it opens every directory and file one component
  at a time from its parent's descriptor, with `O_NOFOLLOW`.
- **The modes** (ADR 0073). Every directory below the root has mode 0700,
  or 0770 in a store declared shared, with the `setgid` bit exactly when
  its parent has it, since a new directory keeps the bit that it inherited
  and gains no other. The catalog, its side files, and `store.lock` have
  0600, or 0660 when shared; blobs, each `snapshot.lock`, each retrieval
  manifest, and each table 0444; journals 0600; a rebuild's new catalog
  has the catalog's mode, and any other
  temporary 0600, or 0444 once its promotion made it read-only. In a
  private store, the root and everything below it are the user's own, and
  the root is writable by neither group nor others; a root that provsnap
  created has the directories' mode exactly.
- **The blobs** (ADR 0072). Each is a regular file whose bytes hash to its
  name.
- **The catalog** (ADR 0037, ADR 0080). A copy of `catalog.sqlite`, with
  its write-ahead log and rollback journal, opened in a scratch directory,
  passes `PRAGMA quick_check`, which also tests each row against its
  table's `CHECK` constraints. A catalog with no schema and version 0, as a
  crash leaves one between its creation and its schema, is new and holds no
  row; any other has every table of its schema. Every blob row is well
  formed and has its file, and the file agrees with the row in size and in
  a `content_sha256` that the checker computes. Every encoding row and
  revalidation row names
  a blob that has a row, since a removal deletes them with the blob's row.
  When `tmp/` must be empty, every partial row has its file there: a row
  that lost its file is otherwise a crash's leftover that the next lookup
  deletes (ADR 0075). A copy is read, not the file itself, because SQLite
  leaves files beside a catalog in WAL mode that it opens, even read-only.
- **The rows of tables and snapshots** (ADR 0081). A catalog at version 2
  or later also holds a row for each record set and each snapshot, which a
  run adds after the file is durable, so every such row has its file. Every
  `record_sets` row is well formed: its `digest`, `root_sha256`,
  `license_root_sha256`, and `schema_sha256` are digest strings, its `name`
  is a record set's name, and its `records` is a count. Its `digest` is the
  record-set digest of the three others, as "The Record-Set Digest" in the
  lock specification computes it, and its table lies at
  `tables/<hex>/records.parquet`. Every `snapshots` row's `snapshot_id` is
  a digest string, and its `snapshot.lock` lies at
  `snapshots/<hex>/snapshot.lock`. Every `snapshot_record_sets` row holds
  two digest strings and names a `snapshots` row by its `snapshot_id`; it
  need not name a `record_sets` row, since a rebuild restores every row of
  a snapshot but none for a table that fails its check.
- **Temporaries** (ADR 0075). `tmp/` holds only temporaries of the kinds
  that the caller allows, each under a name of the store's grammar: the
  kind, a hyphen, and 32 hexadecimal digits. The kinds are `partial`,
  `put`, `snapshot`, and `catalog`, and, for a table, its sorted runs, and
  a retrieval manifest, `table`, `run`, and `manifest`.

A blob's file with no row is no violation: a removal deletes the row before
the file (ADR 0080), so a crash between the two leaves such a file.
"""

import errno
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Collection
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import override

from oracle.lockv1 import LockV1Error, content_sha256, record_set_digest

STORE_LOCK = "store.lock"
CATALOG = "catalog.sqlite"
CATALOG_SIDE_FILES = ("-wal", "-shm", "-journal")
"""SQLite's files beside a database: the write-ahead log, its index, and the
rollback journal that a crash leaves during a transaction outside WAL mode."""

BLOBS = "blobs"
ALGORITHM = "sha256"
TMP = "tmp"
RUNS = "runs"
SNAPSHOTS = "snapshots"
TABLES = "tables"
JOURNAL = "run.jsonl"
SNAPSHOT_LOCK = "snapshot.lock"
SNAPSHOT_RUNS = "runs"
MANIFEST_PREFIX = "retrieval-"
MANIFEST_SUFFIX = ".jsonl"
"""A retrieval manifest's name in a snapshot's directory is the prefix, the
ID of the run that wrote it, and the suffix."""

TABLE_FILE = "records.parquet"
"""The one file of a table's directory under `tables/`."""

BLOB_TABLE = "blobs"
BLOB_COLUMNS = ("raw_sha256", "size", "content_sha256")
"""The catalog's table of blobs and its columns: the raw digest that keys a
row, the file's size, and its content digest.

The names of the catalog's tables and columns, in its schema version 1, are
part of the store's interface at rest, as its layout is."""

ENCODING_TABLE = "encodings"
ENCODING_COLUMNS = ("raw_sha256", "encoding")
"""The table of the content encodings that each blob was served with."""

PARTIAL_TABLE = "partials"
PARTIAL_COLUMNS = (
    "name",
    "request_key",
    "length",
    "etag",
    "last_modified",
    "final_url_key",
    "created",
)
"""The table of partial files: each file's name in `tmp/`, its request's key,
and its head, with the time it was made."""

REVALIDATION_TABLE = "revalidations"
REVALIDATION_COLUMNS = ("request_key", "raw_sha256", "etag")
"""The table that lets a later run revalidate a stored file: a request's key,
the blob it fetched, and the ETag to send."""

ROWS_VERSION = 2
"""The catalog's version from which it holds rows of tables and snapshots."""

RECORD_SET_TABLE = "record_sets"
RECORD_SET_COLUMNS = (
    "digest",
    "name",
    "records",
    "root_sha256",
    "license_root_sha256",
    "schema_sha256",
)
"""The catalog's table of record sets and its columns: the record-set digest
that keys a row and names its table, the record set's name, its record
count, and the three digests from which the record-set digest is computed."""

SNAPSHOT_TABLE = "snapshots"
SNAPSHOT_COLUMNS = ("snapshot_id",)
"""The table of snapshots, keyed by each snapshot's ID."""

SNAPSHOT_RECORD_SET_TABLE = "snapshot_record_sets"
SNAPSHOT_RECORD_SET_COLUMNS = ("snapshot_id", "digest")
"""The table that names each snapshot's record sets by their digests."""

PRIVATE_DIRECTORY = 0o700
SHARED_DIRECTORY = 0o770
PRIVATE_CATALOG = 0o600
SHARED_CATALOG = 0o660
READ_ONLY = 0o444
OWN_FILE = 0o600

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_FAN_OUT = re.compile(r"[0-9a-f]{2}", re.ASCII)
_FAN_OUT_DIGITS = 4
_RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", re.ASCII)
_RECORD_SET_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}", re.ASCII)
_JOURNAL_SUFFIX = ".jsonl"
_PARTIAL_NAME = re.compile(r"partial-[0-9a-f]{32}", re.ASCII)
_TEMPORARY = re.compile(
    r"(?P<kind>partial|put|snapshot|catalog|table|run|manifest)-[0-9a-f]{32}"
    r"(?P<side>-wal|-shm|-journal)?",
    re.ASCII,
)
_WRITTEN_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH
_PERMISSIONS = 0o7777
_CHUNK = 1 << 16
_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# `O_NONBLOCK` keeps an open from waiting on a FIFO that took a file's place
# after its `lstat`; the `fstat` that follows refuses it.
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_LOCK_FLAGS = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_FOLLOWS_NO_LINK = "is a symbolic link, which the store never follows"


class Rule(StrEnum):
    """What a violation breaks, from a closed list."""

    MISSING = "missing"
    """The root, or a file that every store at rest holds, is absent."""

    LINK = "link"
    """A symbolic link sits below the root, where the store follows none."""

    KIND = "kind"
    """An entry is not a directory, or not a regular file, where one is due."""

    UNREADABLE = "unreadable"
    """An entry cannot be opened or read."""

    UNEXPECTED = "unexpected"
    """A name lies outside the store's layout."""

    MISPLACED = "misplaced"
    """A blob's file is not under the fan-out directories of its name."""

    OWNER = "owner"
    """An entry of a private store is not the user's own."""

    WRITABLE = "writable"
    """A private store's root can be written by group or others."""

    MODE = "mode"
    """An entry's mode is not the one that the store gives it."""

    HASH = "hash"
    """A blob's bytes do not hash to its name."""

    TEMPORARY = "temporary"
    """A temporary file of a kind that the check does not allow is left."""

    LOCKED = "locked"
    """The store lock is held, so a run may be open."""

    CATALOG = "catalog"
    """The catalog cannot be read, or fails `PRAGMA quick_check`."""

    ROW = "row"
    """A blob or record-set row is malformed, has no file, or disagrees with it."""

    JOURNAL = "journal"
    """A snapshot's journal is not a hard link of its run's journal."""


class Temporary(StrEnum):
    """The kinds of temporary file under `tmp/`, by the prefix of their names."""

    PARTIAL = "partial"
    """A download's partial file."""

    PUT = "put"
    """An API response's body being written."""

    SNAPSHOT = "snapshot"
    """A `snapshot.lock` being written."""

    CATALOG = "catalog"
    """A rebuild's new catalog, with its side files."""

    TABLE = "table"
    """A record-set table being written."""

    RUN = "run"
    """A sorted run of a table's rows, written before the runs are merged."""

    MANIFEST = "manifest"
    """A retrieval manifest being written."""


@dataclass(frozen=True, slots=True, order=True)
class Violation:
    """One way in which the store differs from a store at rest.

    Attributes:
        path: The entry's path below the root, or `.` for the root itself.
        rule: What it breaks.
        detail: How, in words that hold no byte of a file.
    """

    path: str
    rule: Rule
    detail: str

    @override
    def __str__(self) -> str:
        """Show the violation on one line.

        Returns:
            The path, the rule, and the detail.
        """
        return f"{self.path}: {self.rule}: {self.detail}"


def check_store(
    root: str | os.PathLike[str],
    *,
    shared: bool = False,
    temporaries: Collection[Temporary] = (),
    root_created: bool = False,
    uid: int | None = None,
) -> list[Violation]:
    """Check a store directory at rest, and report every violation.

    The check changes nothing in the store. It holds the store lock
    exclusively while it runs, and lets it go before it returns.

    Args:
        root: The store's root. The check follows any link on the path to
            it, since that path is the user's own setting, and none below
            it.
        shared: Whether the store is declared shared, which sets its modes
            and drops the owner checks.
        temporaries: The kinds of temporary file that `tmp/` may hold; none
            by default.
        root_created: Whether provsnap created the root, so that it must have
            the directories' mode exactly.
        uid: The user whose store it is; the process's own by default.

    Returns:
        Every violation, sorted by path, rule, and detail; empty when the
        store is as a store at rest must be.
    """
    with ExitStack() as stack:
        check = _Check(
            stack,
            shared=shared,
            temporaries=frozenset(Temporary(kind) for kind in temporaries),
            uid=os.getuid() if uid is None else uid,
        )
        check.store(os.fspath(root), root_created=root_created)
        # Rows that repeat one finding, as two encodings of one missing blob,
        # are one violation.
        return sorted(set(check.violations))


@dataclass(frozen=True, slots=True)
class _Blob:
    """A blob's file that passed its own checks: its size and content digest.

    `content` is `None` for a gzip file that the decoder rejects.
    """

    size: int
    content: str | None


@dataclass(frozen=True, slots=True)
class _Directory:
    """An open directory below the root, with its mode as `fstat` gave it."""

    fd: int
    mode: int
    path: PurePosixPath


class _CatalogError(Exception):
    """The catalog cannot be read, or fails its check."""


class _Check:
    """One check of one store: its settings, open descriptors, and findings."""

    def __init__(
        self,
        stack: ExitStack,
        *,
        shared: bool,
        temporaries: frozenset[Temporary],
        uid: int,
    ) -> None:
        self._stack = stack
        self._shared = shared
        self._temporaries = temporaries
        self._uid = uid
        self.violations: list[Violation] = []
        # Each blob that passed its checks, by its digest string, and the hex
        # name of each regular file that sits where its name puts it.
        self._blobs: dict[str, _Blob] = {}
        self._placed: set[str] = set()
        # The hex name of each table directory that holds its table as a
        # regular file, and of each snapshot directory that holds its lock.
        self._tables_found: set[str] = set()
        self._snapshot_locks: set[str] = set()
        # The name of each partial file that `tmp/` holds as a regular file.
        self._partials: set[str] = set()
        # Each run's journal and each snapshot's link of one, by device and
        # inode.
        self._journals: dict[str, tuple[int, int]] = {}
        self._links: list[tuple[PurePosixPath, str, tuple[int, int]]] = []
        self._directory_mode = SHARED_DIRECTORY if shared else PRIVATE_DIRECTORY
        self._catalog_mode = SHARED_CATALOG if shared else PRIVATE_CATALOG

    def store(self, root: str, *, root_created: bool) -> None:
        here = PurePosixPath(".")
        try:
            fd = os.open(root, _ROOT_FLAGS)
        except FileNotFoundError:
            self._report(here, Rule.MISSING, "is missing")
            return
        except NotADirectoryError:
            self._report(here, Rule.KIND, "is not a directory")
            return
        except OSError as error:
            self._unreadable(here, error)
            return
        self._stack.callback(os.close, fd)
        top = _Directory(fd, os.fstat(fd).st_mode, here)
        self._root(top, root, root_created=root_created)
        self._lock(top)
        entries = self._entries(top)
        if entries is not None:
            self._layout(top, entries)

    def _layout(self, top: _Directory, entries: dict[str, os.stat_result]) -> None:
        for name in (STORE_LOCK, CATALOG):
            if name not in entries:
                self._report(PurePosixPath(name), Rule.MISSING, "is missing")
        walks = {
            BLOBS: self._blobs_directory,
            TMP: self._tmp,
            RUNS: self._runs,
            SNAPSHOTS: self._snapshots,
            TABLES: self._tables,
        }
        own_files = {
            STORE_LOCK,
            CATALOG,
            *(CATALOG + side for side in CATALOG_SIDE_FILES),
        }
        for name, entry in entries.items():
            path = PurePosixPath(name)
            if name in walks:
                opened = self._directory(top, name, entry)
                if opened is not None:
                    walks[name](opened)
            elif name in own_files:
                self._file(path, entry, {self._catalog_mode})
            else:
                self._unexpected(path, entry)
        for link, run, identity in self._links:
            if self._journals.get(run, identity) != identity:
                journal = PurePosixPath(RUNS, run, JOURNAL)
                self._report(link, Rule.JOURNAL, f"is not a hard link of {journal}")
        catalog = entries.get(CATALOG)
        if catalog is not None and stat.S_ISREG(catalog.st_mode):
            self._catalog(top)

    def _root(self, top: _Directory, root: str, *, root_created: bool) -> None:
        status = os.fstat(top.fd)
        self._owner(top.path, status)
        mode = status.st_mode & _PERMISSIONS
        if root_created:
            # The root's own parent lies outside the store, and gives it any
            # `setgid` bit that it inherited.
            parent = Path(root).resolve().parent.stat()
            expected = self._directory_mode | (parent.st_mode & stat.S_ISGID)
            if mode != expected:
                detail = f"has mode {mode:04o}, not {expected:04o}"
                self._report(top.path, Rule.MODE, detail)
        elif not self._shared and mode & _WRITTEN_BY_OTHERS:
            self._report(
                top.path,
                Rule.WRITABLE,
                f"can be written by group or others, with mode {mode:04o}, in a"
                " store not declared shared",
            )

    def _lock(self, top: _Directory) -> None:
        # The lock is taken before anything else is read, so that the rest of
        # the check sees a store that no run changes.
        path = PurePosixPath(STORE_LOCK)
        try:
            status = os.stat(STORE_LOCK, dir_fd=top.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(status.st_mode):
            return
        try:
            fd = os.open(STORE_LOCK, _LOCK_FLAGS, dir_fd=top.fd)
        except OSError as error:
            self._unreadable(path, error)
            return
        self._stack.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            detail = "is held by another process, so a run may be open"
            self._report(path, Rule.LOCKED, detail)

    def _blobs_directory(self, blobs: _Directory) -> None:
        for name, entry in (self._entries(blobs) or {}).items():
            if name != ALGORITHM:
                self._unexpected(blobs.path / name, entry)
                continue
            opened = self._directory(blobs, name, entry)
            if opened is not None:
                self._fan_out(opened, prefix="")

    def _fan_out(self, directory: _Directory, *, prefix: str) -> None:
        # Two levels of directories, each named by two hexadecimal digits, and
        # the blobs below the second.
        for name, entry in (self._entries(directory) or {}).items():
            path = directory.path / name
            if len(prefix) < _FAN_OUT_DIGITS:
                if _FAN_OUT.fullmatch(name) is None:
                    self._unexpected(path, entry)
                    continue
                opened = self._directory(directory, name, entry)
                if opened is not None:
                    self._fan_out(opened, prefix=prefix + name)
            elif _HEX64.fullmatch(name) is None:
                self._unexpected(path, entry)
            else:
                self._blob(directory, name, entry, prefix=prefix)

    def _blob(
        self, directory: _Directory, name: str, entry: os.stat_result, *, prefix: str
    ) -> None:
        path = directory.path / name
        if not self._file(path, entry, {READ_ONLY}):
            return
        if not name.startswith(prefix):
            home = PurePosixPath(BLOBS, ALGORITHM, name[:2], name[2:4], name)
            self._report(
                path, Rule.MISPLACED, f"is not at the path of its name, {home}"
            )
            return
        self._placed.add(name)
        data = self._read(directory, name)
        if data is None:
            return
        raw = hashlib.sha256(data).hexdigest()
        if raw != name:
            self._report(path, Rule.HASH, f"hashes to sha256:{raw}, not to its name")
            return
        try:
            content: str | None = content_sha256(data)
        except LockV1Error:
            content = None
        self._blobs[f"sha256:{name}"] = _Blob(len(data), content)

    def _tmp(self, tmp: _Directory) -> None:
        for name, entry in (self._entries(tmp) or {}).items():
            path = tmp.path / name
            found = _TEMPORARY.fullmatch(name)
            if found is None or (found["side"] and found["kind"] != Temporary.CATALOG):
                self._unexpected(path, entry)
                continue
            kind = Temporary(found["kind"])
            # A rebuild's new catalog becomes the catalog, so it has the
            # catalog's mode; any other temporary is the user's alone until a
            # promotion makes it read-only just before its rename.
            if kind is Temporary.CATALOG:
                modes = {self._catalog_mode}
            else:
                modes = {OWN_FILE, READ_ONLY}
            if not self._file(path, entry, modes):
                continue
            if kind is Temporary.PARTIAL:
                self._partials.add(name)
            if kind not in self._temporaries:
                self._report(
                    path,
                    Rule.TEMPORARY,
                    f"is a temporary file of the kind {kind}, which this check"
                    " does not allow",
                )

    def _runs(self, runs: _Directory) -> None:
        for name, entry in (self._entries(runs) or {}).items():
            if _RUN_ID.fullmatch(name) is None:
                self._unexpected(runs.path / name, entry)
                continue
            run = self._directory(runs, name, entry)
            if run is None:
                continue
            for inner, status in (self._entries(run) or {}).items():
                path = run.path / inner
                if inner != JOURNAL:
                    self._unexpected(path, status)
                elif self._file(path, status, {OWN_FILE}):
                    self._journals[name] = (status.st_dev, status.st_ino)

    def _snapshots(self, snapshots: _Directory) -> None:
        for name, entry in (self._entries(snapshots) or {}).items():
            if _HEX64.fullmatch(name) is None:
                self._unexpected(snapshots.path / name, entry)
                continue
            snapshot = self._directory(snapshots, name, entry)
            if snapshot is None:
                continue
            for inner, status in (self._entries(snapshot) or {}).items():
                path = snapshot.path / inner
                if inner == SNAPSHOT_LOCK:
                    if self._file(path, status, {READ_ONLY}):
                        self._snapshot_locks.add(name)
                elif _is_manifest(inner):
                    self._file(path, status, {READ_ONLY})
                elif inner == SNAPSHOT_RUNS:
                    runs = self._directory(snapshot, inner, status)
                    if runs is not None:
                        self._snapshot_runs(runs)
                else:
                    self._unexpected(path, status)

    def _snapshot_runs(self, runs: _Directory) -> None:
        for name, entry in (self._entries(runs) or {}).items():
            path = runs.path / name
            run = name.removesuffix(_JOURNAL_SUFFIX)
            if run == name or _RUN_ID.fullmatch(run) is None:
                self._unexpected(path, entry)
            elif self._file(path, entry, {OWN_FILE}):
                self._links.append((path, run, (entry.st_dev, entry.st_ino)))

    def _tables(self, tables: _Directory) -> None:
        # Each table's directory is named by its record-set digest's 64
        # digits and holds its one file, or nothing when a crash came before
        # the table's promotion.
        for name, entry in (self._entries(tables) or {}).items():
            if _HEX64.fullmatch(name) is None:
                self._unexpected(tables.path / name, entry)
                continue
            table = self._directory(tables, name, entry)
            if table is None:
                continue
            for inner, status in (self._entries(table) or {}).items():
                path = table.path / inner
                if inner != TABLE_FILE:
                    self._unexpected(path, status)
                elif self._file(path, status, {READ_ONLY}):
                    self._tables_found.add(name)

    def _catalog(self, top: _Directory) -> None:
        path = PurePosixPath(CATALOG)
        with tempfile.TemporaryDirectory(prefix="storecheck-") as scratch:
            for suffix in ("", "-wal", "-journal"):
                self._copy(top, CATALOG + suffix, Path(scratch, CATALOG + suffix))
            try:
                rows = _read_catalog(Path(scratch, CATALOG))
            except _CatalogError as error:
                self._report(path, Rule.CATALOG, str(error))
                return
        for row in rows.blobs:
            self._row(path, row)
        blobs = {row[0] for row in rows.blobs}
        for (raw,) in rows.encodings:
            if not _is_digest(raw):
                detail = "an encoding row's raw_sha256 is not a digest string"
                self._report(path, Rule.ROW, detail)
            elif raw not in blobs:
                detail = f"an encoding row names {raw}, which has no blob row"
                self._report(path, Rule.ROW, detail)
        for key, raw in rows.revalidations:
            if not _is_digest(key) or not _is_digest(raw):
                detail = (
                    "a revalidation row's request_key or raw_sha256 is not a digest"
                    " string"
                )
                self._report(path, Rule.ROW, detail)
            elif raw not in blobs:
                detail = (
                    f"the revalidation row of {key} names {raw}, which has no blob row"
                )
                self._report(path, Rule.ROW, detail)
        self._partial_rows(path, rows.partials)
        self._snapshot_rows(path, rows)

    def _snapshot_rows(self, path: PurePosixPath, rows: "_Rows") -> None:
        # The rows of record sets and snapshots, which a catalog holds from
        # its version 2 on (ADR 0081).
        for row in rows.record_sets:
            self._record_set_row(path, row)
        for (snapshot,) in rows.snapshots:
            self._snapshot_row(path, snapshot)
        snapshots = {snapshot for (snapshot,) in rows.snapshots}
        for snapshot, record_set in rows.snapshot_record_sets:
            if not _is_digest(snapshot) or not _is_digest(record_set):
                detail = (
                    f"a {SNAPSHOT_RECORD_SET_TABLE} row's snapshot_id or digest is not"
                    " a digest string"
                )
                self._report(path, Rule.ROW, detail)
            elif snapshot not in snapshots:
                detail = (
                    f"the {SNAPSHOT_RECORD_SET_TABLE} row of {snapshot} and"
                    f" {record_set} names no {SNAPSHOT_TABLE} row"
                )
                self._report(path, Rule.ROW, detail)

    def _record_set_row(self, path: PurePosixPath, row: tuple[object, ...]) -> None:
        values = dict(zip(RECORD_SET_COLUMNS, row, strict=True))
        for column in ("digest", "root_sha256", "license_root_sha256", "schema_sha256"):
            if not _is_digest(values[column]):
                detail = f"a {RECORD_SET_TABLE} row's {column} is not a digest string"
                self._report(path, Rule.ROW, detail)
                return
        key = str(values["digest"])
        name, records = values["name"], values["records"]
        if type(name) is not str or _RECORD_SET_NAME.fullmatch(name) is None:
            detail = (
                f"the {RECORD_SET_TABLE} row of {key} gives a name that is no record"
                " set's name"
            )
            self._report(path, Rule.ROW, detail)
        if type(records) is not int or records < 0:
            detail = (
                f"the {RECORD_SET_TABLE} row of {key} gives records that are no count"
            )
            self._report(path, Rule.ROW, detail)
        computed = record_set_digest(
            str(values["root_sha256"]),
            str(values["schema_sha256"]),
            str(values["license_root_sha256"]),
        )
        if computed != key:
            detail = (
                f"the {RECORD_SET_TABLE} row of {key} gives three digests whose"
                f" record-set digest is {computed}"
            )
            self._report(path, Rule.ROW, detail)
        hexes = key.removeprefix(f"{ALGORITHM}:")
        if hexes not in self._tables_found:
            # A file that sits at the table's path but failed its own checks
            # is reported there too.
            table = PurePosixPath(TABLES, hexes, TABLE_FILE)
            detail = f"the {RECORD_SET_TABLE} row of {key} has no table at {table}"
            self._report(path, Rule.ROW, detail)

    def _snapshot_row(self, path: PurePosixPath, snapshot: object) -> None:
        if not _is_digest(snapshot):
            detail = f"a {SNAPSHOT_TABLE} row's snapshot_id is not a digest string"
            self._report(path, Rule.ROW, detail)
            return
        hexes = str(snapshot).removeprefix(f"{ALGORITHM}:")
        if hexes not in self._snapshot_locks:
            lock = PurePosixPath(SNAPSHOTS, hexes, SNAPSHOT_LOCK)
            detail = f"the {SNAPSHOT_TABLE} row of {snapshot} has no {lock}"
            self._report(path, Rule.ROW, detail)

    def _partial_rows(
        self, path: PurePosixPath, rows: list[tuple[object, ...]]
    ) -> None:
        # A partial row that lost its file is a crash's leftover, which the
        # next lookup of its request deletes, so it breaks a rule only where
        # `tmp/` must be empty.
        for (name,) in rows:
            if type(name) is not str or _PARTIAL_NAME.fullmatch(name) is None:
                detail = "a partial row's name is not the name of a partial file"
                self._report(path, Rule.ROW, detail)
            elif not self._temporaries and name not in self._partials:
                tmp = PurePosixPath(TMP, name)
                detail = f"the partial row of {name} has no file at {tmp}"
                self._report(path, Rule.ROW, detail)

    def _copy(self, top: _Directory, name: str, target: Path) -> None:
        # Only a regular file is copied, through a descriptor that follows no
        # link; the checks of the layout report anything else.
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=top.fd)
        except FileNotFoundError:
            return
        except OSError as error:
            if error.errno != errno.ELOOP:
                self._unreadable(PurePosixPath(name), error)
            return
        with closing(os.fdopen(fd, "rb", buffering=0)) as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return
            with target.open("xb") as copy:
                shutil.copyfileobj(source, copy)

    def _row(self, path: PurePosixPath, row: tuple[object, ...]) -> None:
        raw, size, content = row
        if type(raw) is not str or _DIGEST.fullmatch(raw) is None:
            detail = (
                "a blob row's raw_sha256 is not a digest string: it is a"
                f" {type(raw).__name__} of another form"
            )
            self._report(path, Rule.ROW, detail)
            return
        if type(size) is not int or size < 0:
            detail = f"the row of {raw} gives a size that is no count of bytes"
            self._report(path, Rule.ROW, detail)
            return
        if type(content) is not str or _DIGEST.fullmatch(content) is None:
            detail = f"the row of {raw} gives a content_sha256 that is no digest string"
            self._report(path, Rule.ROW, detail)
            return
        blob = self._blobs.get(raw)
        if blob is None:
            # A file that sits where its name puts it but failed its own
            # checks is reported there.
            if raw.removeprefix("sha256:") not in self._placed:
                self._report(path, Rule.ROW, f"the row of {raw} has no file")
            return
        if blob.size != size:
            detail = (
                f"the row of {raw} gives a size of {size} bytes, but its file holds"
                f" {blob.size}"
            )
            self._report(path, Rule.ROW, detail)
        if blob.content is None:
            detail = (
                f"the row of {raw} gives content_sha256 {content}, but its file is"
                " gzip that the decoder rejects"
            )
            self._report(path, Rule.ROW, detail)
        elif blob.content != content:
            detail = (
                f"the row of {raw} gives content_sha256 {content}, but its file's"
                f" content hashes to {blob.content}"
            )
            self._report(path, Rule.ROW, detail)

    def _directory(
        self, parent: _Directory, name: str, entry: os.stat_result
    ) -> _Directory | None:
        # Open a directory below the root and check it, or report why not.
        path = parent.path / name
        if stat.S_ISLNK(entry.st_mode):
            self._report(path, Rule.LINK, _FOLLOWS_NO_LINK)
            return None
        if not stat.S_ISDIR(entry.st_mode):
            self._report(path, Rule.KIND, "is not a directory")
            return None
        status = entry
        mode = status.st_mode & _PERMISSIONS
        self._owner(path, status)
        expected = self._directory_mode | (parent.mode & stat.S_ISGID)
        if mode != expected:
            self._report(path, Rule.MODE, f"has mode {mode:04o}, not {expected:04o}")
        try:
            fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent.fd)
        except OSError as error:
            self._unreadable(path, error)
            return None
        self._stack.callback(os.close, fd)
        return _Directory(fd, os.fstat(fd).st_mode, path)

    def _file(
        self, path: PurePosixPath, entry: os.stat_result, modes: Collection[int]
    ) -> bool:
        # Check a file's kind, owner, and mode from its `lstat`, and say
        # whether it is a regular file.
        if stat.S_ISLNK(entry.st_mode):
            self._report(path, Rule.LINK, _FOLLOWS_NO_LINK)
            return False
        if not stat.S_ISREG(entry.st_mode):
            self._report(path, Rule.KIND, "is not a regular file")
            return False
        self._owner(path, entry)
        mode = entry.st_mode & _PERMISSIONS
        if mode not in modes:
            allowed = " or ".join(f"{each:04o}" for each in sorted(modes, reverse=True))
            self._report(path, Rule.MODE, f"has mode {mode:04o}, not {allowed}")
        return True

    def _read(self, directory: _Directory, name: str) -> bytes | None:
        path = directory.path / name
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=directory.fd)
        except OSError as error:
            if error.errno == errno.ELOOP:
                self._report(path, Rule.LINK, _FOLLOWS_NO_LINK)
            else:
                self._unreadable(path, error)
            return None
        with closing(os.fdopen(fd, "rb", buffering=0)) as file:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                self._report(path, Rule.KIND, "is not a regular file")
                return None
            pieces: list[bytes] = []
            while piece := file.read(_CHUNK):
                pieces.append(piece)
            return b"".join(pieces)

    def _entries(self, directory: _Directory) -> dict[str, os.stat_result] | None:
        try:
            names = sorted(os.listdir(directory.fd))  # noqa: PTH208 - a descriptor, not a path
            return {
                name: os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
                for name in names
            }
        except OSError as error:
            self._unreadable(directory.path, error)
            return None

    def _owner(self, path: PurePosixPath, status: os.stat_result) -> None:
        if not self._shared and status.st_uid != self._uid:
            detail = f"is owned by user {status.st_uid}, not {self._uid}"
            self._report(path, Rule.OWNER, detail)

    def _unexpected(self, path: PurePosixPath, entry: os.stat_result) -> None:
        if stat.S_ISLNK(entry.st_mode):
            self._report(path, Rule.LINK, _FOLLOWS_NO_LINK)
        else:
            self._report(path, Rule.UNEXPECTED, "is not part of the store's layout")

    def _unreadable(self, path: PurePosixPath, error: OSError) -> None:
        name = errno.errorcode.get(error.errno or 0, "an unknown error")
        self._report(path, Rule.UNREADABLE, f"cannot be opened or read: {name}")

    def _report(self, path: PurePosixPath, rule: Rule, detail: str) -> None:
        self.violations.append(Violation(str(path), rule, detail))


@dataclass(frozen=True, slots=True)
class _Rows:
    """The columns of the catalog's rows that the checker compares."""

    blobs: list[tuple[object, ...]]
    encodings: list[tuple[object, ...]]
    revalidations: list[tuple[object, ...]]
    partials: list[tuple[object, ...]]
    record_sets: list[tuple[object, ...]] = field(default_factory=list)
    snapshots: list[tuple[object, ...]] = field(default_factory=list)
    snapshot_record_sets: list[tuple[object, ...]] = field(default_factory=list)


def _read_catalog(path: Path) -> _Rows:
    # Read a copy of the catalog, which SQLite may recover and change; the
    # store's own file is never opened by SQLite.
    try:
        with closing(sqlite3.connect(path, autocommit=True)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            result = [str(row[0]) for row in connection.execute("PRAGMA quick_check")]
            if result != ["ok"]:
                found = "; ".join(line for row in result for line in row.splitlines())
                msg = f"fails PRAGMA quick_check: {found}"
                raise _CatalogError(msg)
            # A catalog with no schema and version 0 is new: a crash between
            # its exclusive creation and its schema leaves one, and the next
            # open creates the schema.
            (tables,) = connection.execute(
                "SELECT count(*) FROM sqlite_master"
            ).fetchone()
            (version,) = connection.execute("PRAGMA user_version").fetchone()
            if tables == 0 and version == 0:
                return _Rows(blobs=[], encodings=[], revalidations=[], partials=[])
            rows = _Rows(
                blobs=_select(connection, BLOB_TABLE, BLOB_COLUMNS),
                encodings=_select(connection, ENCODING_TABLE, ("raw_sha256",)),
                revalidations=_select(
                    connection, REVALIDATION_TABLE, ("request_key", "raw_sha256")
                ),
                partials=_select(connection, PARTIAL_TABLE, ("name",)),
            )
            if type(version) is int and version >= ROWS_VERSION:
                rows.record_sets.extend(
                    _select(connection, RECORD_SET_TABLE, RECORD_SET_COLUMNS)
                )
                rows.snapshots.extend(
                    _select(connection, SNAPSHOT_TABLE, SNAPSHOT_COLUMNS)
                )
                rows.snapshot_record_sets.extend(
                    _select(
                        connection,
                        SNAPSHOT_RECORD_SET_TABLE,
                        SNAPSHOT_RECORD_SET_COLUMNS,
                    )
                )
            return rows
    except sqlite3.Error as error:
        msg = f"cannot be read: {error}"
        raise _CatalogError(msg) from error


def _select(
    connection: sqlite3.Connection, table: str, columns: tuple[str, ...]
) -> list[tuple[object, ...]]:
    # Every name is one of this module's constants, never input.
    query = f"SELECT {', '.join(columns)} FROM {table}"  # noqa: S608 - fixed names
    return [tuple(row) for row in connection.execute(query)]


def _is_digest(value: object) -> bool:
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _is_manifest(name: str) -> bool:
    run = name.removeprefix(MANIFEST_PREFIX).removesuffix(MANIFEST_SUFFIX)
    return (
        name == f"{MANIFEST_PREFIX}{run}{MANIFEST_SUFFIX}"
        and _RUN_ID.fullmatch(run) is not None
    )

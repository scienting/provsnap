# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The catalog: the store's SQLite index over its files.

ADR 0037 makes the catalog an index that can be rebuilt from the files and
is never trusted over them, and ADR 0074 says how it is opened, hardened,
checked, and used. `SqliteCatalog` implements the `Catalog` and
`SnapshotCatalog` ports of `provsnap._ports`, and no type, exception, or
constant of `sqlite3` crosses them. Every failure is one of the store's
errors, or a plain `InternalError` for a defect in provsnap, and none
carries an SQLite exception as its cause or its context.

**The floor.**
The catalog needs SQLite 3.31.0 or later, the release that brought the
`trusted_schema` setting. Before it touches the disk, the open compares the
linked SQLite's version with the floor, and looks up each setting that the
hardening needs, and refuses a lower version or a missing setting with
`store.catalog_unusable`.

**The checked open** (ADR 0074).
SQLite opens a database by its path and follows a link there, so the store
makes and checks the file itself:

1. When the file is missing, the store's disk seam creates it exclusively,
   without following a link, with the catalog's exact mode, so that SQLite
   never creates it and its side files take that mode. An open of the
   existing catalog alone, as a store opened for reading makes, creates
   nothing and finds no catalog instead.
2. The seam opens the file without following a link and checks it. In a
   private store, it must be a regular file that the user owns and that
   neither group nor others can write; in a store declared shared, a
   regular file of any owner. The seam keeps the file's device and inode,
   and the descriptor stays open, so that the inode cannot be given to
   another file meanwhile.
3. The connection opens the path. A fresh `lstat` of the same path, made
   through the seam, must then give the kept device and inode, or the
   catalog is refused with `store.unusable`.
4. Before any row is read, the connection turns defensive mode on and
   `trusted_schema`, triggers, views, and extension loading off, and reads
   each back.
5. `PRAGMA quick_check` must answer `ok`. Then `user_version` and the rows
   of `sqlite_master` are read together, in one read transaction.
6. A file whose version is 0 and whose `sqlite_master` is empty is new: its
   schema is created in one transaction that reads both again first. A
   known older version is migrated one step at a time, each step in one
   transaction that reads both again first. A schema other than its
   version's, or a newer version, is refused with `store.catalog_unusable`.
7. Only then is WAL mode set, so a file that a check refused is never
   written to; the answer must be `wal`. `synchronous` is then `NORMAL`.

**One checked descriptor per file.**
Closing any descriptor of a file drops every POSIX lock that the process
holds on it, SQLite's own included, so another process could then write
the catalog at the same time as a connection of this one. The descriptors
of step 2 are therefore kept in one registry for the process, by the file's
device and inode. A second open of a file that the process has open as a
catalog checks it through the descriptor kept for it. The descriptors of a
file are closed only once the last catalog of that file has closed its
connection.

**Calls** (ADR 0074).
One connection serves each open catalog, from worker threads, one call at a
time behind the catalog's own capacity limiter of one. Each call is one
short transaction within one worker-thread call: `BEGIN IMMEDIATE` for a
write, and a plain `BEGIN` where a read must see one snapshot. The busy
timeout is zero. A call whose statement meets a busy database, the
`COMMIT` included, is rolled back within the same worker-thread call, and
the whole call runs again after a wait of 50 milliseconds through the
`Clock` port, for up to 60 seconds, then fails with `store.locked`. A
database is busy when the error's primary result code, the low byte of its
extended code, is `SQLITE_BUSY`, so that `SQLITE_BUSY_RECOVERY` and its kin
are retried too. A progress handler, every 10,000 steps of SQLite's virtual
machine, ends a statement once the call's task has been canceled, and the
call then raises the cancellation. Closing, and the cleanup after a failed
open, are shielded and bounded by the default policy's grace for cleanups
(ADR 0009, ADR 0064).

**Rows** (ADR 0074, ADR 0077).
The schema's `CHECK` constraints test each column's type and form with
SQLite's built-in functions, on columns declared with no type, so that
SQLite converts nothing before a check sees it. A write that a constraint
refuses is a defect in provsnap, a plain `InternalError`. An insert that
meets its key does nothing, through `ON CONFLICT (<key>) DO NOTHING`, which
still refuses a row that breaks a constraint. Every row is checked again as
it is read, and a row that breaks its rules is ignored as damaged; the next
write for its key replaces it. A blob row whose size or content digest
differs from the facts of a blob being added is replaced by them. No row
holds a URL: requests and the URLs that answered them are kept as the
SHA-256 of their canonical text.

`PRAGMA quick_check` also tests the `CHECK` constraints of every row, so a
file that holds a row that breaks one is refused at its next open, as any
damaged catalog is, and the rebuild is the user's way back (ADR 0080).

**Version 2: record sets and snapshots** (ADR 0081, ADR 0087).
The schema's second step adds three tables. `record_sets` keys each record
set's table by its record-set digest ("The Record-Set Digest" in the lock
specification), with the record set's name, its count of records, and the
three digests that the record-set digest is computed from. The name is
informative: two record sets with one description and the same records
share a digest and a table, and the row keeps the name that it was added
with. `snapshots` keys each snapshot by its ID, and `snapshot_record_sets`
holds each pair of a snapshot and the record-set digest of one of its
record sets. A record set's row is added once its table is durable, and a
snapshot's rows once its `snapshot.lock` is, so that every row has its
file. A snapshot's pairs need not name a record set that has a row: the
rebuild gives a table that fails its verification no row, and restores
every snapshot's pairs all the same. A record set's row whose record-set
digest is not the digest of its three digests is damaged, as is a
snapshot whose pairs break a rule. A record set's row or a snapshot's rows
that disagree with the facts being added are replaced by them. Those facts
come from a table that was just verified or a lock that the strict reader
just accepted. `gc` reads none of these rows: what it keeps comes
from the files under `snapshots/` (ADR 0037).

**The rebuild's new catalog** (ADR 0080).
`SqliteCatalog.build` draws a name `tmp/catalog-<32 hexadecimal digits>`,
creates the file exclusively with the catalog's mode for the store's kind,
since it becomes the catalog, and opens it by the same steps. It takes the
rebuild's rows of blobs, record sets, and snapshots alone. `finish` then
closes it, which merges its write-ahead log and removes its side files, and
syncs it, so that the rebuild can rename it over `catalog.sqlite`;
`discard` removes it instead.
"""

import errno
import math
import re
import sqlite3
import threading
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from functools import cache, partial
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Self
from urllib.parse import quote

import anyio
from anyio import from_thread, to_thread

from provsnap._core.canonical import MAX_INTEGER, is_digest_string
from provsnap._core.errors import InternalError, ProvsnapError, StoreError
from provsnap._core.merkle import record_set_digest
from provsnap._core.schema import RECORD_SET_NAME
from provsnap._net.policy import POLICIES
from provsnap._ports import (
    BlobRecord,
    Clock,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
    SnapshotRow,
    TableRecord,
)
from provsnap._store.disk import (
    FileKind,
    FileStatus,
    StoreRoot,
    describe,
    error_name,
)
from provsnap._store.errors import (
    CatalogUnusableError,
    IoFailedError,
    NoSpaceError,
    StoreLockedError,
    StoreUnusableError,
)
from provsnap._store.layout import (
    CATALOG,
    NAME_DRAWS,
    TMP,
    RandomSource,
    TemporaryKind,
    catalog_journal,
    catalog_side_files,
    is_temporary_name,
    temporary_name,
    temporary_path,
)

SQLITE_FLOOR = (3, 31, 0)
"""The oldest SQLite that the catalog opens, which brought `trusted_schema`."""

BUSY_RETRY = 0.05
"""How long a call that met a busy catalog waits before it runs again, in
seconds (ADR 0080)."""

BUSY_BOUND = 60.0
"""How long a call goes on running again while the catalog stays busy, in
seconds, before it fails with `store.locked` (ADR 0080)."""

PROGRESS_STEPS = 10_000
"""The steps of SQLite's virtual machine between two polls of the progress
handler for a cancellation (ADR 0080)."""

SYNCHRONOUS = "NORMAL"
"""The catalog's `synchronous` setting in WAL mode (ADR 0080)."""

HARDENING: tuple[tuple[str, bool], ...] = (
    ("SQLITE_DBCONFIG_DEFENSIVE", True),
    ("SQLITE_DBCONFIG_TRUSTED_SCHEMA", False),
    ("SQLITE_DBCONFIG_ENABLE_TRIGGER", False),
    ("SQLITE_DBCONFIG_ENABLE_VIEW", False),
    ("SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION", False),
)
"""Each setting of the connection, by the name of its `sqlite3` constant, and
whether it is on, set before any row is read (ADR 0074)."""

SCHEMA: tuple[str, ...] = (
    """CREATE TABLE blobs (
    raw_sha256 PRIMARY KEY CHECK (
        typeof(raw_sha256) = 'text'
        AND length(raw_sha256) = 71
        AND substr(raw_sha256, 1, 7) = 'sha256:'
        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    size CHECK (typeof(size) = 'integer' AND size >= 0),
    content_sha256 CHECK (
        typeof(content_sha256) = 'text'
        AND length(content_sha256) = 71
        AND substr(content_sha256, 1, 7) = 'sha256:'
        AND substr(content_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    )
)""",
    "CREATE INDEX blobs_by_content ON blobs (content_sha256)",
    """CREATE TABLE encodings (
    raw_sha256 CHECK (
        typeof(raw_sha256) = 'text'
        AND length(raw_sha256) = 71
        AND substr(raw_sha256, 1, 7) = 'sha256:'
        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    encoding CHECK (
        typeof(encoding) = 'text' AND encoding IN ('identity', 'gzip')
    ),
    PRIMARY KEY (raw_sha256, encoding)
)""",
    """CREATE TABLE partials (
    name PRIMARY KEY CHECK (
        typeof(name) = 'text'
        AND length(name) = 40
        AND substr(name, 1, 8) = 'partial-'
        AND substr(name, 9) NOT GLOB '*[^0-9a-f]*'
    ),
    request_key CHECK (
        typeof(request_key) = 'text'
        AND length(request_key) = 71
        AND substr(request_key, 1, 7) = 'sha256:'
        AND substr(request_key, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    length CHECK (typeof(length) = 'integer' AND length >= 0),
    etag CHECK (etag IS NULL OR typeof(etag) = 'text'),
    last_modified CHECK (last_modified IS NULL OR typeof(last_modified) = 'text'),
    final_url_key CHECK (
        typeof(final_url_key) = 'text'
        AND length(final_url_key) = 71
        AND substr(final_url_key, 1, 7) = 'sha256:'
        AND substr(final_url_key, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    created CHECK (typeof(created) = 'integer')
)""",
    "CREATE INDEX partials_by_request ON partials (request_key)",
    """CREATE TABLE revalidations (
    request_key PRIMARY KEY CHECK (
        typeof(request_key) = 'text'
        AND length(request_key) = 71
        AND substr(request_key, 1, 7) = 'sha256:'
        AND substr(request_key, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    raw_sha256 CHECK (
        typeof(raw_sha256) = 'text'
        AND length(raw_sha256) = 71
        AND substr(raw_sha256, 1, 7) = 'sha256:'
        AND substr(raw_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    etag CHECK (typeof(etag) = 'text')
)""",
    "CREATE INDEX revalidations_by_blob ON revalidations (raw_sha256)",
)
"""The statements that create the schema of version 1.

The table `blobs` keys each blob by its `raw_sha256`, with its size and its
`content_sha256`. `encodings` holds each pair of a blob and a content
encoding that it was served with, and `revalidations` the ETag that a later
run sends to revalidate a request's stored file, keyed by the request.
`partials` keys each partial file by its name in `tmp/`, with the request's
key, the head of the response that began it, and when it was made, in
microseconds since the Unix epoch, in UTC. Every digest is a digest string.
"""

SNAPSHOT_SCHEMA: tuple[str, ...] = (
    f"""CREATE TABLE record_sets (
    digest PRIMARY KEY CHECK (
        typeof(digest) = 'text'
        AND length(digest) = 71
        AND substr(digest, 1, 7) = 'sha256:'
        AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    name CHECK (
        typeof(name) = 'text'
        AND name NOT GLOB '*[^a-z0-9_.]*'
        AND substr(name, 1, 1) GLOB '[a-z]'
        AND instr(name, '.') BETWEEN 2 AND 33
        AND substr(name, instr(name, '.') + 1, 1) GLOB '[a-z]'
        AND instr(substr(name, instr(name, '.') + 1), '.') = 0
        AND length(name) - instr(name, '.') <= 64
    ),
    records CHECK (
        typeof(records) = 'integer' AND records BETWEEN 0 AND {MAX_INTEGER:d}
    ),
    root_sha256 CHECK (
        typeof(root_sha256) = 'text'
        AND length(root_sha256) = 71
        AND substr(root_sha256, 1, 7) = 'sha256:'
        AND substr(root_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    license_root_sha256 CHECK (
        typeof(license_root_sha256) = 'text'
        AND length(license_root_sha256) = 71
        AND substr(license_root_sha256, 1, 7) = 'sha256:'
        AND substr(license_root_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    schema_sha256 CHECK (
        typeof(schema_sha256) = 'text'
        AND length(schema_sha256) = 71
        AND substr(schema_sha256, 1, 7) = 'sha256:'
        AND substr(schema_sha256, 8) NOT GLOB '*[^0-9a-f]*'
    )
)""",
    """CREATE TABLE snapshots (
    snapshot_id PRIMARY KEY CHECK (
        typeof(snapshot_id) = 'text'
        AND length(snapshot_id) = 71
        AND substr(snapshot_id, 1, 7) = 'sha256:'
        AND substr(snapshot_id, 8) NOT GLOB '*[^0-9a-f]*'
    )
)""",
    """CREATE TABLE snapshot_record_sets (
    snapshot_id CHECK (
        typeof(snapshot_id) = 'text'
        AND length(snapshot_id) = 71
        AND substr(snapshot_id, 1, 7) = 'sha256:'
        AND substr(snapshot_id, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    digest CHECK (
        typeof(digest) = 'text'
        AND length(digest) = 71
        AND substr(digest, 1, 7) = 'sha256:'
        AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'
    ),
    PRIMARY KEY (snapshot_id, digest)
)""",
)
"""The statements that migrate the schema from version 1 to version 2.

The table `record_sets` keys each record set's table by its record-set
digest, with its name, its count of records from 0 to 2**53 - 1, its data
root, its license root, and its schema's hash. The name follows the grammar
of a record-set name: a source ID of 1 to 32 characters, a dot, and a short
name of 1 to 64, each of lowercase ASCII letters, digits, and `_`, and
starting with a letter. `snapshots` keys each snapshot by its ID, and
`snapshot_record_sets` holds each pair of a snapshot and the record-set
digest of one of its record sets. Every digest is a digest string.
"""

HISTORY: tuple[tuple[str, ...], ...] = (SCHEMA, SNAPSHOT_SCHEMA)
"""The schema's history: the first step creates version 1, and each later
step migrates the version before it to the next, the second adding the rows
of record sets and snapshots. The schema's version is the number of steps."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SqliteBuild:
    """What the SQLite that provsnap runs with offers the catalog.

    Attributes:
        version: The SQLite library's version, as three numbers.
        constants: The value of each `sqlite3` constant of `HARDENING` that
            this Python has, by its name.
    """

    version: tuple[int, int, int]
    constants: dict[str, int]

    @classmethod
    def linked(cls) -> Self:
        """Describe the SQLite that this Python's `sqlite3` module links.

        Returns:
            Its version, and the constants of the hardening that the module
            has.
        """
        constants: dict[str, int] = {}
        for name, _ in HARDENING:
            value = getattr(sqlite3, name, None)
            if isinstance(value, int):
                constants[name] = value
        return cls(version=sqlite3.sqlite_version_info, constants=constants)


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogSettings:
    """How a catalog is opened, which the store leaves at its defaults.

    Attributes:
        history: The schema's history, `HISTORY`; a test passes a longer one
            to migrate.
        sqlite: The SQLite that the catalog runs with; a test passes another
            to stand for an older one.
        factory: The class of the connection, `sqlite3.Connection` or a
            subclass of it, as `sqlite3.connect` takes it.
        progress_steps: The steps between two polls of the progress handler.
        close_grace: The longest that a close, or a cleanup after a failure,
            waits for a call that still holds the connection, in seconds: the
            default policy's grace for cleanups (ADR 0064).
    """

    history: tuple[tuple[str, ...], ...] = HISTORY
    sqlite: SqliteBuild = field(default_factory=SqliteBuild.linked)
    factory: type[sqlite3.Connection] = sqlite3.Connection
    progress_steps: int = PROGRESS_STEPS
    close_grace: float = POLICIES.default.numbers.close_grace


class _Transaction(Enum):
    # How a call's statements run: alone, in a read transaction that sees one
    # snapshot, or in a write transaction that takes the write lock first.
    NONE = auto()
    READ = auto()
    WRITE = auto()


class _Busy:
    # The answer of a call that met a busy catalog and rolled back.
    pass


_BUSY = _Busy()

# The low byte of an extended result code is its primary code.
_PRIMARY_MASK = 0xFF
_ERROR_NAME = re.compile(r"SQLITE_[A-Z0-9_]+", re.ASCII)
# Failures of the system below SQLite, as opposed to the file's content.
_SYSTEM_CODES = frozenset(
    {
        sqlite3.SQLITE_AUTH,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_NOLFS,
        sqlite3.SQLITE_NOMEM,
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_PROTOCOL,
        sqlite3.SQLITE_READONLY,
    }
)
_DEFECTS = (
    sqlite3.DataError,
    sqlite3.InterfaceError,
    sqlite3.NotSupportedError,
    sqlite3.ProgrammingError,
)
_JOURNAL_MODES = frozenset({"delete", "truncate", "persist", "memory", "wal", "off"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_PARTIAL_PREFIX = f"{TemporaryKind.PARTIAL.value}-"

_QUICK_CHECK = "PRAGMA quick_check"
_USER_VERSION = "PRAGMA user_version"
_SCHEMA_ROWS = "SELECT type, name, tbl_name, sql FROM sqlite_master"
_SELECT_BLOB = "SELECT raw_sha256, size, content_sha256 FROM blobs WHERE raw_sha256 = ?"
_SELECT_CONTENT = (
    "SELECT raw_sha256, size, content_sha256 FROM blobs WHERE content_sha256 = ?"
)
_INSERT_BLOB = (
    "INSERT INTO blobs (raw_sha256, size, content_sha256) VALUES (?, ?, ?)"
    " ON CONFLICT (raw_sha256) DO NOTHING"
)
_DELETE_BLOB = "DELETE FROM blobs WHERE raw_sha256 = ?"
_SELECT_ENCODINGS = "SELECT encoding FROM encodings WHERE raw_sha256 = ?"
_INSERT_ENCODING = (
    "INSERT INTO encodings (raw_sha256, encoding) VALUES (?, ?)"
    " ON CONFLICT (raw_sha256, encoding) DO NOTHING"
)
_DELETE_ENCODINGS = "DELETE FROM encodings WHERE raw_sha256 = ?"
_SELECT_PARTIALS = (
    "SELECT name, request_key, length, etag, last_modified, final_url_key, created"
    " FROM partials WHERE request_key = ?"
)
_PUT_PARTIAL = (
    "INSERT INTO partials"
    " (name, request_key, length, etag, last_modified, final_url_key, created)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT (name) DO UPDATE SET request_key = excluded.request_key,"
    " length = excluded.length, etag = excluded.etag,"
    " last_modified = excluded.last_modified,"
    " final_url_key = excluded.final_url_key, created = excluded.created"
)
_DELETE_PARTIAL = "DELETE FROM partials WHERE name = ?"
_SELECT_REVALIDATION = (
    "SELECT request_key, raw_sha256, etag FROM revalidations WHERE request_key = ?"
)
_PUT_REVALIDATION = (
    "INSERT INTO revalidations (request_key, raw_sha256, etag) VALUES (?, ?, ?)"
    " ON CONFLICT (request_key) DO UPDATE SET raw_sha256 = excluded.raw_sha256,"
    " etag = excluded.etag"
)
_DELETE_REVALIDATIONS = "DELETE FROM revalidations WHERE raw_sha256 = ?"
_SELECT_RECORD_SET = (
    "SELECT digest, name, records, root_sha256, license_root_sha256, schema_sha256"
    " FROM record_sets WHERE digest = ?"
)
_INSERT_RECORD_SET = (
    "INSERT INTO record_sets"
    " (digest, name, records, root_sha256, license_root_sha256, schema_sha256)"
    " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (digest) DO NOTHING"
)
_DELETE_RECORD_SET = "DELETE FROM record_sets WHERE digest = ?"
_SELECT_SNAPSHOT = "SELECT snapshot_id FROM snapshots WHERE snapshot_id = ?"
_SELECT_SNAPSHOT_RECORD_SETS = (
    "SELECT digest FROM snapshot_record_sets WHERE snapshot_id = ?"
)
_INSERT_SNAPSHOT = (
    "INSERT INTO snapshots (snapshot_id) VALUES (?)"
    " ON CONFLICT (snapshot_id) DO NOTHING"
)
_INSERT_SNAPSHOT_RECORD_SET = (
    "INSERT INTO snapshot_record_sets (snapshot_id, digest) VALUES (?, ?)"
    " ON CONFLICT (snapshot_id, digest) DO NOTHING"
)
_DELETE_SNAPSHOT = "DELETE FROM snapshots WHERE snapshot_id = ?"
_DELETE_SNAPSHOT_RECORD_SETS = "DELETE FROM snapshot_record_sets WHERE snapshot_id = ?"


@dataclass(frozen=True, slots=True)
class _Place:
    # Where a catalog's file lies: below the root's descriptor for the seam,
    # and below the root's location for SQLite's own open by path.
    root: StoreRoot
    location: Path
    parent: int
    path: PurePosixPath

    @property
    def file(self) -> Path:
        return self.location.joinpath(*self.path.parts)


@dataclass(eq=False)
class _Kept:
    # The descriptors that checked opens keep of one catalog file, and how
    # many open catalogs of that file use them.
    handles: list[tuple[StoreRoot, int, PurePosixPath]]
    users: int = 0


class _CheckedFiles:
    # The descriptors of catalog files that checked opens keep, process-wide,
    # by the file's device and inode. Closing any descriptor of a file drops
    # every POSIX lock that the process holds on it, SQLite's included, so a
    # descriptor of a catalog file is closed only once no catalog of that
    # file in the process has a connection. A second open of a file uses the
    # descriptor that the first kept; one that opened its own in a race
    # hands it over, to be closed with the rest. The last user closes them
    # while it holds the lock, before the entry goes, so that no open of the
    # file can take SQLite's lock meanwhile and then lose it to a late close.

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._files: dict[tuple[int, int], _Kept] = {}
        self._stranded: list[int] = []

    def join(self, identity: tuple[int, int]) -> tuple[StoreRoot, int] | None:
        # Use the descriptor that the file's entry keeps, when it has one.
        with self._guard:
            kept = self._files.get(identity)
            if kept is None:
                return None
            kept.users += 1
            root, handle, _ = kept.handles[0]
            return root, handle

    def hand_over(
        self,
        identity: tuple[int, int],
        root: StoreRoot,
        handle: int,
        path: PurePosixPath,
    ) -> None:
        # Give the entry a descriptor of its file, and use it.
        with self._guard:
            kept = self._files.setdefault(identity, _Kept([]))
            kept.handles.append((root, handle, path))
            kept.users += 1

    def strand(self, handle: int) -> None:
        # Keep, never to close, a descriptor whose file could not be named,
        # as when `fstat` failed on it. It may be of a file that another
        # catalog of the process has open; an open descriptor is safe there,
        # and a close is not.
        with self._guard:
            self._stranded.append(handle)

    def leave(self, identity: tuple[int, int]) -> None:
        # Stop using the file's entry; the last user closes its descriptors.
        failure: StoreError | None = None
        with self._guard:
            kept = self._files[identity]
            kept.users -= 1
            if kept.users > 0:
                return
            for root, handle, path in kept.handles:
                try:
                    root.close_handle(handle, path)
                except StoreError as error:
                    failure = failure or error
            del self._files[identity]
        if failure is not None:
            raise failure


_CHECKED = _CheckedFiles()


class _Interrupter:
    # The progress handler. It is armed in the worker thread of each call,
    # with the class of the backend's cancellation, and ends the statement
    # that runs once the call's task has been canceled, keeping the
    # cancellation for the call to raise.

    def __init__(self) -> None:
        self._kind: type[BaseException] | None = None
        self._caught: BaseException | None = None

    def arm(self, kind: type[BaseException]) -> None:
        self._kind = kind
        self._caught = None

    def disarm(self) -> BaseException | None:
        caught = self._caught
        self._kind = None
        self._caught = None
        return caught

    def __call__(self) -> int:
        kind = self._kind
        if kind is None:
            return 0
        try:
            from_thread.check_cancelled()
        except kind as cancellation:
            self._caught = cancellation
            return 1
        return 0


@dataclass(slots=True)
class _Session:
    # A catalog's connection and what serves it.
    connection: sqlite3.Connection | None
    identity: tuple[int, int]
    interrupter: _Interrupter
    limiter: anyio.CapacityLimiter
    grace: float


class _MissingError(Exception):
    # The catalog's file is missing where its open must create nothing. It
    # never leaves this module.
    pass


class SqliteCatalog:
    """The catalog over SQLite, through one connection (ADR 0037, ADR 0074).

    `open` opens `catalog.sqlite`, `open_existing` opens it only when it
    exists, and `build` makes a rebuild's new catalog. Each implements the
    `Catalog` and `SnapshotCatalog` ports, and is closed with `close`, or as
    an async context manager. A rebuild's new catalog also takes the
    rebuild's rows, and ends with `finish` or `discard`.
    """

    def __init__(
        self,
        place: _Place,
        session: _Session,
        clock: Clock,
        *,
        rebuilt: bool,
    ) -> None:
        """Use a connection that `open` or `build` checked and settled.

        Args:
            place: Where the catalog's file lies.
            session: Its connection, its identity, its progress handler, and
                its limiter.
            clock: The clock through which a busy call waits.
            rebuilt: Whether it is a rebuild's new catalog.
        """
        self._place = place
        self._session = session
        self._clock = clock
        self._rebuilt = rebuilt
        self._ended = False

    @classmethod
    async def open(
        cls,
        root: StoreRoot,
        location: Path,
        *,
        clock: Clock,
        settings: CatalogSettings | None = None,
    ) -> Self:
        """Open the store's catalog, creating it empty when it is missing.

        Args:
            root: The store's open root.
            location: The root's absolute path, as `root` was opened with it,
                through which SQLite opens the file.
            clock: The clock through which a busy call waits.
            settings: How to open it, or `None` for the defaults.

        Returns:
            The open catalog.

        Raises:
            InternalError: If `location` is not an absolute path, or the
                settings are malformed.
            CatalogUnusableError: If SQLite is below the floor or lacks a
                protection, or the catalog fails its integrity check, has a
                schema other than its version's or a newer version, or does
                not run in WAL mode.
            StoreUnusableError: If `catalog.sqlite` is a link or not a
                regular file, fails the checks of a private store, cannot be
                created or opened, or changed between its check and its
                connection.
            StoreLockedError: If the catalog stays busy past its bound.
            NoSpaceError: If the disk has no room for it.
            IoFailedError: If any other system call fails.
        """
        settings = _settings(settings, location)
        constants = _protections(settings.sqlite)
        place = _Place(root, location, root.handle, CATALOG)
        limiter = anyio.CapacityLimiter(1)
        return await cls._open_place(
            place, clock, settings, constants, limiter, rebuilt=False
        )

    @classmethod
    async def open_existing(
        cls,
        root: StoreRoot,
        location: Path,
        *,
        clock: Clock,
        settings: CatalogSettings | None = None,
        read_only_fallback: bool = False,
    ) -> Self | None:
        """Open the store's catalog when it exists, and create nothing.

        A store opened for reading opens its catalog this way. An existing
        catalog is opened as `open` opens it, an older version migrated
        included, and a missing one is not created. When `read_only_fallback`
        is true and the writable open fails because the catalog or its
        directory is read-only, provsnap falls back to an immutable read-only
        connection with full hardening, integrity, and schema checks.

        Args:
            root: The store's open root.
            location: The root's absolute path, as `root` was opened with it,
                through which SQLite opens the file.
            clock: The clock through which a busy call waits.
            settings: How to open it, or `None` for the defaults.
            read_only_fallback: Whether to retry with a read-only immutable
                SQLite URI when opening on a read-only store fails.

        Returns:
            The open catalog, or `None` when `catalog.sqlite` is missing.

        Raises:
            InternalError: If `location` is not an absolute path, or the
                settings are malformed.
            CatalogUnusableError: As `open` raises it.
            StoreUnusableError: If `catalog.sqlite` is a link or not a
                regular file, fails the checks of a private store, cannot be
                opened, or changed between its check and its connection.
            StoreLockedError: If the catalog stays busy past its bound.
            NoSpaceError: If the disk has no room for its migration.
            IoFailedError: If any other system call fails.
        """
        settings = _settings(settings, location)
        constants = _protections(settings.sqlite)
        place = _Place(root, location, root.handle, CATALOG)
        limiter = anyio.CapacityLimiter(1)
        try:
            return await cls._open_place(
                place, clock, settings, constants, limiter, rebuilt=False, create=False
            )
        except _MissingError:
            return None
        except StoreError as error:
            if not (read_only_fallback and _is_read_only_open_error(error)):
                raise
            return await cls._open_place(
                place,
                clock,
                settings,
                constants,
                limiter,
                rebuilt=False,
                create=False,
                read_only=True,
            )

    @classmethod
    async def build(
        cls,
        root: StoreRoot,
        location: Path,
        *,
        clock: Clock,
        source: RandomSource,
        settings: CatalogSettings | None = None,
    ) -> Self:
        """Make a rebuild's new catalog, empty, under a name drawn in `tmp/`.

        The file is created exclusively, with the catalog's mode for the
        store's kind, since it becomes the catalog, and opened by the steps
        of `open`. A name that exists, a link included, is drawn again, up to
        `NAME_DRAWS` draws. When the build fails, it removes the file.

        Args:
            root: The store's open root, which the rebuild holds exclusively.
            location: The root's absolute path, as `root` was opened with it.
            clock: The clock through which a busy call waits.
            source: The source of the name's random bits.
            settings: How to open it, or `None` for the defaults.

        Returns:
            The new catalog.

        Raises:
            InternalError: If `location` is not an absolute path, or the
                settings are malformed.
            CatalogUnusableError: If SQLite is below the floor or lacks a
                protection, or the new file fails a check of `open`.
            StoreUnusableError: If no name can be drawn, `tmp/` cannot be
                used, or the new file changed between its check and its
                connection.
            StoreLockedError: If the new catalog stays busy past its bound.
            NoSpaceError: If the disk has no room for it.
            IoFailedError: If any other system call fails.
        """
        settings = _settings(settings, location)
        constants = _protections(settings.sqlite)
        limiter = anyio.CapacityLimiter(1)

        def make() -> _Place:
            opened = root.directory(TMP, create=True)
            if opened is None:
                msg = "a walk that creates its directories found one missing"
                raise InternalError(msg)
            try:
                path = _draw(root, opened.handle, source)
            except BaseException:
                with suppress(StoreError):
                    root.close_handle(opened.handle, TMP)
                raise
            return _Place(root, location, opened.handle, path)

        place = await to_thread.run_sync(make, limiter=limiter)
        try:
            return await cls._open_place(
                place, clock, settings, constants, limiter, rebuilt=True
            )
        except BaseException:
            # A cleanup, shielded and bounded like every other (ADR 0009).
            with anyio.move_on_after(settings.close_grace, shield=True):
                await to_thread.run_sync(lambda: _remove(place), limiter=limiter)
            raise

    @classmethod
    async def _open_place(  # noqa: PLR0913 - the parts of one open, which its callers build
        cls,
        place: _Place,
        clock: Clock,
        settings: CatalogSettings,
        constants: dict[str, int],
        limiter: anyio.CapacityLimiter,
        *,
        rebuilt: bool,
        create: bool = True,
        read_only: bool = False,
    ) -> Self:
        interrupter = _Interrupter()
        connection, identity = await to_thread.run_sync(
            lambda: _checked_connection(
                place,
                settings,
                constants,
                interrupter,
                create=create,
                read_only=read_only,
            ),
            limiter=limiter,
        )
        session = _Session(
            connection, identity, interrupter, limiter, settings.close_grace
        )
        catalog = cls(place, session, clock, rebuilt=rebuilt)
        try:
            await catalog._settle(settings.history, read_only=read_only)
        except BaseException:
            with anyio.move_on_after(settings.close_grace, shield=True):
                await to_thread.run_sync(catalog._disconnect, limiter=limiter)
            raise
        return catalog

    @property
    def path(self) -> PurePosixPath:
        """The catalog's file below the root: `catalog.sqlite`, or in `tmp/`."""
        return self._place.path

    async def __aenter__(self) -> Self:
        """Use the catalog in a block that closes it.

        Returns:
            The catalog.
        """
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the catalog, as `close` does.

        Args:
            kind: The class of the error that ends the block, if any.
            error: The error, if any.
            traceback: Its traceback, if any.
        """
        await self.close()

    async def close(self) -> None:
        """Close the catalog's connection; a later call is misuse.

        The close is a cleanup, shielded so that a canceled caller still
        closes the catalog, and bounded by the default policy's grace for
        cleanups (ADR 0009): it waits that long, and no longer, for a call
        that still holds the connection. A rebuild's new catalog that was not
        finished is discarded, as `discard` does. Closing again does nothing,
        and a close that the bound cut short may be made again.

        Raises:
            StoreLockedError: If a call still held the connection when the
                bound passed, so the catalog is still open.
            IoFailedError: If SQLite or the system fails to close it.
        """
        if self._rebuilt:
            await self.discard()
            return
        await self._bounded(self._disconnect)
        if self._session.connection is not None:
            raise self._still_in_use()

    async def finish(self) -> None:
        """Close a rebuild's new catalog whole, and make it durable.

        The write-ahead log is merged into the file first, so that closing
        the connection leaves no row in a side file, and the file is then
        checked, through the seam, to be the one that was built, and synced.
        The rebuild then moves it into place.

        Raises:
            InternalError: If the catalog is not a rebuild's new catalog, or
                is closed.
            StoreUnusableError: If the file was removed or replaced since it
                was built.
            StoreLockedError: If the catalog stays busy past its bound.
            NoSpaceError: If the disk has no room to sync it.
            IoFailedError: If any other system call fails.
        """
        if not self._rebuilt:
            msg = "only a rebuild's new catalog is finished"
            raise InternalError(msg)
        await self._call(_checkpoint, _Transaction.NONE)
        await to_thread.run_sync(self._finish_now, limiter=self._session.limiter)

    async def discard(self) -> None:
        """Close a rebuild's new catalog, and remove it with its side files.

        The discard is a cleanup, shielded and bounded as `close` is.
        Discarding again, or after `finish`, does nothing.

        Raises:
            InternalError: If the catalog is not a rebuild's new catalog.
            StoreLockedError: If a call still held the connection when the
                bound passed, so nothing was removed.
        """
        if not self._rebuilt:
            msg = "only a rebuild's new catalog is discarded"
            raise InternalError(msg)
        await self._bounded(self._discard_now)
        if not self._ended:
            raise self._still_in_use()

    # The port.

    async def blob(self, raw_sha256: str) -> BlobRecord | None:
        """Read a blob's row by its raw digest.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            The row, or `None` when there is none or it is damaged.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
        """
        _check_digest(raw_sha256, "a blob's raw_sha256")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_BLOB, raw_sha256),
            _Transaction.NONE,
        )
        return _blob_of(rows[0]) if rows else None

    async def blobs_with_content(self, content_sha256: str) -> tuple[BlobRecord, ...]:
        """Read the rows of every blob whose content has one digest.

        Args:
            content_sha256: The digest string of the content.

        Returns:
            The rows that are not damaged, sorted by `raw_sha256`.

        Raises:
            InternalError: If `content_sha256` is not a digest string.
        """
        _check_digest(content_sha256, "a blob's content_sha256")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_CONTENT, content_sha256),
            _Transaction.NONE,
        )
        blobs = (_blob_of(row) for row in rows)
        found = [blob for blob in blobs if blob is not None]
        return tuple(sorted(found, key=lambda blob: blob.raw_sha256))

    async def encodings(self, raw_sha256: str) -> frozenset[ContentEncoding]:
        """Read the content encodings that a blob was served with.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            Each encoding recorded for the blob, none when it has none; a
            damaged pair is ignored.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
        """
        _check_digest(raw_sha256, "a blob's raw_sha256")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_ENCODINGS, raw_sha256),
            _Transaction.NONE,
        )
        known = {encoding.value: encoding for encoding in ContentEncoding}
        return frozenset(
            known[value]
            for (value,) in rows
            if isinstance(value, str) and value in known
        )

    async def add_blob(
        self,
        blob: BlobRecord,
        encoding: ContentEncoding,
        *,
        revalidation: RevalidationRow | None = None,
        partial: str | None = None,
    ) -> None:
        """Record a blob whose file is in place, in one transaction.

        The blob's row is added unless it exists. An existing row equal to
        the record is left as it is, so that two promotions of one digest
        keep one row. A row whose size or content digest differs from the
        record, or that is damaged, is replaced: the record's facts come from
        the bytes just verified, and the catalog is never trusted over the
        files (ADR 0037). The blob's encodings and revalidation rows
        stay. The encoding is recorded for the blob. A revalidation row, when
        one is given, must name the same blob, and replaces any older row of
        its request key; the partial's row, when its name is given, is
        deleted.

        Args:
            blob: The blob's record.
            encoding: The content encoding that the blob was served with.
            revalidation: The row that lets a later run revalidate the file,
                or `None`.
            partial: The name of the partial file that became the blob, or
                `None`.

        Raises:
            InternalError: If an argument is malformed, the revalidation row
                names another blob, or the catalog refuses a row that breaks
                a rule of its table.
        """
        _check_added(blob, encoding, revalidation, partial)

        def write(connection: sqlite3.Connection) -> None:
            key = blob.raw_sha256
            found = _rows(connection, _SELECT_BLOB, key)
            if found and _blob_of(found[0]) != blob:
                connection.execute(_DELETE_BLOB, (key,))
            connection.execute(_INSERT_BLOB, (key, blob.size, blob.content_sha256))
            connection.execute(_INSERT_ENCODING, (key, encoding.value))
            if revalidation is not None:
                connection.execute(
                    _PUT_REVALIDATION,
                    (revalidation.request_key, key, revalidation.etag),
                )
            if partial is not None:
                connection.execute(_DELETE_PARTIAL, (partial,))

        await self._call(write, _Transaction.WRITE)

    async def remove_blob(self, raw_sha256: str) -> None:
        """Delete a blob's row, its encodings, and its revalidation rows, at once.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
        """
        _check_digest(raw_sha256, "a blob's raw_sha256")

        def write(connection: sqlite3.Connection) -> None:
            for statement in (_DELETE_BLOB, _DELETE_ENCODINGS, _DELETE_REVALIDATIONS):
                connection.execute(statement, (raw_sha256,))

        await self._call(write, _Transaction.WRITE)

    async def partials(self, request_key: str) -> tuple[PartialRow, ...]:
        """Read the rows of every partial file of one request.

        Args:
            request_key: The digest string of the request URL's canonical text.

        Returns:
            The rows that are not damaged, sorted by name.

        Raises:
            InternalError: If `request_key` is not a digest string.
        """
        _check_digest(request_key, "a request key")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_PARTIALS, request_key),
            _Transaction.NONE,
        )
        partials = (_partial_of(row) for row in rows)
        found = [partial for partial in partials if partial is not None]
        return tuple(sorted(found, key=lambda partial: partial.name))

    async def put_partial(self, row: PartialRow) -> None:
        """Write a partial's row, replacing any row of its name.

        Args:
            row: The row.

        Raises:
            InternalError: If `row` is not a `PartialRow`, or its name is not
                a partial file's.
        """
        if type(row) is not PartialRow:
            msg = "a partial's row is a PartialRow"
            raise InternalError(msg)
        _check_partial_name(row.name)
        values = (
            row.name,
            row.request_key,
            row.length,
            row.etag,
            row.last_modified,
            row.final_url_key,
            (row.created - _EPOCH) // _MICROSECOND,
        )
        await self._call(
            lambda connection: connection.execute(_PUT_PARTIAL, values),
            _Transaction.WRITE,
        )

    async def remove_partial(self, name: str) -> None:
        """Delete a partial's row, when it has one.

        Args:
            name: The partial file's name in `tmp/`.

        Raises:
            InternalError: If `name` is not a partial file's.
        """
        _check_partial_name(name)
        await self._call(
            lambda connection: connection.execute(_DELETE_PARTIAL, (name,)),
            _Transaction.WRITE,
        )

    async def revalidation(self, request_key: str) -> RevalidationRow | None:
        """Read the revalidation row of one request.

        Args:
            request_key: The digest string of the request URL's canonical text.

        Returns:
            The row, or `None` when there is none or it is damaged.

        Raises:
            InternalError: If `request_key` is not a digest string.
        """
        _check_digest(request_key, "a request key")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_REVALIDATION, request_key),
            _Transaction.NONE,
        )
        return _revalidation_of(rows[0]) if rows else None

    async def drop_revalidations(self, raw_sha256: str) -> None:
        """Delete every revalidation row of a blob, as when a read of it failed.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Raises:
            InternalError: If `raw_sha256` is not a digest string.
        """
        _check_digest(raw_sha256, "a blob's raw_sha256")
        await self._call(
            lambda connection: connection.execute(_DELETE_REVALIDATIONS, (raw_sha256,)),
            _Transaction.WRITE,
        )

    async def add_rebuilt_blobs(self, blobs: Sequence[BlobRecord]) -> None:
        """Write the blob rows of a rebuild into its new catalog, in one transaction.

        A rebuild restores the blob rows alone, and no encoding, revalidation,
        or partial row (ADR 0080). A row whose key exists is left as it is.

        Args:
            blobs: The record of each blob whose file passed its check.

        Raises:
            InternalError: If the catalog is not a rebuild's new catalog, or a
                record is not a `BlobRecord`.
        """
        if not self._rebuilt:
            msg = "only a rebuild's new catalog takes a rebuild's blob rows"
            raise InternalError(msg)
        records = tuple(blobs)
        if any(type(blob) is not BlobRecord for blob in records):
            msg = "a rebuild's blob rows are BlobRecords"
            raise InternalError(msg)
        rows = [(blob.raw_sha256, blob.size, blob.content_sha256) for blob in records]
        await self._call(
            lambda connection: connection.executemany(_INSERT_BLOB, rows),
            _Transaction.WRITE,
        )

    # The rows of version 2: the `SnapshotCatalog` port.

    async def record_set(self, digest: str) -> TableRecord | None:
        """Read a record set's row by its record-set digest.

        Args:
            digest: The record-set digest, a digest string.

        Returns:
            The row, or `None` when there is none or it is damaged.

        Raises:
            InternalError: If `digest` is not a digest string.
        """
        _check_digest(digest, "a record set's digest")
        rows = await self._call(
            lambda connection: _rows(connection, _SELECT_RECORD_SET, digest),
            _Transaction.NONE,
        )
        return _record_set_of(rows[0]) if rows else None

    async def add_record_set(self, table: TableRecord) -> None:
        """Record a record set whose table is in place, in one transaction.

        The row is added unless one has the digest. An existing row that
        agrees with the record but for its name is left as it is, so that
        two record sets that share a table keep the name that the table was
        first written with. A row that is damaged, or whose count of records
        differs from the record's, is replaced: the record comes from a
        table that was just verified, and the catalog is never trusted over
        the files (ADR 0037).

        Args:
            table: The table's record, as the table store returned it.

        Raises:
            InternalError: If `table` is not a `TableRecord`, or its digest is
                not the record-set digest of its three digests.
        """
        _check_table(table)
        values = _record_set_values(table)

        def write(connection: sqlite3.Connection) -> None:
            found = _rows(connection, _SELECT_RECORD_SET, table.digest)
            if found and not _agrees(_record_set_of(found[0]), table):
                connection.execute(_DELETE_RECORD_SET, (table.digest,))
            connection.execute(_INSERT_RECORD_SET, values)

        await self._call(write, _Transaction.WRITE)

    async def snapshot(self, snapshot_id: str) -> SnapshotRow | None:
        """Read a snapshot's rows by its snapshot ID, in one read transaction.

        Args:
            snapshot_id: The snapshot ID, a digest string.

        Returns:
            The snapshot's row with the digests of its record sets, or `None`
            when it has no row or one of its rows is damaged.

        Raises:
            InternalError: If `snapshot_id` is not a digest string.
        """
        _check_digest(snapshot_id, "a snapshot ID")
        return await self._call(
            lambda connection: _read_snapshot(connection, snapshot_id),
            _Transaction.READ,
        )

    async def add_snapshot(self, snapshot: SnapshotRow) -> None:
        """Record a snapshot whose `snapshot.lock` is in place, in one transaction.

        The snapshot's row and a row for each of its record sets are added
        unless the snapshot has rows that equal them. Rows that are damaged,
        or that name other record sets, are replaced, since the row given
        comes from a `snapshot.lock` that the strict reader just accepted.

        Args:
            snapshot: The snapshot's row.

        Raises:
            InternalError: If `snapshot` is not a `SnapshotRow`.
        """
        _check_snapshot(snapshot)
        key = snapshot.snapshot_id
        pairs = [(key, digest) for digest in sorted(snapshot.record_sets)]

        def write(connection: sqlite3.Connection) -> None:
            if _read_snapshot(connection, key) == snapshot:
                return
            connection.execute(_DELETE_SNAPSHOT_RECORD_SETS, (key,))
            connection.execute(_DELETE_SNAPSHOT, (key,))
            connection.execute(_INSERT_SNAPSHOT, (key,))
            connection.executemany(_INSERT_SNAPSHOT_RECORD_SET, pairs)

        await self._call(write, _Transaction.WRITE)

    async def add_rebuilt_record_sets(self, tables: Sequence[TableRecord]) -> None:
        """Write the record-set rows of a rebuild into its new catalog, at once.

        A row whose key exists is left as it is.

        Args:
            tables: The record of each table that verified against the
                digest it is stored under.

        Raises:
            InternalError: If the catalog is not a rebuild's new catalog, or a
                record is not a `TableRecord` whose digest is the record-set
                digest of its three digests.
        """
        if not self._rebuilt:
            msg = "only a rebuild's new catalog takes a rebuild's record-set rows"
            raise InternalError(msg)
        records = tuple(tables)
        for table in records:
            _check_table(table)
        rows = [_record_set_values(table) for table in records]
        await self._call(
            lambda connection: connection.executemany(_INSERT_RECORD_SET, rows),
            _Transaction.WRITE,
        )

    async def add_rebuilt_snapshots(self, snapshots: Sequence[SnapshotRow]) -> None:
        """Write the snapshot rows of a rebuild into its new catalog, at once.

        A row whose key exists is left as it is.

        Args:
            snapshots: The row of each snapshot whose `snapshot.lock` the
                lock reader accepted.

        Raises:
            InternalError: If the catalog is not a rebuild's new catalog, or a
                row is not a `SnapshotRow`.
        """
        if not self._rebuilt:
            msg = "only a rebuild's new catalog takes a rebuild's snapshot rows"
            raise InternalError(msg)
        rows = tuple(snapshots)
        for snapshot in rows:
            _check_snapshot(snapshot)
        keys = [(snapshot.snapshot_id,) for snapshot in rows]
        pairs = [
            (snapshot.snapshot_id, digest)
            for snapshot in rows
            for digest in sorted(snapshot.record_sets)
        ]

        def write(connection: sqlite3.Connection) -> None:
            connection.executemany(_INSERT_SNAPSHOT, keys)
            connection.executemany(_INSERT_SNAPSHOT_RECORD_SET, pairs)

        await self._call(write, _Transaction.WRITE)

    async def _bounded(self, work: Callable[[], None]) -> None:
        # A cleanup in a worker thread behind the limiter. The bound reaches
        # only the wait for the limiter, since a worker-thread call that has
        # begun runs to its end, and every call is short or polls.
        with anyio.move_on_after(self._session.grace, shield=True):
            await to_thread.run_sync(work, limiter=self._session.limiter)

    def _still_in_use(self) -> StoreLockedError:
        msg = (
            f"{describe(self._place.path)} could not be closed: a call still held"
            f" its connection after {self._session.grace:g} seconds"
        )
        return StoreLockedError(msg)

    # Calls.

    async def _call[T](
        self,
        work: Callable[[sqlite3.Connection], T | _Busy],
        transaction: _Transaction,
    ) -> T:
        # One call: run in a worker thread behind the limiter, and run again
        # after a wait through the clock while the catalog is busy.
        began: float | None = None
        attempt = partial(
            self._attempt, work, transaction, anyio.get_cancelled_exc_class()
        )
        while True:
            outcome = await to_thread.run_sync(attempt, limiter=self._session.limiter)
            if not isinstance(outcome, _Busy):
                return outcome
            now = self._clock.monotonic()
            if began is None:
                began = now
            elif now - began >= BUSY_BOUND:
                msg = (
                    f"{describe(self._place.path)} stayed busy for {BUSY_BOUND:g}"
                    " seconds, held by another connection"
                )
                raise StoreLockedError(msg)
            await self._clock.wait_until(now + BUSY_RETRY)

    def _attempt[T](
        self,
        work: Callable[[sqlite3.Connection], T | _Busy],
        transaction: _Transaction,
        canceled: type[BaseException],
    ) -> T | _Busy:
        # Runs in a worker thread, holding the limiter. A statement that
        # fails rolls the whole transaction back in this same call, so that
        # no transaction outlives a call.
        connection = self._session.connection
        if connection is None:
            msg = "the catalog is closed"
            raise InternalError(msg)
        path = self._place.path
        interrupter = self._session.interrupter
        interrupter.arm(canceled)
        try:
            outcome = _transact(connection, work, transaction)
        except sqlite3.Error as error:
            failed = error
        except BaseException:
            interrupter.disarm()
            with suppress(sqlite3.Error):
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            raise
        else:
            interrupter.disarm()
            if isinstance(outcome, _Busy):
                _roll_back(connection, path)
            return outcome
        # Outside the handler, so that no SQLite exception is chained to what
        # is raised.
        caught = interrupter.disarm()
        _roll_back(connection, path)
        if caught is not None:
            raise caught
        if _is_busy(failed):
            return _BUSY
        raise _store_error(failed, path)

    # The open's steps 5 to 7.

    async def _settle(
        self, history: tuple[tuple[str, ...], ...], *, read_only: bool = False
    ) -> None:
        path = self._place.path
        verdict = await self._call(_quick_check, _Transaction.NONE)
        if not verdict:
            msg = f"{describe(path)} fails its integrity check (quick_check)"
            raise CatalogUnusableError(msg)
        current = len(history)
        if read_only:
            version = await self._call(
                lambda connection: _inspect(connection, path, history),
                _Transaction.READ,
            )
            if version != current:
                msg = (
                    f"{describe(path)} is of version {version} and cannot be"
                    " migrated on a read-only store"
                )
                raise CatalogUnusableError(msg)
            return
        # Each round either creates the schema, migrates one step, or finds
        # the current version, unless another opener did the work first; a
        # version that keeps changing beyond that is not a catalog to trust.
        for _ in range(current + 1):
            version = await self._call(
                lambda connection: _inspect(connection, path, history),
                _Transaction.READ,
            )
            if version == current:
                break
            if version == 0:
                await self._call(partial(_create, history=history), _Transaction.WRITE)
            else:
                await self._call(
                    partial(_migrate, history=history, version=version),
                    _Transaction.WRITE,
                )
        else:
            msg = f"{describe(path)} changed its version while it was opened"
            raise CatalogUnusableError(msg)
        mode = await self._call(_wal, _Transaction.NONE)
        if mode != "wal":
            shown = f"{mode!r}" if mode in _JOURNAL_MODES else "another mode"
            msg = f"{describe(path)} does not run in WAL mode: SQLite answered {shown}"
            raise CatalogUnusableError(msg)
        await self._call(_synchronous, _Transaction.NONE)

    # Ends, each run in a worker thread behind the limiter.

    def _disconnect(self) -> None:
        # The connection closes first, then the checked descriptor that it
        # used, which is closed only if no other catalog of the file in the
        # process still has a connection.
        connection = self._session.connection
        self._session.connection = None
        if connection is None:
            return
        failed: sqlite3.Error | None = None
        try:
            try:
                connection.close()
            except sqlite3.Error as error:
                failed = error
        finally:
            _CHECKED.leave(self._session.identity)
        if failed is not None:
            raise _store_error(failed, self._place.path)

    def _finish_now(self) -> None:
        place = self._place
        root, path = place.root, place.path
        self._disconnect()
        handle = root.open_file(place.parent, path, write=True, owned=True)
        if handle is None:
            msg = f"{describe(path)} was removed after it was built"
            raise StoreUnusableError(msg)
        try:
            status = root.status(handle, path)
            same = (status.device, status.inode) == self._session.identity
            if same:
                root.sync(handle, path)
        except BaseException:
            with suppress(OSError):
                root.disk.close(handle)
            raise
        root.close_handle(handle, path)
        if not same:
            msg = f"{describe(path)} was replaced after it was built"
            raise StoreUnusableError(msg)
        self._end()

    def _discard_now(self) -> None:
        if self._ended:
            return
        try:
            self._disconnect()
        finally:
            _remove(self._place)
            self._ended = True

    def _end(self) -> None:
        self._ended = True
        self._place.root.close_handle(self._place.parent, TMP)


def _settings(settings: CatalogSettings | None, location: Path) -> CatalogSettings:
    if not isinstance(location, Path) or not location.is_absolute():
        msg = "the store's location must be an absolute path"
        raise InternalError(msg)
    if settings is None:
        return CatalogSettings()
    if type(settings) is not CatalogSettings:
        msg = "a catalog's settings are CatalogSettings"
        raise InternalError(msg)
    history = settings.history
    if (
        type(history) is not tuple
        or not history
        or any(
            type(step) is not tuple or any(type(text) is not str for text in step)
            for step in history
        )
    ):
        msg = "a schema's history is a tuple of one step or more, each a tuple of text"
        raise InternalError(msg)
    steps = settings.progress_steps
    if type(steps) is not int or steps < 1:
        msg = "the progress handler runs every whole number of steps, from 1"
        raise InternalError(msg)
    grace = settings.close_grace
    if type(grace) not in {int, float} or not math.isfinite(grace) or grace <= 0:
        msg = "a catalog's close_grace must be a positive, finite number of seconds"
        raise InternalError(msg)
    return settings


def _protections(build: SqliteBuild) -> dict[str, int]:
    # The floor, and each setting's constant, checked before the disk is
    # touched.
    if tuple(build.version) < SQLITE_FLOOR:
        floor = ".".join(str(part) for part in SQLITE_FLOOR)
        found = ".".join(str(part) for part in build.version)
        msg = (
            f"the catalog needs SQLite {floor} or later, and provsnap runs with"
            f" SQLite {found}"
        )
        raise CatalogUnusableError(msg)
    constants: dict[str, int] = {}
    for name, _ in HARDENING:
        value = build.constants.get(name)
        if not isinstance(value, int):
            msg = (
                f"the catalog needs SQLite's protection {name}, which this Python's"
                " sqlite3 module lacks"
            )
            raise CatalogUnusableError(msg)
        constants[name] = value
    return constants


def _draw(root: StoreRoot, parent: int, source: RandomSource) -> PurePosixPath:
    # A name that exists, as a file, a link, or anything else, is drawn again.
    for _ in range(NAME_DRAWS):
        path = temporary_path(temporary_name(TemporaryKind.CATALOG, source))
        handle = root.create_file(parent, path, root.access.common_mode)
        if handle is not None:
            try:
                root.close_handle(handle, path)
            except StoreError:
                with suppress(StoreError):
                    root.remove(parent, path)
                raise
            return path
    msg = (
        f"each of {NAME_DRAWS} names drawn for a rebuild's new catalog exists in"
        f" {describe(TMP)}, so the source of random names is broken"
    )
    raise StoreUnusableError(msg)


def _remove(place: _Place) -> None:
    # The cleanup of a rebuild's new catalog: its file, any side file that
    # SQLite left, and its directory's descriptor.
    root, path = place.root, place.path
    try:
        for entry in (path, *catalog_side_files(path), catalog_journal(path)):
            with suppress(StoreError):
                root.remove(place.parent, entry)
    finally:
        with suppress(StoreError):
            root.close_handle(place.parent, TMP)


def _checked_connection(  # noqa: PLR0913 - mirrors _open_place options
    place: _Place,
    settings: CatalogSettings,
    constants: dict[str, int],
    progress: Callable[[], int],
    *,
    create: bool,
    read_only: bool = False,
) -> tuple[sqlite3.Connection, tuple[int, int]]:
    # Steps 1 to 4 of the open, in one worker-thread call. Without `create`,
    # a missing file raises `_MissingError`, and nothing is created.
    root, path = place.root, place.path
    if create:
        created = root.create_file(place.parent, path, root.access.common_mode)
        if created is not None:
            # A new file, whose inode no connection of the process can hold.
            root.close_handle(created, path)
    identity = _check_file(place, create=create)
    try:
        connection = _connect(place, settings.factory, read_only=read_only)
        try:
            _compare(place, identity)
            connection.set_progress_handler(progress, settings.progress_steps)
            _harden(connection, constants)
        except BaseException:
            with suppress(sqlite3.Error):
                connection.close()
            raise
    except BaseException:
        _leave(identity)
        raise
    return connection, identity


def _check_file(place: _Place, *, create: bool) -> tuple[int, int]:
    # Step 2: check the file through a descriptor that the registry keeps
    # until the last catalog of the file closes its connection, and return
    # the file's device and inode. A file that the process has open as a
    # catalog already is checked through the descriptor kept for it, so that
    # no descriptor of it is ever closed while a connection uses it. A file
    # missing from an open that creates nothing raises `_MissingError`.
    root, path = place.root, place.path
    seen = root.status_at(place.parent, path)
    if seen is not None and seen.kind is FileKind.REGULAR:
        identity = (seen.device, seen.inode)
        joined = _CHECKED.join(identity)
        if joined is not None:
            holder, handle = joined
            try:
                root.check_file(holder.status(handle, path), path, owned=True)
            except BaseException:
                _leave(identity)
                raise
            return identity
    # The descriptor stays open, so that the file's inode cannot pass to
    # another file before the comparison of step 3.
    handle = root.open_file(place.parent, path)
    if handle is None and not create:
        raise _MissingError
    if handle is None:
        msg = f"{describe(path)} was removed as it was created"
        raise StoreUnusableError(msg)
    try:
        status = root.status(handle, path)
    except BaseException:
        _CHECKED.strand(handle)
        raise
    identity = (status.device, status.inode)
    _CHECKED.hand_over(identity, root, handle, path)
    try:
        root.check_file(status, path, owned=True)
    except BaseException:
        _leave(identity)
        raise
    return identity


def _leave(identity: tuple[int, int]) -> None:
    # On a failure, whose own error goes on.
    with suppress(StoreError):
        _CHECKED.leave(identity)


_READ_ONLY_OPEN_TOKENS = (
    "(SQLITE_READONLY",
    "(SQLITE_PERM",
    "(SQLITE_CANTOPEN",
)


def _is_read_only_open_error(error: StoreError) -> bool:
    return isinstance(error, (IoFailedError, StoreUnusableError)) and any(
        token in str(error) for token in _READ_ONLY_OPEN_TOKENS
    )


def _connect(
    place: _Place, factory: type[sqlite3.Connection], *, read_only: bool = False
) -> sqlite3.Connection:
    target: Path | str = (
        f"file:{quote(str(place.file), safe='/')}?mode=ro&immutable=1"
        if read_only
        else place.file
    )
    try:
        connection = sqlite3.connect(
            target,
            uri=read_only,
            timeout=0,
            check_same_thread=False,
            factory=factory,
            autocommit=True,
        )
    except sqlite3.Error as error:
        failed = error
    else:
        return connection
    raise _store_error(failed, place.path)


def _compare(place: _Place, identity: tuple[int, int]) -> None:
    now = _status_by_path(place)
    if now is None or (now.device, now.inode) != identity:
        msg = f"{describe(place.path)} changed between its check and its connection"
        raise StoreUnusableError(msg)


def _status_by_path(place: _Place) -> FileStatus | None:
    # A fresh `lstat` of the path that SQLite opened, made through the seam:
    # from the root's location, following the links of the user's own path
    # as SQLite does, and no link below the root.
    disk = place.root.disk
    handles: list[int] = []
    try:
        handles.append(disk.open_root(place.location))
        for part in place.path.parent.parts:
            handles.append(disk.open_directory(handles[-1], part))
        status = disk.status_at(handles[-1], place.path.name)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            return None
        msg = f"{describe(place.path)} cannot be examined ({error_name(error)})"
        raise IoFailedError(msg) from error
    else:
        return status
    finally:
        for handle in reversed(handles):
            with suppress(OSError):
                disk.close(handle)


def _harden(connection: sqlite3.Connection, constants: dict[str, int]) -> None:
    for name, value in HARDENING:
        # `sqlite3` refuses with `ValueError` a constant that SQLite lacks.
        try:
            connection.setconfig(constants[name], value)
            held = connection.getconfig(constants[name])
        except (sqlite3.Error, ValueError):
            held = None
        if held is not value:
            state = "on" if value else "off"
            msg = f"the catalog's protection {name} could not be turned {state}"
            raise CatalogUnusableError(msg)


def _rows(
    connection: sqlite3.Connection, sql: str, *values: object
) -> list[tuple[object, ...]]:
    # Every row of a statement, read to its end, so that no statement is left
    # running past its call.
    return [tuple(row) for row in connection.execute(sql, values).fetchall()]


def _quick_check(connection: sqlite3.Connection) -> bool:
    return _rows(connection, _QUICK_CHECK) == [("ok",)]


def _read_state(
    connection: sqlite3.Connection,
) -> tuple[object, frozenset[tuple[object, ...]]]:
    version = _rows(connection, _USER_VERSION)[0][0]
    rows = _rows(connection, _SCHEMA_ROWS)
    return version, frozenset(rows)


def _inspect(
    connection: sqlite3.Connection,
    path: PurePosixPath,
    history: tuple[tuple[str, ...], ...],
) -> int:
    # The catalog's version, once its schema has been found to be that
    # version's; 0 for a new file.
    version, rows = _read_state(connection)
    if type(version) is not int or version < 0:
        msg = f"{describe(path)} has a schema other than its version's"
        raise CatalogUnusableError(msg)
    current = len(history)
    if version > current:
        msg = (
            f"{describe(path)} is of version {version}, newer than this provsnap's"
            f" {current}, so a newer provsnap made it"
        )
        raise CatalogUnusableError(msg)
    if rows != _expected(history, version):
        msg = f"{describe(path)} has a schema other than its version's ({version})"
        raise CatalogUnusableError(msg)
    return version


def _create(
    connection: sqlite3.Connection, history: tuple[tuple[str, ...], ...]
) -> None:
    # Another opener may have created the schema since it was read.
    version, rows = _read_state(connection)
    if version != 0 or rows:
        return
    for step in history:
        for statement in step:
            connection.execute(statement)
    _set_version(connection, len(history))


def _migrate(
    connection: sqlite3.Connection,
    history: tuple[tuple[str, ...], ...],
    version: int,
) -> None:
    # One step, from `version` to the next; another opener may have taken it
    # since the version was read.
    found, rows = _read_state(connection)
    if found != version or rows != _expected(history, version):
        return
    for statement in history[version]:
        connection.execute(statement)
    _set_version(connection, version + 1)


def _set_version(connection: sqlite3.Connection, version: int) -> None:
    # The pragma takes no parameter; the version is a number that this module
    # counted.
    connection.execute(f"PRAGMA user_version = {version:d}")


@cache
def _expected(
    history: tuple[tuple[str, ...], ...], version: int
) -> frozenset[tuple[object, ...]]:
    # The rows of `sqlite_master` of a schema at a version, as SQLite writes
    # them when the history's steps run, built in memory.
    if version == 0:
        return frozenset()
    with closing(sqlite3.connect(":memory:", autocommit=True)) as memory:
        for step in history[:version]:
            for statement in step:
                memory.execute(statement)
        return _read_state(memory)[1]


def _wal(connection: sqlite3.Connection) -> object:
    return _rows(connection, "PRAGMA journal_mode=WAL")[0][0]


def _synchronous(connection: sqlite3.Connection) -> None:
    connection.execute(f"PRAGMA synchronous={SYNCHRONOUS}")


def _checkpoint(connection: sqlite3.Connection) -> _Busy | None:
    # Merge the write-ahead log into the file and empty it; a checkpoint that
    # another connection kept from completing is busy. A checkpoint that
    # directly follows the switch to WAL, on a connection that ran
    # `quick_check` before the switch, meets `SQLITE_LOCKED` until a statement
    # has read the file, as when a rebuild found no blob; reading the version
    # first settles it.
    _rows(connection, _USER_VERSION)
    blocked = _rows(connection, "PRAGMA wal_checkpoint(TRUNCATE)")[0][0]
    return _BUSY if blocked != 0 else None


def _transact[T](
    connection: sqlite3.Connection,
    work: Callable[[sqlite3.Connection], T | _Busy],
    transaction: _Transaction,
) -> T | _Busy:
    # The statements of one call, from its `BEGIN` to its `COMMIT`; work that
    # answers busy is left for the caller to roll back.
    if transaction is _Transaction.READ:
        connection.execute("BEGIN")
    elif transaction is _Transaction.WRITE:
        connection.execute("BEGIN IMMEDIATE")
    outcome = work(connection)
    if transaction is not _Transaction.NONE and not isinstance(outcome, _Busy):
        connection.execute("COMMIT")
    return outcome


def _roll_back(connection: sqlite3.Connection, path: PurePosixPath) -> None:
    if not connection.in_transaction:
        return
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error as error:
        failed = error
    else:
        return
    raise _store_error(failed, path)


def _primary_code(error: sqlite3.Error) -> int | None:
    code = getattr(error, "sqlite_errorcode", None)
    return code & _PRIMARY_MASK if type(code) is int else None


def _is_busy(error: sqlite3.Error) -> bool:
    return _primary_code(error) == sqlite3.SQLITE_BUSY


def _error_name(error: sqlite3.Error) -> str:
    # A token from SQLite's closed list of result codes, never its message.
    name = getattr(error, "sqlite_errorname", None)
    if isinstance(name, str) and _ERROR_NAME.fullmatch(name) is not None:
        return name
    return "an unknown SQLite error"


def _store_error(error: sqlite3.Error, path: PurePosixPath) -> ProvsnapError:
    name = _error_name(error)
    subject = describe(path)
    if isinstance(error, sqlite3.IntegrityError):
        return InternalError(
            f"{subject} refused a row that provsnap built, which breaks a rule of"
            f" its table ({name})"
        )
    if isinstance(error, _DEFECTS):
        return InternalError(f"{subject} refused a statement of provsnap's ({name})")
    code = _primary_code(error)
    if code == sqlite3.SQLITE_FULL:
        return NoSpaceError(
            f"{subject} cannot be written: the disk has no room ({name})"
        )
    if code == sqlite3.SQLITE_CANTOPEN:
        return StoreUnusableError(f"{subject} cannot be opened ({name})")
    if code in _SYSTEM_CODES:
        return IoFailedError(f"{subject} cannot be used ({name})")
    return CatalogUnusableError(f"{subject} cannot be trusted: SQLite reported {name}")


def _check_digest(value: object, what: str) -> None:
    if not is_digest_string(value):
        msg = f"{what} must be a digest string"
        raise InternalError(msg)


def _check_added(
    blob: BlobRecord,
    encoding: ContentEncoding,
    revalidation: RevalidationRow | None,
    partial: str | None,
) -> None:
    # The arguments of `add_blob`, which provsnap's own code passes.
    if type(blob) is not BlobRecord:
        msg = "a blob's record is a BlobRecord"
        raise InternalError(msg)
    if type(encoding) is not ContentEncoding:
        msg = "a blob's content encoding is a ContentEncoding"
        raise InternalError(msg)
    if revalidation is not None:
        if type(revalidation) is not RevalidationRow:
            msg = "a revalidation's row is a RevalidationRow"
            raise InternalError(msg)
        if revalidation.raw_sha256 != blob.raw_sha256:
            msg = "a revalidation's row names another blob than the one added"
            raise InternalError(msg)
    if partial is not None:
        _check_partial_name(partial)


def _is_partial_name(value: object) -> bool:
    return is_temporary_name(value) and str(value).startswith(_PARTIAL_PREFIX)


def _check_partial_name(value: object) -> None:
    if not _is_partial_name(value):
        msg = "a partial's name must be 'partial-' and 32 hexadecimal digits"
        raise InternalError(msg)


def _blob_of(row: Sequence[object]) -> BlobRecord | None:
    raw, size, content = row
    if not (
        is_digest_string(raw)
        and isinstance(size, int)
        and size >= 0
        and is_digest_string(content)
    ):
        return None
    return BlobRecord(raw_sha256=raw, size=size, content_sha256=content)


def _partial_of(row: Sequence[object]) -> PartialRow | None:
    name, key, length, etag, last_modified, final, created = row
    if not (
        _is_partial_name(name)
        and is_digest_string(key)
        and isinstance(length, int)
        and length >= 0
        and (etag is None or isinstance(etag, str))
        and (last_modified is None or isinstance(last_modified, str))
        and is_digest_string(final)
        and isinstance(created, int)
    ):
        return None
    try:
        when = _EPOCH + created * _MICROSECOND
    except OverflowError:
        return None
    return PartialRow(
        name=str(name),
        request_key=key,
        length=length,
        etag=etag,
        last_modified=last_modified,
        final_url_key=final,
        created=when,
    )


def _revalidation_of(row: Sequence[object]) -> RevalidationRow | None:
    key, raw, etag = row
    if not (is_digest_string(key) and is_digest_string(raw) and isinstance(etag, str)):
        return None
    return RevalidationRow(request_key=key, raw_sha256=raw, etag=etag)


def _check_table(table: object) -> None:
    # A table's record, which provsnap's own code passes: its fields were
    # checked as it was made, so only its digest's agreement is left.
    if type(table) is not TableRecord:
        msg = "a record set's row is a TableRecord"
        raise InternalError(msg)
    computed = record_set_digest(
        table.root_sha256, table.schema_sha256, table.license_root_sha256
    )
    if table.digest != computed:
        msg = "a record set's digest is not the digest of its three digests"
        raise InternalError(msg)


def _check_snapshot(snapshot: object) -> None:
    if type(snapshot) is not SnapshotRow:
        msg = "a snapshot's row is a SnapshotRow"
        raise InternalError(msg)


def _record_set_values(table: TableRecord) -> tuple[str | int, ...]:
    return (
        table.digest,
        table.name,
        table.records,
        table.root_sha256,
        table.license_root_sha256,
        table.schema_sha256,
    )


def _record_set_of(row: Sequence[object]) -> TableRecord | None:
    digest, name, records, root, license_root, schema = row
    if not (
        is_digest_string(digest)
        and type(name) is str
        and RECORD_SET_NAME.fullmatch(name) is not None
        and type(records) is int
        and 0 <= records <= MAX_INTEGER
        and is_digest_string(root)
        and is_digest_string(license_root)
        and is_digest_string(schema)
        and digest == record_set_digest(root, schema, license_root)
    ):
        return None
    return TableRecord(
        digest=digest,
        name=name,
        records=records,
        schema_sha256=schema,
        root_sha256=root,
        license_root_sha256=license_root,
    )


def _agrees(found: TableRecord | None, table: TableRecord) -> bool:
    # Whether a row read back may stay in place of the record: an undamaged
    # row with the same facts, whatever its informative name.
    return found is not None and replace(found, name=table.name) == table


def _read_snapshot(
    connection: sqlite3.Connection, snapshot_id: str
) -> SnapshotRow | None:
    # A snapshot's rows: `None` when it has no row, or when a row is damaged
    # or a pair names a snapshot that has no row.
    if not _rows(connection, _SELECT_SNAPSHOT, snapshot_id):
        return None
    digests: set[str] = set()
    for (digest,) in _rows(connection, _SELECT_SNAPSHOT_RECORD_SETS, snapshot_id):
        if not is_digest_string(digest):
            return None
        digests.add(digest)
    return SnapshotRow(snapshot_id=snapshot_id, record_sets=frozenset(digests))

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Check a store's record-set tables against a lock, from the outside.

The checker reads the tables that a lock's record sets name, as the record-set
table format of the engine milestone, M3a, describes them. It reports every
way in which they differ from that format and from the lock, and it changes
nothing. It is the tables' independent witness, modeled on the blind
verifier of ADR 0016. It is written from the engine milestone's
specification, the lock specification, and the decision records, without
reading the code that writes or reads the tables, and it imports nothing of
provsnap. It reads
Parquet with pyarrow, in the engine's one read mode, and hands what it reads
to the blind verifier, `oracle.lockv1`.

For each record set of the lock, in the lock's order, it checks these rules:

- **The path** (ADR 0037, ADR 0081). The table lies at
  `tables/<hex>/records.parquet`, where `<hex>` is the 64 hexadecimal digits
  of the record-set digest of "The Record-Set Digest" in the lock
  specification, computed from the record set's entries in `content` and in
  `licensing`. Nothing on the way is a symbolic link, and the checker
  follows none, opening one component at a time with `O_NOFOLLOW`.
- **The mode** (ADR 0073). The table is a regular file of mode 0444.
- **The format.** The file decodes as Parquet, with each page's checksum
  verified; every column chunk is compressed with `ZSTD`, and every page's
  header carries a checksum; and the file's key-value metadata holds
  `provsnap.table_format` with the value `1`. The record set's name, which
  the metadata also holds, is informative, since two record sets with one
  description and the same records share a table, and it is not checked.
- **The description.** The key-value metadata holds, under
  `provsnap.schema`, exactly the canonical JSON of the record set's canonical
  description, its `fields` sorted by name, as "The Description" in the lock
  specification gives it. These are the bytes whose digest is the lock's
  `schema_sha256` for the record set ("`schema_sha256`" in the lock
  specification). The blind verifier accepts them, and no other form of the
  description passes. Each described column is a column of the table, whose
  Arrow type carries the described type name ("The Type Vocabulary" in the
  lock specification) and whose nullability is the described one.
- **The reserved columns** ("Columns and Names" in the lock specification).
  The table also holds the six reserved columns outside the description, and
  no other column: `_source`, `_artifact`, `_license`, and `_record_sha256`,
  strings that are never null; `_release`, a string that is null for a rolling
  pin; and `_license_rule`, a list of strings that is never null.
- **The order** ("The Index" in the lock specification). The rows are in
  strictly ascending `_id` byte order: a row whose `_id` equals the one
  before it repeats it, and one whose `_id` sorts before it is out of order.
- **The values.** `_source` is a source ID and `_release` a release name, as
  "Sources and Pins" in the lock specification spells them;
  `_artifact` and `_record_sha256` are digest strings; and `_license_rule`
  holds its rule IDs sorted, each once. Arrow's full validation accepts
  every batch, so every string is UTF-8.
- **The verifier.** The record set's description and rows are written in
  "The Record Carrier" in the lock specification with `_license` and
  `_record_sha256`. They pass the blind verifier against the lock: the record
  count, the schema hash, both roots, the license counts, and each stored
  record hash agree.

Last, it reads `blobs/` for the bytes of each pinned artifact that the lock's
`content` names, by computing each blob's `content_sha256`, and the blind
verifier checks that each one is there and agrees with the lock. The walk
holds a few directories of `blobs/` open at a time, each closed as the walk
leaves it, so that a store of any size stays within the process's limit on
open files. An entry that is absent, not a directory, or a symbolic link is
the store checker's to report, and is passed over. Any other error that the
walk meets is a violation of its own, and a pinned artifact that the walk
then does not find is not called absent.

A disagreement between the checker and the tables is a finding against one
of them, or against the specification of the table format.
"""

import errno
import os
import re
import stat
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import BinaryIO, cast, override

import pyarrow as pa
import pyarrow.parquet as pq

from oracle.lockv1 import (
    LockV1Error,
    RecordSetInput,
    check_schema,
    content_sha256,
    digest,
    jcs,
    read_json_lines,
    read_lock,
    read_schema,
    record_set_digest,
    type_of_arrow,
    verify_lock,
)
from oracle.lockv1.canonical import DIGEST

from .carrier import carrier_lines
from .pages import PageError, read_pages

TABLES = "tables"
RECORDS = "records.parquet"
BLOBS = "blobs"
ALGORITHM = "sha256"
READ_ONLY = 0o444

SCHEMA_KEY = b"provsnap.schema"
FORMAT_KEY = b"provsnap.table_format"
FORMAT_VERSION = b"1"
COMPRESSION = "ZSTD"
"""The key-value metadata of a table, the version of its format, and the
compression of its column chunks, as the engine milestone's table format
gives them."""

RESERVED: Mapping[str, tuple[str, bool]] = {
    "_source": ("string", False),
    "_release": ("string", True),
    "_artifact": ("string", False),
    "_license": ("string", False),
    "_license_rule": ("list<string>", False),
    "_record_sha256": ("string", False),
}
"""The six reserved columns outside the description, each with its type name
and whether its Arrow field is nullable."""

BATCH_ROWS = 4096
"""How many rows each batch of a read holds."""

LOCK = "lock"
"""The subject of a violation of the lock itself."""

_SOURCE_ID = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
_RELEASE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}", re.ASCII)
_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_FAN_OUT = re.compile(r"[0-9a-f]{2}", re.ASCII)
_PERMISSIONS = 0o7777
_PASSED_OVER = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})
"""The errors of an entry of `blobs/` that the store checker reports: an
absent entry, one that is not a directory, and a symbolic link, which an
open with `O_NOFOLLOW` refuses."""
_CHUNK = 1 << 16
_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# `O_NONBLOCK` keeps an open from waiting on a FIFO that took a file's place
# after its `lstat`; the `fstat` that follows refuses it.
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class Rule(StrEnum):
    """What a violation breaks, from a closed list."""

    LOCK = "lock"
    """The lock cannot be read, or the blind verifier's strict reader refuses it."""

    MISSING = "missing"
    """A record set's table, or a directory on its path, is absent."""

    LINK = "link"
    """A symbolic link lies on a table's path, where the store follows none."""

    KIND = "kind"
    """An entry on a table's path is not a directory, or not a regular file."""

    UNREADABLE = "unreadable"
    """A table or an entry of `blobs/` cannot be opened, read, or decoded, or
    a page fails its checksum."""

    MODE = "mode"
    """A table's mode is not 0444."""

    FORMAT = "format"
    """A table's compression, page checksums, or format version is not the format's."""

    DESCRIPTION = "description"
    """A table's stored description is absent, refused, not the canonical
    JSON of the canonical description, or not the lock's schema."""

    COLUMN = "column"
    """A column is missing, extra, or of another type or nullability."""

    ORDER = "order"
    """The rows are not in strictly ascending `_id` byte order."""

    VALUE = "value"
    """A value of a reserved column breaks its rule, or a value has no carrier form."""

    VERIFIER = "verifier"
    """The blind verifier refuses or contradicts what the table or `blobs/` hold."""


@dataclass(frozen=True, slots=True, order=True)
class Violation:
    """One way in which the tables differ from the format or from the lock.

    Attributes:
        subject: What it is about: a record set's name, `artifact` with a
            pinned artifact's source and name, `lock`, or the path in the
            store of an entry of `blobs/` that the check could not read.
        rule: What it breaks.
        detail: How, in words. Of a table's values it holds a row's `_id`,
            written with its escapes in the checker's own findings and as
            the blind verifier writes it in a verifier's mismatch, and what
            the blind verifier recomputed: digests, counts, and license IDs.
            A verifier's mismatch of a record's hash also shows the stored
            `_record_sha256` as Python's `repr` writes it, which escapes
            every character that cannot be printed.
    """

    subject: str
    rule: Rule
    detail: str

    @override
    def __str__(self) -> str:
        """Show the violation on one line.

        Returns:
            The subject, the rule, and the detail.
        """
        return f"{self.subject}: {self.rule}: {self.detail}"


def check_tables(
    lock: str | os.PathLike[str], store: str | os.PathLike[str]
) -> list[Violation]:
    """Check the tables of a lock's record sets in a store, and its pinned blobs.

    The check changes nothing in the store.

    Args:
        lock: The lock's file. The check follows any link on its path, since
            the path is the caller's own.
        store: The store's root. The check follows any link on the path to
            it, and none below it.

    Returns:
        Every violation, sorted by subject, rule, and detail; empty when every
        table and pinned artifact is as the format and the lock say.
    """
    try:
        data = Path(lock).read_bytes()
    except OSError as error:
        return [Violation(LOCK, Rule.LOCK, f"cannot be read: {_error_name(error)}")]
    try:
        parsed = read_lock(data)
    except LockV1Error as error:
        detail = f"the blind verifier's strict reader refuses it with {error.code}"
        return [Violation(LOCK, Rule.LOCK, detail)]
    with ExitStack() as stack:
        check = _Check(stack, data, os.fspath(store))
        content = _members(parsed["content"])
        licensing = _members(parsed["licensing"])
        entries = map(_members, _items(content["record_sets"]))
        assessments = map(_members, _items(licensing["record_sets"]))
        for entry, assessment in zip(entries, assessments, strict=True):
            check.record_set(entry, assessment)
        check.artifacts(content)
        return sorted(set(check.violations))


@dataclass(slots=True)
class _Table:
    """What one table's file gave: its violations, and its records if it has them.

    `schema_sha256` is the lock's schema hash of the record sets that the
    table holds, which their record-set digest, the table's name, covers.
    `description` and `lines` are `None` when the table could not be
    exported whole.
    """

    schema_sha256: str
    findings: list[tuple[Rule, str]] = field(default_factory=list)
    description: bytes | None = None
    lines: list[bytes] | None = None


class _Check:
    """One check of one lock's tables: its store, open descriptors, and findings."""

    def __init__(self, stack: ExitStack, lock: bytes, root: str) -> None:
        self._stack = stack
        self._lock = lock
        self._root = self._open_root(root)
        self._tables: dict[str, _Table] = {}
        self._blobs_whole = True
        self.violations: list[Violation] = []

    def record_set(
        self, entry: Mapping[str, object], assessment: Mapping[str, object]
    ) -> None:
        name = str(entry["name"])
        record_set = record_set_digest(
            str(entry["root_sha256"]),
            str(entry["schema_sha256"]),
            str(assessment["license_root_sha256"]),
        )
        hexes = record_set.removeprefix(f"{ALGORITHM}:")
        if hexes not in self._tables:
            self._tables[hexes] = self._table(hexes, str(entry["schema_sha256"]))
        table = self._tables[hexes]
        self.violations.extend(
            Violation(name, rule, detail) for rule, detail in table.findings
        )
        if table.description is None or table.lines is None:
            return
        try:
            given = RecordSetInput(
                read_schema(table.description), read_json_lines(b"".join(table.lines))
            )
            report = verify_lock(self._lock, {name: given})
        except LockV1Error as error:
            detail = (
                f"the blind verifier refuses the exported records with {error.code}"
            )
            self.violations.append(Violation(name, Rule.VERIFIER, detail))
            return
        prefix = f"{name}: "
        self.violations.extend(
            Violation(name, Rule.VERIFIER, mismatch.removeprefix(prefix))
            for mismatch in report.mismatches
        )

    def artifacts(self, content: Mapping[str, object]) -> None:
        pinned = {
            (str(item["source"]), str(item["name"])): str(item["content_sha256"])
            for item in map(_members, _items(content["artifacts"]))
        }
        blobs = self._pinned_blobs(set(pinned.values()))
        given = {
            key: blobs[digest] for key, digest in pinned.items() if digest in blobs
        }
        report = verify_lock(self._lock, {}, given)
        for mismatch in report.mismatches:
            subject, _, detail = mismatch.partition(": ")
            self.violations.append(Violation(subject, Rule.VERIFIER, detail))
        for unverified in report.unverified:
            if unverified.startswith("artifact "):
                detail = (
                    "no blob in blobs/ holds the content that the lock pins"
                    if self._blobs_whole
                    else "no blob that could be read in blobs/ holds the content"
                    " that the lock pins"
                )
                self.violations.append(Violation(unverified, Rule.VERIFIER, detail))

    def _open_root(self, root: str) -> int | None:
        try:
            fd = os.open(root, _ROOT_FLAGS)
        except OSError:
            return None
        self._stack.callback(os.close, fd)
        return fd

    def _table(self, hexes: str, schema_sha256: str) -> _Table:
        table = _Table(schema_sha256)
        path = PurePosixPath(TABLES, hexes, RECORDS)
        if self._root is None:
            table.findings.append((Rule.MISSING, "the store's root is missing"))
            return table
        # The directories on the path are closed once the table is read, so
        # that a lock of many record sets holds a few descriptors at a time.
        with ExitStack() as stack:
            parent = self._root
            for component in path.parts[:-1]:
                opened = _directory(stack, parent, component, path, table)
                if opened is None:
                    return table
                parent = opened
            fd = _file(parent, path, table)
            if fd is None:
                return table
            with closing(os.fdopen(fd, "rb")) as file:
                _read_table(file, fd, path, table)
        return table

    def _pinned_blobs(self, wanted: set[str]) -> dict[str, bytes]:
        # Each blob is named by its raw digest, so the content digest that the
        # lock pins is found by reading the blobs.
        found: dict[str, bytes] = {}
        if self._root is None or not wanted:
            return found
        for data in self._blob_files(self._root):
            try:
                digest_found = content_sha256(data)
            except LockV1Error:
                continue
            if digest_found in wanted:
                found.setdefault(digest_found, data)
                if found.keys() == wanted:
                    break
        return found

    def _blob_files(self, root: int) -> Iterator[bytes]:
        # The walk holds `blobs/`, `sha256/`, and one directory of each level
        # of the fan-out open, and closes each as it leaves it.
        top = PurePosixPath(BLOBS, ALGORITHM)
        with self._blob_directory(root, top, top.parts) as algorithm:
            for first in self._listed(algorithm, top, _FAN_OUT):
                outer_path = top / first
                with self._blob_directory(algorithm, outer_path) as outer:
                    for second in self._listed(outer, outer_path, _FAN_OUT):
                        yield from self._leaf(outer, outer_path / second)

    def _leaf(self, parent: int | None, path: PurePosixPath) -> Iterator[bytes]:
        with self._blob_directory(parent, path) as inner:
            for name in self._listed(inner, path, _HEX64):
                data = self._blob(inner, path / name)
                if data is not None:
                    yield data

    @contextmanager
    def _blob_directory(
        self, parent: int | None, path: PurePosixPath, names: Sequence[str] = ()
    ) -> Generator[int | None]:
        # Open the directory's components below `parent`, its own name alone
        # unless `names` gives more, and close them when the block ends.
        with ExitStack() as stack:
            for name in names or (path.name,):
                if parent is None:
                    break
                try:
                    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
                except OSError as error:
                    self._blob_error(path, error)
                    parent = None
                    break
                stack.callback(os.close, fd)
                parent = fd
            yield parent

    def _listed(
        self, directory: int | None, path: PurePosixPath, pattern: re.Pattern[str]
    ) -> list[str]:
        if directory is None:
            return []
        try:
            names = os.listdir(directory)  # noqa: PTH208 - a descriptor, not a path
        except OSError as error:
            self._blob_error(path, error)
            return []
        return sorted(name for name in names if pattern.fullmatch(name))

    def _blob(self, directory: int | None, path: PurePosixPath) -> bytes | None:
        # A blob that is not a regular file is the store checker's to report.
        if directory is None:
            return None
        try:
            fd = os.open(path.name, _FILE_FLAGS, dir_fd=directory)
        except OSError as error:
            self._blob_error(path, error)
            return None
        # `fdopen` refuses a directory, so the kind is checked first.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        with closing(os.fdopen(fd, "rb", buffering=0)) as file:
            pieces: list[bytes] = []
            try:
                while piece := file.read(_CHUNK):
                    pieces.append(piece)
            except OSError as error:
                self._blob_error(path, error)
                return None
            return b"".join(pieces)

    def _blob_error(self, path: PurePosixPath, error: OSError) -> None:
        if error.errno in _PASSED_OVER:
            return
        self._blobs_whole = False
        detail = f"cannot be opened or read: {_error_name(error)}"
        self.violations.append(Violation(str(path), Rule.UNREADABLE, detail))


def _directory(
    stack: ExitStack, parent: int, name: str, path: PurePosixPath, table: _Table
) -> int | None:
    try:
        status = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        table.findings.append((Rule.MISSING, f"its table {path} is missing"))
        return None
    except OSError as error:
        table.findings.append((Rule.UNREADABLE, _unreadable(path, error)))
        return None
    if stat.S_ISLNK(status.st_mode):
        detail = f"{name} on the path of its table {path} is a symbolic link"
        table.findings.append((Rule.LINK, detail))
        return None
    if not stat.S_ISDIR(status.st_mode):
        detail = f"{name} on the path of its table {path} is not a directory"
        table.findings.append((Rule.KIND, detail))
        return None
    try:
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except OSError as error:
        table.findings.append((Rule.UNREADABLE, _unreadable(path, error)))
        return None
    stack.callback(os.close, fd)
    return fd


def _file(parent: int, path: PurePosixPath, table: _Table) -> int | None:
    if not _is_table_file(parent, path, table):
        return None
    try:
        fd = os.open(path.name, _FILE_FLAGS, dir_fd=parent)
    except OSError as error:
        table.findings.append((Rule.UNREADABLE, _unreadable(path, error)))
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        detail = f"its table {path} is not a regular file"
        table.findings.append((Rule.KIND, detail))
        return None
    return fd


def _is_table_file(parent: int, path: PurePosixPath, table: _Table) -> bool:
    # The table is a regular file, not a link, and its mode is reported.
    try:
        status = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        table.findings.append((Rule.MISSING, f"its table {path} is missing"))
        return False
    except OSError as error:
        table.findings.append((Rule.UNREADABLE, _unreadable(path, error)))
        return False
    if stat.S_ISLNK(status.st_mode):
        table.findings.append((Rule.LINK, f"its table {path} is a symbolic link"))
        return False
    if not stat.S_ISREG(status.st_mode):
        detail = f"its table {path} is not a regular file"
        table.findings.append((Rule.KIND, detail))
        return False
    mode = status.st_mode & _PERMISSIONS
    if mode != READ_ONLY:
        detail = f"its table {path} has mode {mode:04o}, not {READ_ONLY:04o}"
        table.findings.append((Rule.MODE, detail))
    return True


def _read_table(file: BinaryIO, fd: int, path: PurePosixPath, table: _Table) -> None:
    # The engine's one read mode: a file object over the table's descriptor,
    # Arrow's buffers not filled ahead, its threads not used, and each page's
    # checksum verified.
    try:
        parquet = pq.ParquetFile(
            file, pre_buffer=False, page_checksum_verification=True
        )
        _check_format(parquet, fd, path, table)
        types = _check_columns(parquet.schema_arrow, path, table)
        if types is not None:
            _check_rows(parquet, types, table)
    except (pa.ArrowException, OSError) as error:
        detail = (
            f"its table {path} cannot be decoded as Parquet, or a page fails its"
            f" checksum: {type(error).__name__}"
        )
        table.findings.append((Rule.UNREADABLE, detail))
        table.lines = None


def _check_format(
    parquet: pq.ParquetFile, fd: int, path: PurePosixPath, table: _Table
) -> None:
    metadata = cast("dict[bytes, bytes]", parquet.metadata.metadata or {})
    version = metadata.get(FORMAT_KEY)
    if version != FORMAT_VERSION:
        shown = "no" if version is None else "another"
        detail = (
            f"its table {path} holds {shown} provsnap.table_format in its key-value"
            f" metadata, not {FORMAT_VERSION.decode()}"
        )
        table.findings.append((Rule.FORMAT, detail))
    _check_chunks(parquet, fd, path, table)
    _check_description(metadata.get(SCHEMA_KEY), path, table)


def _check_chunks(
    parquet: pq.ParquetFile, fd: int, path: PurePosixPath, table: _Table
) -> None:
    # Each column chunk's compression, and a checksum on each of its pages.
    compressions: dict[str, set[str]] = {}
    unchecked: set[str] = set()
    unreadable: set[str] = set()
    read = partial(os.pread, fd)
    size = os.fstat(fd).st_size
    for group in range(parquet.metadata.num_row_groups):
        row_group = parquet.metadata.row_group(group)
        for index in range(row_group.num_columns):
            chunk = row_group.column(index)
            column = str(chunk.path_in_schema)
            compressions.setdefault(column, set()).add(str(chunk.compression))
            start = int(
                chunk.dictionary_page_offset
                if chunk.has_dictionary_page
                else chunk.data_page_offset
            )
            length = int(chunk.total_compressed_size)
            try:
                if not 0 <= start <= start + length <= size:
                    msg = "the column chunk lies outside the file"
                    raise PageError(msg)  # noqa: TRY301 - one finding for both
                pages = read_pages(read, start, length)
            except PageError:
                unreadable.add(column)
                continue
            if any(page.crc is None for page in pages):
                unchecked.add(column)
    for column, found in sorted(compressions.items()):
        others = sorted(found - {COMPRESSION})
        if others:
            detail = (
                f"its table {path} compresses column {column} with"
                f" {', '.join(others)}, not {COMPRESSION}"
            )
            table.findings.append((Rule.FORMAT, detail))
    for column in sorted(unchecked):
        detail = f"its table {path} has a page of column {column} with no checksum"
        table.findings.append((Rule.FORMAT, detail))
    for column in sorted(unreadable):
        detail = (
            f"its table {path} has page headers of column {column} that cannot be read"
        )
        table.findings.append((Rule.UNREADABLE, detail))


def _check_description(
    description: bytes | None, path: PurePosixPath, table: _Table
) -> None:
    # The description in the key-value metadata: the verifier accepts it,
    # and it is the canonical JSON of the canonical description, whose
    # digest is the lock's schema hash.
    if description is None:
        detail = f"its table {path} holds no provsnap.schema in its key-value metadata"
        table.findings.append((Rule.DESCRIPTION, detail))
        return
    try:
        schema = check_schema(read_schema(description))
    except LockV1Error as error:
        detail = (
            f"its table {path} holds a description that the blind verifier refuses"
            f" with {error.code}"
        )
        table.findings.append((Rule.DESCRIPTION, detail))
        return
    found = digest(description)
    if jcs(schema.canonical) != description:
        detail = (
            f"its table {path} holds a description that is not the canonical JSON"
            " of its canonical description"
        )
        table.findings.append((Rule.DESCRIPTION, detail))
    elif found != table.schema_sha256:
        detail = (
            f"its table {path} holds a description of digest {found}, not the"
            f" record set's schema_sha256 {table.schema_sha256}"
        )
        table.findings.append((Rule.DESCRIPTION, detail))
    table.description = description


def _check_columns(
    arrow: pa.Schema, path: PurePosixPath, table: _Table
) -> dict[str, str] | None:
    # The described columns' type names, by name, when every described and
    # reserved column is there with its type, so that the rows can be read.
    if table.description is None:
        return None
    schema = check_schema(read_schema(table.description))
    expected = {
        name: (described.type_name, described.nullable)
        for name, described in schema.fields.items()
    } | dict(RESERVED)
    fields: dict[str, pa.Field] = {}
    readable = True
    for arrow_field in arrow:
        name = str(arrow_field.name)
        if name in fields:
            detail = f"its table {path} holds the column {name} twice"
            table.findings.append((Rule.COLUMN, detail))
            readable = False
        fields[name] = arrow_field
        if name not in expected:
            detail = (
                f"its table {path} holds the column {name}, which is neither"
                " described nor reserved"
            )
            table.findings.append((Rule.COLUMN, detail))
    for name, (type_name, nullable) in expected.items():
        arrow_field = fields.get(name)
        if arrow_field is None:
            detail = f"its table {path} lacks the column {name}"
            table.findings.append((Rule.COLUMN, detail))
            readable = False
            continue
        found = _type_name(arrow_field.type)
        if found != type_name:
            carries = "no type name" if found is None else f"the type name {found}"
            detail = (
                f"its table {path} gives the column {name} the Arrow type"
                f" {arrow_field.type}, which carries {carries}, not {type_name}"
            )
            table.findings.append((Rule.COLUMN, detail))
            readable = False
        if bool(arrow_field.nullable) != nullable:
            given, said = _nullability(arrow_field.nullable), _nullability(nullable)
            detail = (
                f"its table {path} declares the column {name} {given}, but it is {said}"
            )
            table.findings.append((Rule.COLUMN, detail))
    if not readable:
        table.description = None
        return None
    return {name: field.type_name for name, field in schema.fields.items()}


def _type_name(arrow_type: pa.DataType) -> str | None:
    try:
        return type_of_arrow(str(arrow_type))
    except LockV1Error:
        return None


def _nullability(nullable: object) -> str:
    return "nullable" if nullable else "not nullable"


@dataclass(slots=True)
class _Rows:
    """Findings about a table's rows, each with how many rows have it and the first."""

    counts: dict[tuple[Rule, str], int] = field(default_factory=dict)
    first: dict[tuple[Rule, str], str] = field(default_factory=dict)
    previous: str | None = None

    def add(self, rule: Rule, finding: str, row: object) -> None:
        key = (rule, finding)
        self.counts[key] = self.counts.get(key, 0) + 1
        self.first.setdefault(key, ascii(row))

    def report(self, table: _Table) -> None:
        for (rule, finding), count in sorted(self.counts.items()):
            rows = "row" if count == 1 else "rows"
            first = self.first[rule, finding]
            detail = f"{finding}: {count} {rows}, the first with _id {first}"
            table.findings.append((rule, detail))


def _check_rows(
    parquet: pq.ParquetFile, types: Mapping[str, str], table: _Table
) -> None:
    rows = _Rows()
    lines: list[bytes] | None = []
    for batch in parquet.iter_batches(batch_size=BATCH_ROWS, use_threads=False):
        try:
            batch.validate(full=True)
        except pa.ArrowException:
            detail = (
                "its table holds a value that Arrow's full validation refuses, such"
                " as a string that is not UTF-8"
            )
            table.findings.append((Rule.VALUE, detail))
            lines = None
            break
        _check_batch(batch, rows)
        if lines is not None:
            try:
                lines.extend(carrier_lines(batch, types))
            except LockV1Error as error:
                detail = (
                    f"its table holds a value with no form in the record carrier:"
                    f" {error.code}"
                )
                table.findings.append((Rule.VALUE, detail))
                lines = None
    rows.report(table)
    table.lines = lines


def _check_batch(batch: pa.RecordBatch, rows: _Rows) -> None:
    columns = {name: batch.column(name).to_pylist() for name in ("_id", *RESERVED)}
    for index, identifier in enumerate(columns["_id"]):
        if isinstance(identifier, str):
            if rows.previous is not None and identifier == rows.previous:
                rows.add(Rule.ORDER, "an _id equal to the one before it", identifier)
            elif rows.previous is not None and identifier < rows.previous:
                rows.add(
                    Rule.ORDER, "an _id that sorts before the one before it", identifier
                )
            rows.previous = identifier
        values = {name: columns[name][index] for name in RESERVED}
        for finding in _reserved_findings(values):
            rows.add(Rule.VALUE, finding, identifier)


def _reserved_findings(values: Mapping[str, object]) -> Iterator[str]:
    for name, (_, nullable) in RESERVED.items():
        if values[name] is None and not nullable:
            yield f"a null {name}"
    source, release = values["_source"], values["_release"]
    if isinstance(source, str) and _SOURCE_ID.fullmatch(source) is None:
        yield "a _source that is not a source ID"
    if isinstance(release, str) and _RELEASE.fullmatch(release) is None:
        yield "a _release that is not a release name"
    for name in ("_artifact", "_record_sha256"):
        value = values[name]
        if isinstance(value, str) and DIGEST.fullmatch(value) is None:
            yield f"a {name} that is not a digest string"
    rules = values["_license_rule"]
    if isinstance(rules, list):
        if any(rule is None for rule in rules):
            yield "a null rule ID in _license_rule"
        else:
            names = cast("list[str]", rules)
            if any(left >= right for left, right in pairwise(names)):
                yield "rule IDs in _license_rule that are not sorted, each once"


def _unreadable(path: PurePosixPath, error: OSError) -> str:
    return f"its table {path} cannot be opened or read: {_error_name(error)}"


def _error_name(error: OSError) -> str:
    return errno.errorcode.get(error.errno or 0, "an unknown error")


def _members(value: object) -> dict[str, object]:
    """View a lock member that the strict reader has checked as an object."""
    return cast("dict[str, object]", value)


def _items(value: object) -> list[object]:
    """View a lock member that the strict reader has checked as an array."""
    return cast("list[object]", value)

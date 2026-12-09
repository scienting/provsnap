# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The store's record-set tables, as Parquet files under their digests.

`ParquetTableStore` implements the `TableStore` port of `provsnap._ports`
(ADR 0008, ADR 0081, ADR 0086) over the store's files,
`provsnap._store.files`. It writes one record set's rows as one table,
sorted by `_id`, under the record set's digest ("The Record-Set Digest" in
the lock specification, ADR 0023). It reads a table back in `_id` order,
and verifies a table against the digest that it is stored under. It knows
no catalog: its caller adds a table's row once the table is in place
(ADR 0080).

**The format.**
A table is one file, `tables/<hex>/records.parquet`, under the 64
hexadecimal digits of its record-set digest, read-only, mode 0444, written
with `zstd` and a checksum on each page, which every read verifies
(ADR 0037, ADR 0086). Its columns are first the described columns, sorted by name
as the schema description holds them. Each has the Arrow type that
`table_schema` gives its type name, and the description's nullability.
Then come the six reserved columns that no description holds,
`RESERVED_FIELDS`, in that order, each declared nullable or not as the
format says. The file's
key-value metadata holds the schema description's canonical JSON, the bytes
whose digest is the record set's `schema_sha256`, under `provsnap.schema`,
the record set's name under `provsnap.record_set`, and the format, `1`,
under `provsnap.table_format`. The name is informative only: two record sets with
one description and the same records share a digest, and so one table,
which keeps the name that it was first written with. Rows are sorted by
`_id` in byte order, in row groups of `ROW_GROUP_ROWS` rows, so that a
table's file has the same bytes however its rows came.

**Writing.**
`ParquetTableStore.open_table` opens the writing of one table. Each batch
that its writer is given must hold the table's columns, each carrying the
type name of its table column, and is cast to the table's Arrow types. A
batch that does not fit is a defect in provsnap's engine, `InternalError`.
The rows are held in memory while their Arrow buffers take at most the
sort limit, `SORT_LIMIT` unless the store is given another. Above it, the
rows held are sorted and written out as a sorted run, `tmp/run-<hex>`, and
the runs are merged once the last batch is in. The sorted rows are written
to the table's temporary file, `tmp/table-<hex>`, while the index of "The
Index" in the lock specification is taken from them, so a repeated `_id`
fails with `record.duplicate_id`, naming the record set. The record count,
the two roots, and the record-set digest are computed by the pure core.

The table is then stored in the four steps of ADR 0037. A table that is
already stored under the digest is verified as `verify_table` verifies
one, and kept when it passes, with the new file dropped; one that fails is
replaced, as ADR 0072 heals a blob. A data error of the rows carries no
origin here, because only the caller knows where the rows came from, and
attaches it (ADR 0070). The writing's context removes every temporary file
that it still holds as it ends, its runs and an unplaced table, in a
shielded cleanup bounded by the grace of a canceled run (ADR 0064).

**Reading.**
Every Parquet read uses one mode (ADR 0086): `pq.ParquetFile` with
`pre_buffer=False` and `page_checksum_verification=True`, its rows read
only through `iter_batches` with `use_threads=False`. Reads from memory
that Python owns, or from a Python file object, with Arrow's own threads,
aborted or hung the process at its exit, while this mode never did. The
file is opened through the store's descriptor walk (ADR 0073) and read by
position through the store's seam. A table is read in batches of at most
`BATCH_ROWS` rows, and its order is checked as it is read. Each batch is
validated whole before it is used, because the library does not check that
a string is UTF-8, so no reader is handed a string that is not.

**Verifying.**
`ParquetTableStore.verify_table` reads a table whole in that mode. It
checks the format, parses the stored description, and checks the columns.
It computes every record's hash again from the stored values and the
stored description and compares it with the stored `_record_sha256`, then
computes the count, both roots, and the record-set digest. A file that
cannot be decoded, a page that fails its checksum, and a column name or a
string that is not UTF-8 are `store.table_unreadable`. The same code
covers a stored description that cannot be read or is not the one that the
lock expects, and columns that are not the table's. Rows out of `_id`
order are `index.unsorted`, a repeated `_id` is `record.duplicate_id`, and
a count, a root, a record hash, or a digest that disagrees is
`index.lock_mismatch`. "The Index" in the lock specification has an index
in strictly ascending `_id` order, with the roots of its rows. Each is an
integrity failure, exit 4: a data error among
them carries the origin stored. Each names the record set, or the table by
its digest when no lock names it.

**Threads.**
Each operation does its disk and Arrow work in worker threads (ADR 0009),
and each worker-thread call polls for cancellation between the batches
and row groups that it handles, with `anyio.from_thread.check_cancelled`.
A sort is one long call, as a sync is. The Parquet library makes its reads
and writes inside its own calls, where no poll may raise: written bytes are
held until the library returns, and then appended to the file in chunks
that poll.
"""

import json
from bisect import bisect_right
from collections.abc import (
    AsyncGenerator,
    Buffer,
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import asynccontextmanager, suppress
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Protocol

import anyio
import pyarrow as pa
import pyarrow.parquet as pq
from anyio import from_thread, to_thread

from provsnap._core.arrow_types import type_name_of
from provsnap._core.canonical import (
    canonical_json,
    decode_utf8,
    is_digest_string,
    misuse,
)
from provsnap._core.errors import (
    DataError,
    DuplicateRecordIdError,
    IndexLockMismatchError,
    IntegrityError,
    InternalError,
    InvalidFieldError,
    Origin,
    StoreError,
    UnsortedIndexError,
)
from provsnap._core.json_text import check_text_depth
from provsnap._core.merkle import (
    MerkleAccumulator,
    check_record_license,
    check_record_sha256,
    record_set_digest,
)
from provsnap._core.records import check_record_id, record_sha256
from provsnap._core.schema import RECORD_SET_NAME, Schema, parse_schema
from provsnap._net.policy import POLICIES
from provsnap._ports import TableRecord, TableWriter
from provsnap._store.disk import describe
from provsnap._store.errors import TableUnreadableError
from provsnap._store.files import FileReader, StoreFiles, TemporaryFile
from provsnap._store.layout import TemporaryKind, table_path

SORT_LIMIT = 256 << 20
"""The most bytes of Arrow buffers that one record set's rows take in memory
before they are written out as sorted runs, 256 MiB."""

ROW_GROUP_ROWS = 16_384
"""The rows in each row group of a table or a sorted run, the last aside."""

BATCH_ROWS = 1_024
"""The most rows in one batch that a read of a table or a sorted run gives."""

TABLE_FORMAT = "1"
"""The version of the table format that this module writes and reads."""

SCHEMA_KEY = b"provsnap.schema"
"""The key of the schema description in a table's key-value metadata."""

RECORD_SET_KEY = b"provsnap.record_set"
"""The key of the record set's informative name in a table's metadata."""

FORMAT_KEY = b"provsnap.table_format"
"""The key of the table format's version in a table's metadata."""

COMPRESSION = "zstd"
"""The compression of every page of a table or a sorted run (ADR 0037)."""

RESERVED_FIELDS = (
    pa.field("_source", pa.string(), nullable=False),
    pa.field("_release", pa.string(), nullable=True),
    pa.field("_artifact", pa.string(), nullable=False),
    pa.field("_license", pa.string(), nullable=False),
    pa.field("_license_rule", pa.list_(pa.string()), nullable=False),
    pa.field("_record_sha256", pa.string(), nullable=False),
)
"""The six reserved columns that no schema description holds, in the order
and with the types of a table, after the described columns.

`_release` is null for a rolling pin, `_artifact` is the `raw_sha256` of
the blob that a record came from, and `_license_rule` holds the sorted IDs
of the rules that assigned `_license`, none when no rule did."""

_ARROW_TYPES = {
    "bool": pa.bool_(),
    "int": pa.int64(),
    "float64": pa.float64(),
    "string": pa.string(),
    "date32": pa.date32(),
}
# What a failed decode raises. A page that fails its checksum and a short
# file are `OSError`. A column name in the footer that is not UTF-8 is a
# `UnicodeDecodeError` from the library's Python code. Every other failure
# is an `ArrowException`, a string that is not UTF-8 in a batch's validation
# among them. An error that the store's seam raises inside a read is none of
# them, and passes through, since the Parquet library raises a Python error
# of its reader again.
_DECODE_FAILURES = (pa.ArrowException, OSError, UnicodeDecodeError)
_CLOSE_GRACE = POLICIES.default.numbers.close_grace
_ID = "_id"
_RECORD_SHA256 = "_record_sha256"
_LICENSE = "_license"


def table_schema(description: Schema) -> pa.Schema:
    """Return the Arrow schema of a record set's table, without its metadata.

    Each described column has the Arrow type that carries its type name,
    `bool`, `int64`, `float64`, `string`, or `date32`, or a `list` of one of
    them, with the description's nullability. The six reserved columns
    follow, as `RESERVED_FIELDS` gives them.

    Args:
        description: The record set's checked schema description.

    Returns:
        The schema.

    Raises:
        InternalError: If `description` is not a `Schema`.
    """
    if type(description) is not Schema:
        raise misuse(description, "a checked schema description")
    fields = [
        pa.field(field.name, _arrow_type(field.type_name), nullable=field.nullable)
        for field in description.fields
    ]
    return pa.schema([*fields, *RESERVED_FIELDS])


def _arrow_type(type_name: str) -> pa.DataType:
    # A checked description holds one of the ten type names.
    if type_name.startswith("list<"):
        return pa.list_(_ARROW_TYPES[type_name.removeprefix("list<").removesuffix(">")])
    return _ARROW_TYPES[type_name]


class ParquetTableStore:
    """The `TableStore` of one open store, over its files.

    It keeps no state but its files and its settings, so one object serves
    every task of a run, and each writing has a writer of its own.
    """

    def __init__(
        self,
        files: StoreFiles,
        *,
        sort_limit: int = SORT_LIMIT,
        row_group_rows: int = ROW_GROUP_ROWS,
        batch_rows: int = BATCH_ROWS,
        close_grace: float = _CLOSE_GRACE,
    ) -> None:
        """Put the table store on an open store's files.

        Args:
            files: The store's files, over its open root.
            sort_limit: The most bytes of Arrow buffers that one record set's
                rows take in memory before sorted runs are written; a test
                may pass a few rows' worth.
            row_group_rows: The rows in each row group that is written; a
                test may pass a small number.
            batch_rows: The most rows in a batch that is read; a test may
                pass a small number.
            close_grace: How long a writing's cleanup may take, in seconds:
                the default policy's grace for a canceled run's cleanup
                (ADR 0064), unless a test passes another.

        Raises:
            InternalError: If `files` is not the store's files, if a count
                is not a whole number of at least 1, or if the grace is
                negative or not a finite number of seconds.
        """
        if type(files) is not StoreFiles:
            raise misuse(files, "the store's files")
        for value, what in (
            (sort_limit, "a sort limit"),
            (row_group_rows, "a row group's rows"),
            (batch_rows, "a batch's rows"),
        ):
            if type(value) is not int or value < 1:
                msg = f"{what} is a whole number, 1 or more"
                raise InternalError(msg)
        if type(close_grace) not in {int, float} or not 0 <= close_grace < float("inf"):
            msg = "a cleanup's grace is a number of seconds, zero or more"
            raise InternalError(msg)
        self._files = files
        self._settings = _Settings(
            sort_limit=sort_limit,
            group_rows=row_group_rows,
            batch_rows=batch_rows,
            grace=float(close_grace),
        )

    @asynccontextmanager
    async def open_table(
        self, name: str, description: Schema
    ) -> AsyncGenerator[TableWriter]:
        """Open the writing of one record set's table.

        The context removes every temporary file that the writing still
        holds as it ends, however it ends: the sorted runs, and the table's
        file unless it was placed.

        Args:
            name: The record set's full name, which the table keeps as an
                informative name.
            description: The record set's checked schema description, which
                the table keeps and its records are hashed by.

        Yields:
            The writer.

        Raises:
            InternalError: If `name` is not a record-set name, or
                `description` is not a `Schema`.
            StoreError: The first failure to remove or close a temporary file
                as the context ends, when nothing else failed.
        """
        if type(name) is not str or RECORD_SET_NAME.fullmatch(name) is None:
            msg = "a table's name is a record-set name"
            raise InternalError(msg)
        writing = _Writing(self._files, self._settings, name, description)
        try:
            yield writing
        except BaseException:
            await writing.close(failed=True)
            raise
        await writing.close(failed=False)

    async def has_table(self, digest: str) -> bool:
        """Say whether the store holds a table under a record-set digest.

        Args:
            digest: The record-set digest, a digest string.

        Returns:
            Whether a regular file lies under the table's name.

        Raises:
            InternalError: If `digest` is not a digest string.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the table's name, or a directory on
                the way fails the store's checks.
            IoFailedError: If a system call fails otherwise.
        """
        path = table_path(digest)
        files = self._files

        def find() -> bool:
            reader = files.open_reader(path)
            if reader is None:
                return False
            reader.close()
            return True

        return await to_thread.run_sync(find)

    async def read_table(self, digest: str) -> AsyncGenerator[pa.RecordBatch]:
        """Read a table's rows back in `_id` order, in batches of bounded size.

        Each batch is read in a worker-thread call of its own, and the order
        of its `_id` values is checked as it comes. A caller that stops early
        closes the generator, as `contextlib.aclosing` does.

        Args:
            digest: The record-set digest, a digest string.

        Yields:
            The batches, each of at most the store's batch rows, with every
            column that the table holds.

        Raises:
            InternalError: If `digest` is not a digest string.
            TableUnreadableError: If no table lies under the digest, or its
                file cannot be decoded, is not in the table format, or holds
                a description that cannot be read or columns that are not the
                table's.
            UnsortedIndexError: If the rows are out of `_id` order, with the
                origin stored.
            DuplicateRecordIdError: If two rows share an `_id`, with the
                origin stored.
            DataError: If an `_id` breaks its grammar, with the origin stored.
            StoreUnusableError: If anything but a regular file has the
                table's name, or a directory on the way fails the store's
                checks.
            IoFailedError: If a system call fails otherwise.
        """
        path = table_path(digest)
        files, rows = self._files, self._settings.batch_rows
        subject = f"the table {digest}"
        reading = await to_thread.run_sync(
            lambda: _Reading.open(files, path, subject, rows)
        )
        # Closing a descriptor opened for reading waits on no disk, so the
        # close runs here, where a cancellation cannot skip it.
        try:
            while (batch := await to_thread.run_sync(reading.next_batch)) is not None:
                yield batch
        except BaseException:
            with suppress(StoreError):
                reading.close()
            raise
        reading.close()

    async def verify_table(
        self, digest: str, *, expected: TableRecord | None = None
    ) -> TableRecord | None:
        """Verify a table against the digest it is stored under.

        Every record's hash is computed again from the stored values and the
        stored description, and compared with the stored one; then the
        count, both roots, and the record-set digest. The work is one
        worker-thread call, which polls for cancellation between batches.

        Args:
            digest: The record-set digest that the table is stored under.
            expected: The record that a lock gives the table, whose digest is
                `digest`, or `None` to check the table against its digest
                alone, as the rebuild does.

        Returns:
            The table's record, computed from its rows and named by
            `expected`, or without it by the name that the table keeps; or
            `None` when no table lies under the digest.

        Raises:
            InternalError: If `digest` is not a digest string, or `expected`
                is neither `None` nor a `TableRecord` of that digest.
            TableUnreadableError: If the file cannot be decoded or a page
                fails its checksum, or it is not in the table format. It is
                also raised if its stored description cannot be read or is
                not the one in `expected`, if its columns are not the
                table's, or if, without `expected`, it keeps no record-set
                name.
            UnsortedIndexError: If the rows are not in `_id` order.
            DuplicateRecordIdError: If two rows share an `_id`.
            IndexLockMismatchError: If a record's stored hash is not the hash
                of its values, if the count or a root differs from the one
                in `expected`, or if the computed record-set digest is not
                `digest`.
            DataError: If a stored value breaks any other rule of the lock
                specification, such as a null in a column that may not hold
                one. Each data error carries the origin stored.
            StoreUnusableError: If anything but a regular file has the
                table's name, or a directory on the way fails the store's
                checks.
            IoFailedError: If a system call fails otherwise.
        """
        path = table_path(digest)
        if expected is not None and (
            type(expected) is not TableRecord or expected.digest != digest
        ):
            msg = "a table is verified against the record of its own digest, or None"
            raise InternalError(msg)
        files, rows = self._files, self._settings.batch_rows
        return await to_thread.run_sync(
            lambda: _verify(files, path, digest, expected, rows)
        )

    async def load_table(
        self,
        digest: str,
        *,
        expected: TableRecord | None = None,
        verify: bool = True,
    ) -> pa.Table | None:
        """Read a stored table into a `pyarrow.Table`, verifying in the same pass.

        Opens the table file once, checks its format, schema description, and
        columns, and reads every batch in the store's single checksum-verifying
        mode (ADR 0086, ADR 0094). When `verify` is true, every row's hash,
        `_id` order, count, both Merkle roots, and record-set digest are
        checked before the table is returned, avoiding any time-of-check to
        time-of-use gap between verification and reading.

        Args:
            digest: The record-set digest that the table is stored under.
            expected: The record that a lock gives the table, whose digest is
                `digest`, or `None`.
            verify: Whether to recompute and verify every row hash, count, and
                Merkle root against `expected` and `digest`.

        Returns:
            The Arrow table (including an empty table with the stored schema
            when the record set has zero rows), or `None` when no table lies
            under `digest`.

        Raises:
            InternalError: If `digest` is not a digest string, `expected` is
                neither `None` nor a `TableRecord` of that digest, or `verify`
                is not a `bool`.
            TableUnreadableError: If the file cannot be decoded, fails a page
                checksum, or holds a schema description other than `expected`.
            UnsortedIndexError: If the rows are out of `_id` order.
            DuplicateRecordIdError: If two rows share an `_id`.
            IndexLockMismatchError: If `verify` is true and a row hash, count,
                root, or record-set digest disagrees with `expected` or `digest`.
            DataError: If a stored value breaks a rule of the lock
                specification.
            StoreUnusableError: If the path fails the store's checks.
            IoFailedError: If a system call fails otherwise.
        """
        path = table_path(digest)
        if expected is not None and (
            type(expected) is not TableRecord or expected.digest != digest
        ):
            msg = "a table is loaded against the record of its own digest, or None"
            raise InternalError(msg)
        if type(verify) is not bool:
            msg = "verify must be a bool"
            raise InternalError(msg)
        files, rows = self._files, self._settings.batch_rows
        return await to_thread.run_sync(
            lambda: _load(files, path, digest, expected, rows, verify=verify)
        )

    async def load_verified_with_schema(
        self, digest: str, *, expected: TableRecord
    ) -> tuple[Schema, pa.Table] | None:
        """Read and verify a stored table, returning its schema description and table.

        Args:
            digest: The record-set digest that the table is stored under.
            expected: The lock's `TableRecord` for `digest`.

        Returns:
            `(description, table)` when present and verified, or `None` when
            absent.

        Raises:
            InternalError: If `digest` is not a digest string or `expected`
                does not match `digest`.
            IntegrityError: If verification fails.
            DataError: If a stored value breaks a rule of the lock
                specification.
        """
        path = table_path(digest)
        if type(expected) is not TableRecord or expected.digest != digest:
            msg = "a table is loaded against the record of its own digest"
            raise InternalError(msg)
        files, rows = self._files, self._settings.batch_rows
        return await to_thread.run_sync(
            lambda: _load_with_schema(files, path, digest, expected, rows, verify=True)
        )

    async def verify_staged_complete(
        self, staged: TemporaryFile, *, expected: TableRecord
    ) -> TableRecord:
        """Verify a staged complete Parquet file in `tmp/` against the lock.

        Args:
            staged: Open `TemporaryFile` holding the bundled Parquet bytes.
            expected: The `TableRecord` expected by the lock.

        Returns:
            The verified `TableRecord`.

        Raises:
            IntegrityError: If decoding, page checksums, schema, row hashes,
                counts, or Merkle roots disagree with `expected`.
            DataError: If any stored value breaks a rule of the lock
                specification.
        """
        rows = self._settings.batch_rows
        return await to_thread.run_sync(
            lambda: _verify_staged_complete(staged, expected, rows)
        )

    async def promote_staged_table(
        self, staged: TemporaryFile, record: TableRecord
    ) -> None:
        """Atomically promote a verified staged table into `tables/<digest>/`.

        Args:
            staged: Verified `TemporaryFile` in `tmp/`.
            record: The verified `TableRecord` of `staged`.
        """
        files, rows = self._files, self._settings.batch_rows
        await to_thread.run_sync(
            lambda: _promote_staged_table(files, staged, record, rows)
        )

    async def verify_staged_partial(
        self,
        staged: TemporaryFile,
        *,
        expected_name: str,
        expected_schema_sha256: str,
    ) -> list[tuple[str, str, str]]:
        """Verify a staged `rows_only` partial Parquet table in `tmp/`.

        Opens the staged file in the single checksum-verifying mode, checks
        its table format, schema hash, Arrow columns, `_id` sort order, and
        recomputes every row's `_record_sha256` from its values.

        Args:
            staged: Open `TemporaryFile` holding the bundled partial Parquet.
            expected_name: The record set's full name.
            expected_schema_sha256: The lock's `schema_sha256`.

        Returns:
            The verified `(_id, _record_sha256, _license)` triples in `_id`
            order, ready for inclusion and omission checks against the full
            index.

        Raises:
            IntegrityError: If decoding, checksums, schema, or any row hash
                fails verification.
            DataError: If any row value breaks a rule of the lock
                specification.
        """
        rows = self._settings.batch_rows
        return await to_thread.run_sync(
            lambda: _verify_staged_partial(
                staged, expected_name, expected_schema_sha256, rows
            )
        )


class _Settings:
    # The numbers of one table store, which each writing shares.

    __slots__ = ("batch_rows", "grace", "group_rows", "sort_limit")

    def __init__(
        self, *, sort_limit: int, group_rows: int, batch_rows: int, grace: float
    ) -> None:
        self.sort_limit = sort_limit
        self.group_rows = group_rows
        self.batch_rows = batch_rows
        self.grace = grace


class _State(StrEnum):
    # Where a writing stands.
    OPEN = "open"
    BUSY = "busy"
    FINISHED = "finished"
    FAILED = "failed"
    CLOSED = "closed"


class _Writing:
    """The writing of one record set's table, a `TableWriter` of `provsnap._ports`.

    `ParquetTableStore.open_table` yields it. Its caller adds the record
    set's rows in batches, one call at a time, and then finishes the table
    once. A writing whose call failed or was canceled takes no other call.
    """

    def __init__(
        self, files: StoreFiles, settings: _Settings, name: str, description: Schema
    ) -> None:
        self._schema = table_schema(description)
        self._type_names = {
            field.name: type_name_of(field.type) for field in self._schema
        }
        self._files = files
        self._settings = settings
        self._name = name
        self._description = description
        self._subject = f"the table of {name}"
        self._held: list[pa.RecordBatch] = []
        self._held_bytes = 0
        self._runs: list[TemporaryFile] = []
        self._temporaries: list[TemporaryFile] = []
        self._state = _State.OPEN

    async def add(self, batch: pa.RecordBatch) -> None:
        """Add a batch of the record set's rows.

        The rows are held in memory; once the rows held take more than the
        sort limit, they are sorted and written out as a sorted run.

        Args:
            batch: Rows in any order, with the described columns and the six
                reserved columns, `_record_sha256` and the license columns
                included, each carrying the type name of its table column.

        Raises:
            InternalError: If the writing takes no call now. It is also
                raised if `batch` is not an Arrow record batch, does not hold
                exactly the table's columns, or carries a column with another
                type name. The same goes for a batch that cannot be cast to
                the table's types, or holds a null in a column that may not
                hold one.
            NoSpaceError: If the disk has no room for a sorted run.
            StoreUnusableError: If no temporary name can be drawn, or `tmp/`
                fails the store's checks.
            IoFailedError: If a system call fails otherwise.
        """
        await self._call(lambda: self._add(batch))

    async def finish(self) -> TableRecord:
        """Sort the rows by `_id`, compute the digests, and store the table.

        A table already stored under the digest is verified first, and kept
        when it passes; one that fails is replaced. No catalog row is added.

        Returns:
            The stored table's record, named by this writing's name.

        Raises:
            InternalError: If the writing takes no call now.
            DuplicateRecordIdError: If two rows share an `_id`, with no
                origin, which the caller attaches.
            DataError: If an `_id`, a `_record_sha256`, or a `_license` breaks
                its rule ("The Index" in the lock specification), with no
                origin.
            TableUnreadableError: If a sorted run cannot be decoded as it is
                read back.
            NoSpaceError: If the disk has no room for the table.
            StoreUnusableError: If a link, a directory, or anything else that
                is not a regular file has the table's name, a directory on
                the way fails the store's checks, or no temporary name can be
                drawn.
            IoFailedError: If a system call fails otherwise.
        """
        return await self._call(self._finish, finishing=True)

    async def close(self, *, failed: bool) -> None:
        """End the writing, and remove the temporary files that it still holds.

        The removal is shielded, and bounded by the store's grace; past the
        bound, what is left stays for `gc`.

        Args:
            failed: Whether the context ends with an error, which then goes
                on in place of any failure here.

        Raises:
            StoreError: The first failure to remove or close a file, once
                each has been tried, unless `failed`.
        """
        self._state = _State.CLOSED
        self._held = []
        self._runs = []
        left, self._temporaries = self._temporaries, []
        if not left:
            return
        failures: list[StoreError] = []
        with anyio.move_on_after(self._settings.grace, shield=True):
            await to_thread.run_sync(
                lambda: _discard_all(left, failures), abandon_on_cancel=True
            )
        if failures and not failed:
            raise failures[0]

    async def _call[T](self, work: Callable[[], T], *, finishing: bool = False) -> T:
        # One call at a time, in a worker thread; a call that fails or is
        # canceled leaves the writing unusable.
        if self._state is not _State.OPEN:
            msg = f"the writing of {self._subject} takes no call while {self._state}"
            raise InternalError(msg)
        self._state = _State.BUSY
        try:
            result = await to_thread.run_sync(work)
        except BaseException:
            self._state = _State.FAILED
            raise
        self._state = _State.FINISHED if finishing else _State.OPEN
        return result

    def _add(self, batch: pa.RecordBatch) -> None:
        # Runs in a worker thread.
        rows = self._conformed(batch)
        if rows.num_rows == 0:
            return
        self._held.append(rows)
        self._held_bytes += rows.nbytes
        if self._held_bytes > self._settings.sort_limit:
            self._spill()

    def _conformed(self, batch: object) -> pa.RecordBatch:
        # The batch with the table's columns, in the table's order and cast to
        # the table's types; any other batch is the engine's defect.
        if not isinstance(batch, pa.RecordBatch):
            raise misuse(batch, "an Arrow record batch")
        names = batch.schema.names
        if len(set(names)) != len(names) or set(names) != set(self._schema.names):
            msg = f"a batch of {self._subject} does not hold the table's columns"
            raise InternalError(msg)
        arrays: list[pa.Array] = []
        for field in self._schema:
            column = batch.column(field.name)
            expected = self._type_names[field.name]
            try:
                carried = type_name_of(column.type)
            except InvalidFieldError:
                carried = "no type name"
            if carried != expected:
                msg = (
                    f"the column {field.name} of a batch of {self._subject} carries"
                    f" {carried}, not {expected}"
                )
                raise InternalError(msg)
            try:
                array = column if column.type == field.type else column.cast(field.type)
            except pa.ArrowException:
                msg = (
                    f"the column {field.name} of a batch of {self._subject} cannot be"
                    f" cast to {expected}"
                )
                raise InternalError(msg) from None
            if not field.nullable and array.null_count:
                msg = (
                    f"the column {field.name} of a batch of {self._subject} holds a"
                    " null, which it may not"
                )
                raise InternalError(msg)
            arrays.append(array)
        return pa.RecordBatch.from_arrays(arrays, schema=self._schema)

    def _spill(self) -> None:
        # Runs in a worker thread: the rows held, sorted, become a sorted run.
        held, self._held, self._held_bytes = self._held, [], 0
        ordered = _sorted(held, self._schema)
        run = self._temporary(TemporaryKind.RUN)
        self._runs.append(run)
        _write_rows([ordered], run, self._schema, self._settings.group_rows, None)

    def _finish(self) -> TableRecord:
        # Runs in a worker thread.
        settings = self._settings
        if self._runs:
            if self._held:
                self._spill()
            chunks = _merged(
                self._runs, self._schema, settings.batch_rows, self._subject
            )
        else:
            held, self._held, self._held_bytes = self._held, [], 0
            chunks = iter([_sorted(held, self._schema)] if held else [])
        file = self._temporary(TemporaryKind.TABLE)
        index = _Index(self._subject, stored=False)
        schema = self._schema.with_metadata(
            {
                SCHEMA_KEY: self._description.canonical,
                RECORD_SET_KEY: self._name.encode(),
                FORMAT_KEY: TABLE_FORMAT.encode(),
            }
        )
        _write_rows(chunks, file, schema, settings.group_rows, index)
        record = index.record(self._name, self._description)
        self._store(file, record)
        return record

    def _store(self, file: TemporaryFile, record: TableRecord) -> None:
        # The last three of the four steps (ADR 0037), after the check for
        # reuse: a regular file under the name that verifies against the
        # record stays, and the new file goes; any other is replaced. Either
        # way the name is made durable, since a run killed after its rename
        # may not have synced it.
        files = self._files
        path = table_path(record.digest)
        with files.open_destination(path) as destination:
            if destination.existing() is not None and _reusable(
                files, path, record, self._settings.batch_rows
            ):
                file.remove()
                destination.sync()
            else:
                file.make_durable()
                file.place(destination)
        self._temporaries.remove(file)
        file.close()

    def _temporary(self, kind: TemporaryKind) -> TemporaryFile:
        # The file is recorded in the call that makes it, so that a
        # cancellation cannot lose it.
        file = self._files.create_temporary(kind)
        self._temporaries.append(file)
        return file


def _sorted(batches: Sequence[pa.RecordBatch], schema: pa.Schema) -> pa.Table:
    # One long call. Arrow sorts strings in byte order.
    table = pa.Table.from_batches(batches, schema=schema)
    return table.sort_by(_ID)


def _merged(
    runs: Sequence[TemporaryFile], schema: pa.Schema, rows: int, subject: str
) -> Iterator[pa.Table]:
    # Merges sorted runs, a step at a time. Each step takes, from the batch
    # that each run is at, every row up to the least of those batches' last
    # `_id` values. No later row of any run sorts before that bound, so the
    # step's rows, sorted, come next in the merged order. A run whose batch
    # is used up moves on to its next batch.
    cursors = [_RunCursor(run, rows, subject) for run in runs]
    active = [cursor for cursor in cursors if cursor.advance()]
    while active:
        from_thread.check_cancelled()
        bound = min(cursor.last for cursor in active)
        pieces = [cursor.take_through(bound) for cursor in active]
        step = pa.Table.from_batches(
            [piece for piece in pieces if piece.num_rows], schema=schema
        )
        yield step.sort_by(_ID)
        active = [cursor for cursor in active if cursor.waiting or cursor.advance()]


class _RunCursor:
    # A sorted run as the merge reads it: a batch at a time, and a place in
    # that batch.

    def __init__(self, run: TemporaryFile, rows: int, subject: str) -> None:
        what = f"a sorted run of {subject}, {describe(run.path)},"
        self._batches = _batches(_parquet(run, what), rows, what)
        self._batch = pa.record_batch({_ID: pa.array([], pa.string())})
        self._keys: list[str] = []
        self._at = 0

    @property
    def last(self) -> str:
        # The last `_id` of the current batch.
        return self._keys[-1]

    @property
    def waiting(self) -> bool:
        # Whether rows of the current batch are still to be taken.
        return self._at < len(self._keys)

    def advance(self) -> bool:
        # Moves to the next batch, and says whether there is one. A run holds
        # rows, and a read gives no batch of none.
        batch = next(self._batches, None)
        if batch is None:
            return False
        self._batch = batch
        self._keys = batch.column(_ID).to_pylist()
        self._at = 0
        return True

    def take_through(self, bound: str) -> pa.RecordBatch:
        # The rows still to be taken whose `_id` sorts at or before `bound`.
        end = bisect_right(self._keys, bound, lo=self._at)
        piece = self._batch.slice(self._at, end - self._at)
        self._at = end
        return piece


def _write_rows(
    chunks: Iterable[pa.Table],
    file: TemporaryFile,
    schema: pa.Schema,
    group_rows: int,
    index: "_Index | None",
) -> None:
    # Writes sorted rows as Parquet into a temporary file, a row group at a
    # time, polling for cancellation before each. The library writes into
    # memory, and what it wrote is appended to the file once it returns. Each
    # group is written as one chunk, so that the bytes do not depend on how
    # the rows came.
    sink = _Sink()
    writer = pq.ParquetWriter(
        sink, schema, compression=COMPRESSION, write_page_checksum=True
    )
    for group in _regrouped(chunks, group_rows):
        from_thread.check_cancelled()
        if index is not None:
            index.take(group)
        writer.write_table(group.combine_chunks(), row_group_size=group_rows)
        file.append(sink.take())
    writer.close()
    file.append(sink.take())


def _regrouped(chunks: Iterable[pa.Table], rows: int) -> Iterator[pa.Table]:
    # The rows of the chunks, in order, in tables of `rows` rows each, the
    # last aside.
    pending: list[pa.Table] = []
    held = 0
    for chunk in chunks:
        pending.append(chunk)
        held += chunk.num_rows
        while held >= rows:
            combined = pa.concat_tables(pending)
            yield combined.slice(0, rows)
            rest = combined.slice(rows)
            pending = [rest]
            held = rest.num_rows
    if held:
        yield pa.concat_tables(pending)


class _Sink:
    # What the Parquet writer writes into, as a Python file: the bytes, held
    # until they are taken. The library calls `write` alone, inside its own
    # calls, and keeps the position itself.

    def __init__(self) -> None:
        self._parts: list[bytes] = []
        self._position = 0
        self.closed = False

    def write(self, data: Buffer) -> int:
        piece = bytes(data)
        self._parts.append(piece)
        self._position += len(piece)
        return len(piece)

    def take(self) -> bytes:
        data = b"".join(self._parts)
        self._parts = []
        return data


class _Positional(Protocol):
    # A file of the store that is read by position.

    def size(self) -> int: ...

    def read_at(self, offset: int, size: int) -> bytes: ...


class _Source:
    # A file of the store as the Parquet library reads it: a Python file
    # that reads by position through the store's seam. The library calls
    # `seek`, `tell`, and `read` with a size, inside its own calls, so none of
    # them polls for cancellation.

    def __init__(self, file: _Positional) -> None:
        self._file = file
        self._size = file.size()
        self._position = 0
        self.closed = False

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        base = (0, self._position, self._size)[whence]
        self._position = max(base + offset, 0)
        return self._position

    def read(self, size: int) -> bytes:
        data = self._file.read_at(self._position, size)
        self._position += len(data)
        return data


def _parquet(file: _Positional, what: str) -> pq.ParquetFile:
    # Opens a file in the one read mode, which reads its footer.
    source = _Source(file)
    try:
        return pq.ParquetFile(source, pre_buffer=False, page_checksum_verification=True)
    except _DECODE_FAILURES:
        msg = f"{what} cannot be decoded"
        raise TableUnreadableError(msg) from None


def _batches(parquet: pq.ParquetFile, rows: int, what: str) -> Iterator[pa.RecordBatch]:
    # The rows of a file opened in the one read mode, a batch at a time. The
    # library checks no string's UTF-8 as it reads, so each batch is checked
    # whole before it is used.
    batches = parquet.iter_batches(batch_size=rows, use_threads=False)
    while True:
        try:
            batch = next(batches)
            batch.validate(full=True)
        except StopIteration:
            return
        except _DECODE_FAILURES:
            msg = f"{what} cannot be decoded"
            raise TableUnreadableError(msg) from None
        yield batch


def _stored_description(parquet: pq.ParquetFile, subject: str) -> Schema:
    # The table format's version, and the stored description, which must be
    # canonical JSON.
    metadata = parquet.metadata.metadata or {}
    if metadata.get(FORMAT_KEY) != TABLE_FORMAT.encode():
        msg = f"{subject} is not in table format {TABLE_FORMAT}"
        raise TableUnreadableError(msg)
    stored = metadata.get(SCHEMA_KEY)
    if stored is None:
        msg = f"{subject} holds no schema description"
        raise TableUnreadableError(msg)
    try:
        text = decode_utf8(stored)
        check_text_depth(text)
        description = parse_schema(json.loads(text))
    except (DataError, json.JSONDecodeError):
        msg = f"{subject} holds a schema description that cannot be read"
        raise TableUnreadableError(msg) from None
    if description.canonical != stored:
        msg = f"{subject} holds a schema description that is not canonical JSON"
        raise TableUnreadableError(msg)
    return description


def _check_columns(arrow: pa.Schema, description: Schema, subject: str) -> None:
    # The columns that the description and the format give, in their order,
    # with their types and nullability.
    if not arrow.remove_metadata().equals(table_schema(description)):
        msg = (
            f"{subject} does not hold the columns of its schema description and"
            " the table format, with their types"
        )
        raise TableUnreadableError(msg)


def _stored_name(parquet: pq.ParquetFile, subject: str) -> str:
    # The informative name, which a table verified without a lock must keep,
    # so that its record has a name.
    stored: object = (parquet.metadata.metadata or {}).get(RECORD_SET_KEY)
    name = stored.decode("ascii", errors="replace") if type(stored) is bytes else ""
    if RECORD_SET_NAME.fullmatch(name) is None:
        msg = f"{subject} keeps no record-set name"
        raise TableUnreadableError(msg)
    return name


class _Reading:
    # One read of a table, from its opening to its close.

    def __init__(
        self, reader: FileReader, batches: Iterator[pa.RecordBatch], index: "_Index"
    ) -> None:
        self._reader = reader
        self._batches = batches
        self._index = index

    @classmethod
    def open(
        cls, files: StoreFiles, path: PurePosixPath, subject: str, rows: int
    ) -> "_Reading":
        # Runs in a worker thread.
        reader = files.open_reader(path)
        if reader is None:
            msg = f"{subject} is missing from the store"
            raise TableUnreadableError(msg)
        try:
            what = f"{subject}, {describe(path)},"
            parquet = _parquet(reader, what)
            description = _stored_description(parquet, subject)
            _check_columns(parquet.schema_arrow, description, subject)
        except BaseException:
            with suppress(StoreError):
                reader.close()
            raise
        return cls(reader, _batches(parquet, rows, what), _Index(subject, stored=True))

    def next_batch(self) -> pa.RecordBatch | None:
        # Runs in a worker thread: the next batch, its order checked.
        batch = next(self._batches, None)
        if batch is not None:
            for record_id in batch.column(_ID).to_pylist():
                self._index.follow(record_id)
        return batch

    def close(self) -> None:
        self._reader.close()


class _Index:
    """The index of a record set's rows, taken in `_id` order, with its checks.

    A stored table is in strictly ascending `_id` order, as "The Index" in
    the lock specification requires. Rows that the writer sorted itself
    and that come out of order are a defect in provsnap. A message names
    a row by its number, from 1 in `_id` order, and never holds a value of
    the row, since an `_id` comes from a provider's file.
    """

    def __init__(self, subject: str, *, stored: bool) -> None:
        self._subject = subject
        self._stored = stored
        self._data_tree = MerkleAccumulator()
        self._license_tree = MerkleAccumulator()
        self._last: str | None = None
        self._rows = 0

    def follow(self, record_id: object) -> str:
        """Check the next `_id`, and its place after the one before it.

        Args:
            record_id: The row's `_id`.

        Returns:
            The `_id`.

        Raises:
            InternalError: If rows that the writer sorted are out of order.
            UnsortedIndexError: If a stored row sorts before the one before it.
            DuplicateRecordIdError: If a row's `_id` is the one before it.
            DataError: If the `_id` breaks its grammar.
        """
        self._rows += 1
        row = self._rows
        try:
            checked = check_record_id(record_id)
        except DataError as error:
            raise self._at_row(error, "an _id that breaks its grammar") from None
        last, self._last = self._last, checked
        if last is None or checked > last:
            return checked
        if checked == last:
            msg = (
                f"{self._subject} has two records with one _id, in rows {row - 1}"
                f" and {row}"
            )
            raise self._origin(DuplicateRecordIdError(msg))
        if not self._stored:  # pragma: no cover - the writer's own sort orders them
            msg = (
                f"the sorted rows of {self._subject} are out of _id order, which is"
                " a defect in provsnap"
            )
            raise InternalError(msg)
        msg = (
            f"{self._subject} is not in _id order: row {row} sorts before row {row - 1}"
        )
        raise self._origin(UnsortedIndexError(msg))

    def take(self, group: pa.Table) -> None:
        """Take the index rows of sorted rows that the writer is about to write.

        Args:
            group: The rows, with the table's columns.

        Raises:
            InternalError: If the rows are out of order.
            DuplicateRecordIdError: If a row's `_id` is the one before it.
            DataError: If an `_id`, a `_record_sha256`, or a `_license` breaks
                its rule.
        """
        ids = group.column(_ID).to_pylist()
        hashes = group.column(_RECORD_SHA256).to_pylist()
        licenses = group.column(_LICENSE).to_pylist()
        for record_id, record_hash, license_id in zip(
            ids, hashes, licenses, strict=True
        ):
            self._add(self.follow(record_id), record_hash, license_id)

    def check(self, row: dict[str, object], description: Schema) -> None:
        """Check one stored row, and take its index row.

        Its hash is computed again from its values and the stored
        description, and must be its stored `_record_sha256`.

        Args:
            row: The row's values, as `to_pylist` gives them.
            description: The stored description.

        Raises:
            UnsortedIndexError: If the row sorts before the one before it.
            DuplicateRecordIdError: If its `_id` is the one before it.
            IndexLockMismatchError: If the stored hash is not the hash of the
                record's values.
            DataError: If a value breaks any other rule of the lock
                specification.
        """
        record_id = self.follow(row.get(_ID))
        try:
            computed = record_sha256(description, row)
        except DataError as error:
            what = "a record that breaks a rule of its schema description"
            raise self._at_row(error, what) from None
        stored = row.get(_RECORD_SHA256)
        if is_digest_string(stored) and computed != stored:
            msg = (
                f"{self._subject} holds, in row {self._rows}, a _record_sha256 that"
                " is not the hash of the record's values"
            )
            raise IndexLockMismatchError(msg)
        self._add(record_id, stored, row.get(_LICENSE))

    def record(self, name: str, description: Schema) -> TableRecord:
        """Compute the count, both roots, and the record-set digest.

        Args:
            name: The record set's name, for the record.
            description: The record set's description, whose hash enters the
                digest.

        Returns:
            The table's record.
        """
        root = self._data_tree.root_digest()
        licenses = self._license_tree.root_digest()
        return TableRecord(
            digest=record_set_digest(root, description.sha256, licenses),
            name=name,
            records=self._data_tree.count,
            schema_sha256=description.sha256,
            root_sha256=root,
            license_root_sha256=licenses,
        )

    def _add(self, record_id: str, record_hash: object, license_id: object) -> None:
        # Checks a row's hash and license as the roots will, so that the roots
        # meet no row that fails, and streams both Merkle leaves in O(log N) RAM.
        try:
            checked_hash = check_record_sha256(record_id, record_hash)
        except DataError as error:
            what = "a _record_sha256 that is not a digest string"
            raise self._at_row(error, what) from None
        try:
            checked_license = check_record_license(record_id, license_id)
        except DataError as error:
            raise self._at_row(error, "a _license that is not a license ID") from None
        self._data_tree.add(canonical_json([record_id, checked_hash]))
        self._license_tree.add(canonical_json([record_id, checked_license]))

    def _at_row(self, error: DataError, what: str) -> DataError:
        # The same condition, naming the table and the row, and holding none
        # of the row's values.
        msg = f"{self._subject} holds, in row {self._rows}, {what}"
        return self._origin(type(error)(msg))

    def _origin[E: DataError](self, error: E) -> E:
        # A table that is read gives its errors the origin stored.
        if self._stored:
            error.attach_origin(Origin.STORED)
        return error


def _check_verified_record(
    record: TableRecord,
    digest: str,
    expected: TableRecord | None,
    subject: str,
) -> None:
    if expected is not None:
        for what_differs, found, wanted in (
            ("records", record.records, expected.records),
            ("the data root", record.root_sha256, expected.root_sha256),
            (
                "the license root",
                record.license_root_sha256,
                expected.license_root_sha256,
            ),
        ):
            if found != wanted:
                msg = (
                    f"{subject} has {what_differs} {found}, not the {wanted} that its"
                    " lock names"
                )
                raise IndexLockMismatchError(msg)
    if record.digest != digest:
        msg = (
            f"{subject} has the record-set digest {record.digest}, not the {digest}"
            " that it is stored under"
        )
        raise IndexLockMismatchError(msg)


def _verify(
    files: StoreFiles,
    path: PurePosixPath,
    digest: str,
    expected: TableRecord | None,
    rows: int,
) -> TableRecord | None:
    # Runs in a worker thread, and polls for cancellation between batches.
    reader = files.open_reader(path)
    if reader is None:
        return None
    if expected is None:
        subject = f"the table {digest}"
    else:
        subject = f"the table of {expected.name}"
    what = f"{subject}, {describe(path)},"
    index = _Index(subject, stored=True)
    with reader:
        parquet = _parquet(reader, what)
        description = _stored_description(parquet, subject)
        if expected is not None and description.sha256 != expected.schema_sha256:
            msg = (
                f"{subject} holds the schema description {description.sha256}, not"
                f" the {expected.schema_sha256} that its lock names"
            )
            raise TableUnreadableError(msg)
        _check_columns(parquet.schema_arrow, description, subject)
        name = _stored_name(parquet, subject) if expected is None else expected.name
        for batch in _batches(parquet, rows, what):
            from_thread.check_cancelled()
            for row in batch.to_pylist():
                index.check(row, description)
    record = index.record(name, description)
    _check_verified_record(record, digest, expected, subject)
    return record


def write_table_bytes(
    name: str,
    description: Schema,
    table: pa.Table,
    *,
    group_rows: int = ROW_GROUP_ROWS,
) -> bytes:
    """Serialize a sorted Arrow table with store metadata into Parquet bytes.

    Args:
        name: The record set's full name.
        description: The checked schema description.
        table: Rows in strictly ascending `_id` order with `table_schema`.
        group_rows: Maximum rows per row group.

    Returns:
        The Parquet file bytes with `zstd` compression, page checksums, and
        the provsnap table metadata keys.
    """
    schema = table_schema(description).with_metadata(
        {
            SCHEMA_KEY: description.canonical,
            RECORD_SET_KEY: name.encode(),
            FORMAT_KEY: TABLE_FORMAT.encode(),
        }
    )
    sink = _Sink()
    writer = pq.ParquetWriter(
        sink, schema, compression=COMPRESSION, write_page_checksum=True
    )
    if table.num_rows > 0:
        for group in _regrouped([table.cast(schema)], group_rows):
            writer.write_table(group.combine_chunks(), row_group_size=group_rows)
    writer.close()
    return sink.take()


def _load(  # noqa: PLR0913 - mirrors `_verify` with `verify`
    files: StoreFiles,
    path: PurePosixPath,
    digest: str,
    expected: TableRecord | None,
    rows: int,
    *,
    verify: bool,
) -> pa.Table | None:
    loaded = _load_with_schema(files, path, digest, expected, rows, verify=verify)
    return None if loaded is None else loaded[1]


def _load_with_schema(  # noqa: PLR0913 - mirrors `_verify` with `verify`
    files: StoreFiles,
    path: PurePosixPath,
    digest: str,
    expected: TableRecord | None,
    rows: int,
    *,
    verify: bool,
) -> tuple[Schema, pa.Table] | None:
    # Runs in a worker thread on a single open descriptor, avoiding any gap
    # between verification and reading.
    reader = files.open_reader(path)
    if reader is None:
        return None
    if expected is None:
        subject = f"the table {digest}"
    else:
        subject = f"the table of {expected.name}"
    what = f"{subject}, {describe(path)},"
    index = _Index(subject, stored=True)
    batches: list[pa.RecordBatch] = []
    with reader:
        parquet = _parquet(reader, what)
        description = _stored_description(parquet, subject)
        if expected is not None and description.sha256 != expected.schema_sha256:
            msg = (
                f"{subject} holds the schema description {description.sha256}, not"
                f" the {expected.schema_sha256} that its lock names"
            )
            raise TableUnreadableError(msg)
        _check_columns(parquet.schema_arrow, description, subject)
        name = _stored_name(parquet, subject) if expected is None else expected.name
        for batch in _batches(parquet, rows, what):
            from_thread.check_cancelled()
            if verify:
                for row in batch.to_pylist():
                    index.check(row, description)
            else:
                for record_id in batch.column(_ID).to_pylist():
                    index.follow(record_id)
            batches.append(batch)
    if verify:
        record = index.record(name, description)
        _check_verified_record(record, digest, expected, subject)
    return description, pa.Table.from_batches(batches, schema=table_schema(description))


def _verify_staged_complete(
    staged: TemporaryFile, expected: TableRecord, rows: int
) -> TableRecord:
    subject = f"the staged table of {expected.name}"
    what = f"{subject}, {describe(staged.path)},"
    index = _Index(subject, stored=True)
    parquet = _parquet(staged, what)
    description = _stored_description(parquet, subject)
    if description.sha256 != expected.schema_sha256:
        msg = (
            f"{subject} holds the schema description {description.sha256}, not"
            f" the {expected.schema_sha256} that its lock names"
        )
        raise TableUnreadableError(msg)
    _check_columns(parquet.schema_arrow, description, subject)
    for batch in _batches(parquet, rows, what):
        from_thread.check_cancelled()
        for row in batch.to_pylist():
            index.check(row, description)
    record = index.record(expected.name, description)
    _check_verified_record(record, expected.digest, expected, subject)
    return record


def _promote_staged_table(
    files: StoreFiles, staged: TemporaryFile, record: TableRecord, rows: int
) -> None:
    path = table_path(record.digest)
    with files.open_destination(path) as destination:
        if destination.existing() is not None and _reusable(files, path, record, rows):
            staged.remove()
            destination.sync()
        else:
            staged.make_durable()
            staged.place(destination)
    staged.close()


def _verify_staged_partial(
    staged: TemporaryFile,
    expected_name: str,
    expected_schema_sha256: str,
    rows: int,
) -> list[tuple[str, str, str]]:
    subject = f"the staged partial table of {expected_name}"
    what = f"{subject}, {describe(staged.path)},"
    index = _Index(subject, stored=True)
    parquet = _parquet(staged, what)
    description = _stored_description(parquet, subject)
    if description.sha256 != expected_schema_sha256:
        msg = (
            f"{subject} holds the schema description {description.sha256}, not"
            f" the {expected_schema_sha256} that its lock names"
        )
        raise TableUnreadableError(msg)
    _check_columns(parquet.schema_arrow, description, subject)
    verified_rows: list[tuple[str, str, str]] = []
    for batch in _batches(parquet, rows, what):
        from_thread.check_cancelled()
        for row in batch.to_pylist():
            index.check(row, description)
            verified_rows.append(
                (
                    str(row[_ID]),
                    str(row[_RECORD_SHA256]),
                    str(row[_LICENSE]),
                )
            )
    return verified_rows


def _reusable(
    files: StoreFiles, path: PurePosixPath, record: TableRecord, rows: int
) -> bool:
    # Whether the table stored under the record's digest verifies against
    # the record; any failure of that verification makes it a table to
    # replace, while a failure of the store goes on.
    try:
        return _verify(files, path, record.digest, record, rows) is not None
    except (IntegrityError, DataError):
        return False


def _discard_all(files: Sequence[TemporaryFile], failures: list[StoreError]) -> None:
    # Runs in a worker thread: removes each temporary file and closes it,
    # each tried even when an earlier one failed.
    for file in files:
        try:
            # A file that its rename placed is no longer in `tmp/`, and
            # `remove` refuses it as misuse; nothing is left to remove then.
            with suppress(InternalError):
                file.remove()
        except StoreError as error:
            failures.append(error)
        try:
            file.close()
        except StoreError as error:
            failures.append(error)

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the store's record-set tables: writing, reading, and verifying them.

The table store sorts a record set's rows by `_id` in byte order, in memory
up to its sort limit and in sorted runs in `tmp/` above it. It computes the
record count, both roots, and the record-set digest, and stores the table
under the digest in the four steps of ADR 0037. A table already stored under
the digest is kept when it verifies and replaced when it does not. A table
is read back in `_id` order in bounded batches, and verified against its
lock's record or its digest alone, with the codes of "The Index" in the lock
specification. These tests write tables on the system's disk in a temporary
directory and on the memory disk of `fakes.disk`, on asyncio and on trio,
plant damaged ones, and read the files back in the one Parquet read mode.
"""

import datetime as dt
import errno
import io
import os
import random
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

import anyio
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from exact_errors import raises_exactly, untyped

from fakes.disk import Fail, Hold, MemoryDisk, ScriptedDisk, Step
from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import digest
from provsnap._core.errors import (
    DataError,
    DuplicateRecordIdError,
    FloatNotFiniteError,
    IndexLockMismatchError,
    InternalError,
    InvalidDateError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    Origin,
    ProvsnapError,
    UnsortedIndexError,
    exit_code,
)
from provsnap._core.merkle import data_root, license_root, record_set_digest
from provsnap._core.records import record_sha256
from provsnap._ports import TableRecord, TableStore
from provsnap._store.disk import Access, Disk, StoreRoot, SystemDisk
from provsnap._store.errors import (
    IoFailedError,
    NoSpaceError,
    StoreUnusableError,
    TableUnreadableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.layout import TMP, TemporaryKind, table_path, temporary_name
from provsnap._store.tables import (
    BATCH_ROWS,
    FORMAT_KEY,
    RECORD_SET_KEY,
    RESERVED_FIELDS,
    ROW_GROUP_ROWS,
    SCHEMA_KEY,
    SORT_LIMIT,
    ParquetTableStore,
    table_schema,
)

SEED = 20261207
CHUNK = 512
GROUP = 4
BATCH = 3
STEP = 5
WAIT = 60.0
NAME = "demo.items"
OTHER = "demo.other"
LICENSE = "CC0-1.0"
ARTIFACT = "sha256:" + "a" * 64

DECLARED = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("mass", pa.float64()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("count", pa.int64(), nullable=False),
        pa.field("flag", pa.bool_()),
    ]
)
DESCRIPTION = describe_schema(
    DECLARED,
    {
        "_id": {"role": "key"},
        "_public_on": {
            "role": "date.public",
            "basis": "first_public",
            "bound": "exact",
            "accession": True,
        },
    },
    {"_id", "_public_on", "_public_precision", "mass", "tags"},
)
"""A record set's description: the three described reserved columns, two
hashed columns, and two that are not hashed."""


def _row(
    record_id: str, number: int, *, license_id: str = LICENSE
) -> dict[str, object]:
    public = number % 3 == 0
    row: dict[str, object] = {
        "_id": record_id,
        "_public_on": dt.date(2020, 1 + number % 12, 1) if public else None,
        "_public_precision": "month" if public else "unknown",
        "mass": number / 4,
        "tags": [f"t{number % 5}"] if number % 2 else [],
        "count": number,
        "flag": number % 2 == 0,
        "_source": "demo",
        "_release": None if number % 4 else "2026-01",
        "_artifact": ARTIFACT,
        "_license": license_id,
        "_license_rule": ["demo.rule"] if number % 2 else [],
    }
    row["_record_sha256"] = record_sha256(DESCRIPTION, row)
    return row


def _rows(count: int) -> list[dict[str, object]]:
    # Rows in a seeded shuffled order, so that the sort has work to do.
    rows = [_row(f"demo:{number:04d}", number) for number in range(count)]
    random.Random(SEED).shuffle(rows)  # noqa: S311 - a seeded order for a test
    return rows


def _batch(rows: list[dict[str, object]]) -> pa.RecordBatch:
    return pa.RecordBatch.from_pylist(rows, schema=table_schema(DESCRIPTION))


def _record(rows: list[dict[str, object]], name: str = NAME) -> TableRecord:
    # The record that the pure core computes from the rows, as a lock holds it.
    root = data_root((row["_id"], row["_record_sha256"]) for row in rows)
    licenses = license_root((row["_id"], row["_license"]) for row in rows)
    return TableRecord(
        digest=record_set_digest(root, DESCRIPTION.sha256, licenses),
        name=name,
        records=len(rows),
        schema_sha256=DESCRIPTION.sha256,
        root_sha256=root,
        license_root_sha256=licenses,
    )


def _sorted(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return sorted(rows, key=lambda row: str(row["_id"]))


def _metadata(name: str = NAME) -> dict[bytes, bytes]:
    return {
        SCHEMA_KEY: DESCRIPTION.canonical,
        RECORD_SET_KEY: name.encode(),
        FORMAT_KEY: b"1",
    }


def _parquet_bytes(
    rows: list[dict[str, object]],
    *,
    schema: pa.Schema | None = None,
    metadata: Mapping[bytes, bytes] | None = None,
) -> bytes:
    # A table's bytes written by the test, in the rows' order as given.
    arrow = schema or table_schema(DESCRIPTION)
    return _table_bytes(pa.Table.from_pylist(rows, schema=arrow), metadata)


def _table_bytes(table: pa.Table, metadata: Mapping[bytes, bytes] | None) -> bytes:
    # The bytes of an Arrow table written by the test, with page checksums.
    arrow = table.schema.with_metadata(
        dict(_metadata() if metadata is None else metadata)
    )
    sink = io.BytesIO()
    with pq.ParquetWriter(
        sink, arrow, compression="zstd", write_page_checksum=True
    ) as writer:
        writer.write_table(table, row_group_size=GROUP)
    return sink.getvalue()


def _parquet(data: bytes) -> pq.ParquetFile:
    # The one read mode, over the bytes of a stored file.
    return pq.ParquetFile(
        io.BytesIO(data), pre_buffer=False, page_checksum_verification=True
    )


def _flipped_page(data: bytes) -> bytes:
    # The last byte of the second row group's `mass` column chunk, which lies
    # in the body of its last data page, flipped.
    metadata = _parquet(data).metadata
    column = metadata.row_group(1).column(DECLARED.get_field_index("mass"))
    start = (
        column.dictionary_page_offset
        if column.has_dictionary_page
        else column.data_page_offset
    )
    at = start + column.total_compressed_size - 1
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


@dataclass
class World:
    """A disk, a directory of the user's on it, and what a test plants there."""

    disk: Disk
    base: Path
    user: int
    memory: MemoryDisk | None

    @property
    def root(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def make_directories(self, path: PurePosixPath) -> None:
        """Make the root and each directory down to `path`, each with mode 0700."""
        here = self.root
        made = [here]
        for part in path.parts:
            here /= part
            made.append(here)
        if self.memory is not None:
            self.memory.make_tree(here)
            return
        for directory in made:
            directory.mkdir(exist_ok=True)
            directory.chmod(0o700)

    def plant_file(self, path: PurePosixPath, data: bytes, mode: int = 0o444) -> None:
        """Put a regular file below the root in place of any, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_file(self.root / path, data, mode=mode)
            return
        target = self.root / path
        if target.exists():
            target.unlink()
        target.write_bytes(data)
        target.chmod(mode)

    def plant_link(self, path: PurePosixPath, target: Path) -> None:
        """Put a symbolic link below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_link(self.root / path, str(target))
            return
        (self.root / path).symlink_to(target)

    def remove(self, path: PurePosixPath) -> None:
        """Remove a file below the root."""
        if self.memory is not None:
            self.memory.remove_entry(self.root / path)
            return
        (self.root / path).unlink()

    def read(self, path: PurePosixPath) -> bytes:
        """Read a file below the root."""
        if self.memory is not None:
            return self.memory.read_file(self.root / path)
        return (self.root / path).read_bytes()

    def mode(self, path: PurePosixPath) -> int:
        """The permission bits of a file below the root."""
        if self.memory is not None:
            status = self.memory.lstat(self.root / path)
            assert status is not None
            return status.mode & 0o7777
        return (self.root / path).stat().st_mode & 0o7777

    def names(self, path: PurePosixPath) -> tuple[str, ...]:
        """The names in a directory below the root, sorted; none if it is missing."""
        if self.memory is not None:
            if self.memory.lstat(self.root / path) is None:
                return ()
            return tuple(sorted(self.memory.names(self.root / path)))
        if not (self.root / path).exists():
            return ()
        return tuple(sorted(entry.name for entry in (self.root / path).iterdir()))


@pytest.fixture(params=["system", "memory"])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    """A world on the system's disk or in memory, with the umask 022.

    Args:
        request: Which disk.
        tmp_path: The test's directory, for the system's disk.

    Yields:
        The world; a memory disk must have no descriptor left open after it.
    """
    if request.param == "system":
        previous = os.umask(0o022)
        try:
            yield World(SystemDisk(), tmp_path, os.geteuid(), None)
        finally:
            os.umask(previous)
        return
    memory = MemoryDisk()
    memory.make_tree("/home/ada")
    yield World(memory, Path("/home/ada"), memory.user, memory)
    assert memory.open_handles == 0


@pytest.fixture
def memory() -> Iterator[MemoryDisk]:
    """A memory disk with `/home/ada` made, for faults that only a fake can script.

    Yields:
        The disk; it must have no descriptor left open after the test.
    """
    disk = MemoryDisk()
    disk.make_tree("/home/ada")
    yield disk
    assert disk.open_handles == 0


def _in_memory(memory: MemoryDisk) -> World:
    return World(memory, Path("/home/ada"), memory.user, memory)


@contextmanager
def _opened(
    world: World, disk: Disk | None = None, *, chunk_size: int = CHUNK
) -> Generator[StoreFiles]:
    root = StoreRoot.open(disk or world.disk, world.root, Access(user=world.user))
    try:
        yield StoreFiles(root, random.Random(SEED), chunk_size=chunk_size)  # noqa: S311 - a seeded source for a test
    finally:
        root.close()


def _store(files: StoreFiles, sort_limit: int = SORT_LIMIT) -> ParquetTableStore:
    return ParquetTableStore(
        files, sort_limit=sort_limit, row_group_rows=GROUP, batch_rows=BATCH
    )


async def _write(
    store: ParquetTableStore,
    rows: list[dict[str, object]],
    *,
    name: str = NAME,
    step: int = STEP,
) -> TableRecord:
    async with store.open_table(name, DESCRIPTION) as writer:
        for start in range(0, len(rows), step):
            await writer.add(_batch(rows[start : start + step]))
        return await writer.finish()


async def _read(store: ParquetTableStore, record_digest: str) -> list[pa.RecordBatch]:
    async with aclosing(store.read_table(record_digest)) as batches:
        return [batch async for batch in batches]


def _created(disk: ScriptedDisk, prefix: str) -> list[str]:
    return [
        str(call.name)
        for call in disk.calls
        if call.step is Step.CREATE_FILE and str(call.name).startswith(prefix)
    ]


def _calls(disk: ScriptedDisk, step: Step, prefix: str) -> int:
    return sum(
        1
        for call in disk.calls
        if call.step is step and str(call.name).startswith(prefix)
    )


def _starts(prefix: str) -> Callable[[str], bool]:
    return lambda name: name.startswith(prefix)


def _described(path: PurePosixPath) -> str:
    return f"the store's {path.as_posix()}"


@contextmanager
def _kept(errors: list[ProvsnapError]) -> Generator[None]:
    # Keeps the error that the block raises, which goes on.
    try:
        yield
    except ProvsnapError as error:
        errors.append(error)
        raise


# The settings and the format.


def test_the_settings_are_fixed_numbers() -> None:
    """The sort limit is 256 MiB of Arrow buffers; the row counts are positive."""
    assert SORT_LIMIT == 256 * 1024 * 1024
    assert ROW_GROUP_ROWS > 0
    assert BATCH_ROWS > 0


def test_the_table_schema_holds_the_described_and_the_reserved_columns() -> None:
    """Each described column takes its type name's Arrow type and nullability."""
    schema = table_schema(DESCRIPTION)
    assert schema.names == [
        "_id",
        "_public_on",
        "_public_precision",
        "count",
        "flag",
        "mass",
        "tags",
        "_source",
        "_release",
        "_artifact",
        "_license",
        "_license_rule",
        "_record_sha256",
    ]
    assert [str(field.type) for field in schema][:7] == [
        "string",
        "date32[day]",
        "string",
        "int64",
        "bool",
        "double",
        "list<item: string>",
    ]
    assert [field.nullable for field in schema] == [
        False,
        True,
        False,
        False,
        True,
        True,
        True,
        False,
        True,
        False,
        False,
        False,
        False,
    ]
    assert schema.field("_license_rule").type == pa.list_(pa.string())
    assert tuple(schema)[7:] == RESERVED_FIELDS
    assert schema.metadata is None


def test_the_table_schema_takes_a_checked_description() -> None:
    """Misuse by provsnap's own code is a defect."""
    with raises_exactly(
        InternalError, "expected a checked schema description, not dict"
    ):
        table_schema(untyped(DESCRIPTION.description))


@pytest.mark.anyio
async def test_a_table_is_stored_read_only_in_the_table_format(world: World) -> None:
    """The file is `zstd` in row groups; its metadata holds the format's three keys."""
    rows = _rows(10)
    with _opened(world) as files:
        record = await _write(_store(files), rows)
    assert record == _record(rows)
    path = table_path(record.digest)
    assert path == PurePosixPath(
        "tables", record.digest.removeprefix("sha256:"), "records.parquet"
    )
    assert world.mode(path) == 0o444
    assert world.names(TMP) == ()
    parquet = _parquet(world.read(path))
    metadata = parquet.metadata
    stored = metadata.metadata
    assert stored[SCHEMA_KEY] == DESCRIPTION.canonical
    assert digest(stored[SCHEMA_KEY]) == record.schema_sha256
    assert stored[RECORD_SET_KEY] == NAME.encode()
    assert stored[FORMAT_KEY] == b"1"
    assert parquet.schema_arrow.remove_metadata().equals(table_schema(DESCRIPTION))
    assert [field.nullable for field in parquet.schema_arrow][7:] == [
        False,
        True,
        False,
        False,
        False,
        False,
    ]
    groups = [metadata.row_group(group) for group in range(metadata.num_row_groups)]
    assert [group.num_rows for group in groups] == [4, 4, 2]
    assert {
        group.column(column).compression
        for group in groups
        for column in range(metadata.num_columns)
    } == {"ZSTD"}


@pytest.mark.anyio
async def test_rows_are_sorted_by_id_in_byte_order(world: World) -> None:
    """Uppercase sorts before lowercase, and punctuation by its byte."""
    names = ["demo:b", "demo:B", "demo:_", "demo:~", "demo:0", "demo:a-1", "demo:a.1"]
    rows = [_row(name, number) for number, name in enumerate(names)]
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows, step=2)
        batches = await _read(store, record.digest)
    ids = [
        record_id for batch in batches for record_id in batch.column("_id").to_pylist()
    ]
    assert ids == [
        "demo:0",
        "demo:B",
        "demo:_",
        "demo:a-1",
        "demo:a.1",
        "demo:b",
        "demo:~",
    ]
    assert record == _record(rows)


@pytest.mark.anyio
async def test_the_store_satisfies_the_port(world: World) -> None:
    """The table store is the port's `TableStore`, as the engine holds it."""
    rows = _rows(3)
    with _opened(world) as files:
        store: TableStore = _store(files)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            await writer.add(_batch(rows))
            record = await writer.finish()
        assert await store.has_table(record.digest)
        assert await store.verify_table(record.digest, expected=record) == record


# The sort and its runs.


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "runs"), [(1, 8), (2_000, 4)])
async def test_sorted_runs_give_the_table_of_the_in_memory_sort(
    world: World, limit: int, runs: int
) -> None:
    """Runs of a few rows each merge into the very bytes that one sort writes."""
    rows = _rows(40)
    with _opened(world) as files:
        record = await _write(_store(files), rows)
    path = table_path(record.digest)
    sorted_in_memory = world.read(path)
    world.remove(path)
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=limit)
        assert await _write(store, rows) == record
        batches = await _read(store, record.digest)
    assert len(_created(disk, "run-")) == runs
    assert _calls(disk, Step.REMOVE, "run-") == runs
    assert world.read(path) == sorted_in_memory
    assert world.names(TMP) == ()
    assert [row for batch in batches for row in batch.to_pylist()] == _sorted(rows)


@pytest.mark.anyio
async def test_the_rows_held_after_the_last_run_join_the_merge(world: World) -> None:
    """A run is written once the limit is passed; the rest are merged with it."""
    rows = _rows(12)
    limit = _batch(rows[:STEP]).nbytes
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=limit)
        record = await _write(store, rows)
        batches = await _read(store, record.digest)
    assert record == _record(rows)
    assert len(_created(disk, "run-")) == 2
    assert [row for batch in batches for row in batch.to_pylist()] == _sorted(rows)


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [SORT_LIMIT, 1])
async def test_a_duplicate_id_is_refused_with_no_origin(
    world: World, limit: int
) -> None:
    """The caller attaches the origin; the table's temporaries are removed."""
    rows = _rows(9)
    rows.append(_row("demo:0004", 99))
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(
            DuplicateRecordIdError,
            f"the table of {NAME} has two records with one _id, in rows 5 and 6",
        ),
        _kept(errors),
    ):
        await _write(_store(files, sort_limit=limit), rows, step=2)
    (error,) = errors
    assert isinstance(error, DataError)
    assert error.origin is None
    assert error.exit_code == 4
    assert world.names(TMP) == ()
    assert world.names(PurePosixPath()) == ("tmp",)


@pytest.mark.anyio
async def test_an_empty_record_set_is_a_table_of_no_rows(world: World) -> None:
    """Its roots are the digest of no bytes, and it reads back as no batch."""
    with _opened(world) as files:
        store = _store(files)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            await writer.add(_batch([]))
            record = await writer.finish()
        assert await _read(store, record.digest) == []
        assert await store.verify_table(record.digest, expected=record) == record
    assert record == _record([])
    assert record.root_sha256 == digest(b"")
    assert record.license_root_sha256 == digest(b"")


@pytest.mark.anyio
async def test_a_batch_is_cast_to_the_table_types(world: World) -> None:
    """Narrow integers, dictionaries, views, and large strings carry their names."""
    rows = _rows(6)
    plain = _batch(rows)
    columns = {name: plain.column(name) for name in plain.schema.names}
    columns["count"] = columns["count"].cast(pa.int32())
    columns["_id"] = columns["_id"].dictionary_encode()
    columns["_source"] = columns["_source"].cast(pa.string_view())
    columns["_record_sha256"] = columns["_record_sha256"].cast(pa.large_string())
    names = list(reversed(plain.schema.names))
    batch = pa.RecordBatch.from_arrays([columns[name] for name in names], names=names)
    with _opened(world) as files:
        store = _store(files)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            await writer.add(batch)
            record = await writer.finish()
        batches = await _read(store, record.digest)
    assert record == _record(rows)
    assert [row for batch in batches for row in batch.to_pylist()] == _sorted(rows)


def _without(batch: pa.RecordBatch, name: str) -> pa.RecordBatch:
    return batch.drop_columns([name])


def _with(batch: pa.RecordBatch, name: str, array: pa.Array) -> pa.RecordBatch:
    return batch.set_column(batch.schema.get_field_index(name), name, array)


_BATCH = _batch(_rows(2))
_SUBJECT = f"the table of {NAME}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("batch", "message"),
    [
        (
            _without(_BATCH, "_license_rule"),
            f"a batch of {_SUBJECT} does not hold the table's columns",
        ),
        (
            _BATCH.append_column("extra", pa.array([1, 2])),
            f"a batch of {_SUBJECT} does not hold the table's columns",
        ),
        (
            pa.RecordBatch.from_arrays(
                [*_BATCH.columns, _BATCH.column("mass")],
                names=[*_BATCH.schema.names, "mass"],
            ),
            f"a batch of {_SUBJECT} does not hold the table's columns",
        ),
        (
            _with(_BATCH, "count", pa.array([1.0, 2.0])),
            f"the column count of a batch of {_SUBJECT} carries float64, not int",
        ),
        (
            _with(_BATCH, "count", pa.array([1, 2], pa.time32("s"))),
            f"the column count of a batch of {_SUBJECT} carries no type name, not int",
        ),
        (
            _with(_BATCH, "count", pa.array([1, 2**63], pa.uint64())),
            f"the column count of a batch of {_SUBJECT} cannot be cast to int",
        ),
        (
            _with(_BATCH, "_source", pa.array(["demo", None])),
            (
                f"the column _source of a batch of {_SUBJECT} holds a null, which"
                " it may not"
            ),
        ),
    ],
)
async def test_a_batch_that_does_not_fit_is_a_defect(
    world: World, batch: pa.RecordBatch, message: str
) -> None:
    """The engine checks each batch before the store sees it."""
    with _opened(world) as files:
        async with _store(files).open_table(NAME, DESCRIPTION) as writer:
            with raises_exactly(InternalError, message):
                await writer.add(batch)
    assert world.names(TMP) == ()


@pytest.mark.anyio
async def test_a_writing_takes_one_call_at_a_time(world: World) -> None:
    """A finished or failed writing takes no further call."""
    rows = _rows(3)
    with _opened(world) as files:
        store = _store(files)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            with raises_exactly(
                InternalError, "expected an Arrow record batch, not list"
            ):
                await writer.add(untyped(rows))
            with raises_exactly(
                InternalError,
                f"the writing of {_SUBJECT} takes no call while failed",
            ):
                await writer.finish()
        async with store.open_table(NAME, DESCRIPTION) as writer:
            await writer.add(_batch(rows))
            await writer.finish()
            with raises_exactly(
                InternalError,
                f"the writing of {_SUBJECT} takes no call while finished",
            ):
                await writer.add(_batch(rows))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("row", "error", "message"),
    [
        (
            {"_id": "Demo:1"},
            InvalidRecordIdError,
            f"{_SUBJECT} holds, in row 1, an _id that breaks its grammar",
        ),
        (
            {"_record_sha256": "sha256:00"},
            InvalidRecordValueError,
            f"{_SUBJECT} holds, in row 1, a _record_sha256 that is not a digest string",
        ),
        (
            {"_license": "no license"},
            InvalidRecordValueError,
            f"{_SUBJECT} holds, in row 1, a _license that is not a license ID",
        ),
    ],
)
async def test_an_index_value_that_breaks_its_rule_is_named_by_its_row(
    world: World,
    row: dict[str, object],
    error: type[DataError],
    message: str,
) -> None:
    """The message holds no value from the row, and the error no origin."""
    rows = [{**_row("demo:9", 9), **row}, _row("demo:a", 10)]
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(error, message),
        _kept(errors),
    ):
        await _write(_store(files), rows)
    (raised,) = errors
    assert isinstance(raised, DataError)
    assert raised.origin is None
    assert world.names(TMP) == ()


@pytest.mark.anyio
async def test_the_store_is_misused_only_by_provsnap(world: World) -> None:
    """Each wrong argument is a defect."""
    record = _record(_rows(2))
    with _opened(world) as files:
        for settings, message in (
            ({"sort_limit": 0}, "a sort limit is a whole number, 1 or more"),
            (
                {"row_group_rows": True},
                "a row group's rows is a whole number, 1 or more",
            ),
            ({"batch_rows": 1.0}, "a batch's rows is a whole number, 1 or more"),
            (
                {"close_grace": -1},
                "a cleanup's grace is a number of seconds, zero or more",
            ),
            (
                {"close_grace": float("inf")},
                "a cleanup's grace is a number of seconds, zero or more",
            ),
        ):
            with raises_exactly(InternalError, message):
                ParquetTableStore(files, **untyped(settings))
        with raises_exactly(InternalError, "expected the store's files, not str"):
            ParquetTableStore(untyped("files"))
        store = _store(files)
        with raises_exactly(InternalError, "a table's name is a record-set name"):
            async with store.open_table("items", DESCRIPTION):
                pass
        with raises_exactly(
            InternalError, "expected a checked schema description, not dict"
        ):
            async with store.open_table(NAME, untyped(DESCRIPTION.description)):
                pass
        with raises_exactly(
            InternalError,
            "a table is verified against the record of its own digest, or None",
        ):
            await store.verify_table(digest(b"x"), expected=record)
        with raises_exactly(
            InternalError,
            "a table is verified against the record of its own digest, or None",
        ):
            await store.verify_table(record.digest, expected=untyped(record.digest))
    assert world.names(TMP) == ()


# A table already stored under the digest.


@pytest.mark.anyio
async def test_a_stored_table_that_verifies_is_kept_with_its_name(world: World) -> None:
    """The new file goes; the record is named by the new writing."""
    rows = _rows(9)
    with _opened(world) as files:
        first = await _write(_store(files), rows)
    path = table_path(first.digest)
    kept = world.read(path)
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        store = _store(files)
        second = await _write(store, rows, name=OTHER)
        assert await store.verify_table(second.digest) == first
    assert second == replace(first, name=OTHER)
    assert world.read(path) == kept
    assert _calls(disk, Step.RENAME, "table-") == 0
    assert _calls(disk, Step.REMOVE, "table-") == 1
    assert world.names(TMP) == ()


type Damage = Callable[[list[dict[str, object]], bytes], bytes]
"""A damaged table, from the rows and the bytes of the table that they make."""

_DAMAGES: dict[str, Damage] = {
    "garbage": lambda _, __: b"not a table",
    "flipped": lambda _, data: _flipped_page(data),
    "truncated": lambda _, data: data[: len(data) // 2],
    "misnamed": lambda _, data: _misnamed(data),
    "_id": lambda rows, _: _not_utf8("_id")(_sorted(rows)),
    "_source": lambda rows, _: _not_utf8("_source")(_sorted(rows)),
    "unsorted": lambda rows, _: _parquet_bytes(list(reversed(_sorted(rows)))),
    "missing row": lambda rows, _: _parquet_bytes(_sorted(rows)[1:]),
}


@pytest.mark.anyio
@pytest.mark.parametrize("kind", list(_DAMAGES))
async def test_a_stored_table_that_fails_is_replaced(world: World, kind: str) -> None:
    """Any failure of the stored table is a table to replace."""
    rows = _rows(12)
    with _opened(world) as files:
        record = await _write(_store(files), rows, name=OTHER)
    path = table_path(record.digest)
    world.plant_file(path, _DAMAGES[kind](rows, world.read(path)))
    with _opened(world) as files:
        store = _store(files)
        assert await _write(store, rows) == replace(record, name=NAME)
        assert await store.verify_table(record.digest) == replace(record, name=NAME)
    parquet = _parquet(world.read(path))
    assert parquet.metadata.metadata[RECORD_SET_KEY] == NAME.encode()
    assert world.mode(path) == 0o444
    assert world.names(TMP) == ()


@pytest.mark.anyio
async def test_a_link_under_the_table_name_is_refused(world: World) -> None:
    """The store never follows a link, and the new table stays out of place."""
    rows = _rows(4)
    record = _record(rows)
    path = table_path(record.digest)
    world.plant_link(path, world.base / "elsewhere")
    with (
        _opened(world) as files,
        raises_exactly(
            StoreUnusableError,
            f"{_described(path)} is a link, which the store never follows",
        ),
    ):
        await _write(_store(files), rows)
    assert world.names(TMP) == ()


# The writing's temporaries.


@pytest.mark.anyio
async def test_leaving_the_writing_removes_its_runs(world: World) -> None:
    """An error, or no call of `finish`, leaves nothing in `tmp/`."""
    rows = _rows(10)
    disk = ScriptedDisk(world.disk)
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=1)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            await writer.add(_batch(rows[:5]))
            await writer.add(_batch(rows[5:]))
        assert world.names(TMP) == ()

        async def fail() -> None:
            async with store.open_table(NAME, DESCRIPTION) as writer:
                await writer.add(_batch(rows))
                raise LookupError

        with pytest.raises(LookupError):
            await fail()
    assert _calls(disk, Step.REMOVE, "run-") == 3
    assert world.names(TMP) == ()


@pytest.mark.anyio
async def test_a_failure_to_remove_a_run_is_raised_as_the_writing_ends(
    memory: MemoryDisk,
) -> None:
    """Each file is tried; the first failure goes on when nothing else failed."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(10)
    name = temporary_name(TemporaryKind.RUN, random.Random(SEED))  # noqa: S311 - the store's seeded source
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=1)
        disk.on(Step.REMOVE, Fail(errno.EIO), match=_starts("run-"))
        with raises_exactly(
            IoFailedError, f"the store's tmp/{name} cannot be removed (EIO)"
        ):
            async with store.open_table(NAME, DESCRIPTION) as writer:
                await writer.add(_batch(rows[:5]))
                await writer.add(_batch(rows[5:]))
        assert _calls(disk, Step.REMOVE, "run-") == 2
        assert world.names(TMP) == (name,)
        files.remove_temporaries([name])
    assert world.names(TMP) == ()


@pytest.mark.anyio
async def test_a_failure_to_close_a_run_is_raised_after_every_removal(
    memory: MemoryDisk,
) -> None:
    """The run is removed and its descriptor released; the close's error goes on."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(10)
    name = temporary_name(TemporaryKind.RUN, random.Random(SEED))  # noqa: S311 - the store's seeded source
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=1)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=_starts("run-"), after=True)
        with raises_exactly(
            IoFailedError, f"the store's tmp/{name} cannot be closed (EIO)"
        ):
            async with store.open_table(NAME, DESCRIPTION) as writer:
                await writer.add(_batch(rows[:5]))
                await writer.add(_batch(rows[5:]))
    assert world.names(TMP) == ()
    assert _calls(disk, Step.CLOSE, "run-") == 2


@pytest.mark.anyio
async def test_a_failure_to_clean_up_gives_way_to_the_writings_own_error(
    memory: MemoryDisk,
) -> None:
    """The error that ended the writing goes on in place of the cleanup's."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(10)
    rows.append(_row("demo:0001", 1))
    name = temporary_name(TemporaryKind.RUN, random.Random(SEED))  # noqa: S311 - the store's seeded source
    with _opened(world, disk) as files:
        disk.on(Step.REMOVE, Fail(errno.EIO), match=_starts("run-"))
        with raises_exactly(
            DuplicateRecordIdError,
            f"the table of {NAME} has two records with one _id, in rows 2 and 3",
        ):
            await _write(_store(files, sort_limit=1), rows)
        assert world.names(TMP) == (name,)
        files.remove_temporaries([name])


@pytest.mark.anyio
async def test_a_full_disk_at_the_table_fails_and_removes_it(
    memory: MemoryDisk,
) -> None:
    """The table's temporary file goes, and nothing has the digest's name."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(10)
    name = temporary_name(TemporaryKind.TABLE, random.Random(SEED))  # noqa: S311 - the store's seeded source
    disk.on(Step.WRITE, Fail(errno.ENOSPC), match=_starts("table-"))
    with (
        _opened(world, disk) as files,
        raises_exactly(
            NoSpaceError,
            f"the store's tmp/{name} cannot be written: the disk has no room (ENOSPC)",
        ),
    ):
        await _write(_store(files), rows)
    assert world.names(TMP) == ()
    assert world.names(PurePosixPath()) == ("tmp",)


# Cancellation.


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "prefix"), [(SORT_LIMIT, "table-"), (1, "run-")])
async def test_a_canceled_writing_stops_at_its_next_poll(
    memory: MemoryDisk, limit: int, prefix: str
) -> None:
    """The call in progress ends; no other write follows; `tmp/` is emptied.

    The held write is the first chunk of a row group's bytes, so the poll
    before each chunk that a temporary file appends is the first to see the
    cancellation.
    """
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    rows = _rows(40)
    disk.on(Step.WRITE, hold, match=_starts(prefix))
    with _opened(world, disk) as files:
        store = _store(files, sort_limit=limit)

        async def write() -> None:
            await _write(store, rows)

        async with anyio.create_task_group() as group:
            group.start_soon(write)
            assert await anyio.to_thread.run_sync(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
    assert _calls(disk, Step.WRITE, prefix) == 1
    assert _calls(disk, Step.RENAME, "table-") == 0
    assert world.names(TMP) == ()
    assert world.names(PurePosixPath()) == ("tmp",)


@pytest.mark.anyio
async def test_a_canceled_writing_takes_no_further_row_group(
    memory: MemoryDisk,
) -> None:
    """The poll before each row group sees a cancellation before the group is used.

    Each row group's bytes are one chunk, so the held write is the whole of
    the first group's. The second group repeats an `_id`, which only the
    index finds as it takes the group: past the poll, the writing would end
    with that error rather than with the cancellation.
    """
    world = _in_memory(memory)
    rows = _sorted(_rows(12))
    rows[GROUP + 1] = {**rows[GROUP + 1], "_id": rows[GROUP]["_id"]}
    with (
        _opened(world) as files,
        raises_exactly(
            DuplicateRecordIdError,
            f"the table of {NAME} has two records with one _id, in rows 5 and 6",
        ),
    ):
        await _write(_store(files), rows)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    disk.on(Step.WRITE, hold, match=_starts("table-"))
    with _opened(world, disk, chunk_size=1 << 20) as files:
        store = _store(files)

        async def write() -> None:
            await _write(store, rows)

        async with anyio.create_task_group() as group:
            group.start_soon(write)
            assert await anyio.to_thread.run_sync(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
    assert _calls(disk, Step.WRITE, "table-") == 1
    assert world.names(TMP) == ()


_MERGED = ((1, 2), (3, 5, 7, 9), (4, 6, 8, 10))
"""The rows of three sorted runs, by number, which the merge interleaves."""


@pytest.mark.anyio
async def test_a_canceled_merge_reads_no_further_run(memory: MemoryDisk) -> None:
    """The poll before each step of the merge sees a cancellation before a read.

    The merge reads each run a row at a time, from row groups of three rows.
    The held read is the second run's last, of its second row group, as the
    merge takes the table's seventh row. The third run's second row group is
    read as it takes the eighth, with the table's third row group not yet
    whole: past the poll of the merge, the writing would read it.
    """
    world = _in_memory(memory)
    source = random.Random(SEED)  # noqa: S311 - the store's seeded source
    _, held, other = (temporary_name(TemporaryKind.RUN, source) for _ in _MERGED)

    async def write(files: StoreFiles) -> None:
        store = ParquetTableStore(files, sort_limit=1, row_group_rows=3, batch_rows=1)
        async with store.open_table(NAME, DESCRIPTION) as writer:
            for numbers in _MERGED:
                rows = [_row(f"demo:{number:04d}", number) for number in numbers]
                await writer.add(_batch(rows))
            await writer.finish()

    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        await write(files)
    whole = _calls(disk, Step.READ, held)
    others = _calls(disk, Step.READ, other)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    disk.on(Step.READ, hold, nth=whole, match=held)
    seen: list[int] = []
    with _opened(world, disk) as files:

        async def canceled() -> None:
            await write(files)

        async with anyio.create_task_group() as group:
            group.start_soon(canceled)
            assert await anyio.to_thread.run_sync(lambda: hold.reached.wait(WAIT))
            seen.append(_calls(disk, Step.READ, other))
            group.cancel_scope.cancel()
            hold.release()
    assert seen == [_calls(disk, Step.READ, other)]
    assert seen[0] < others
    assert world.names(TMP) == ()


# Reading.


@pytest.mark.anyio
async def test_a_table_is_read_in_id_order_in_bounded_batches(world: World) -> None:
    """Every row comes back with every column, a few rows a batch."""
    rows = _rows(10)
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows)
        batches = await _read(store, record.digest)
    assert len(batches) > 1
    assert all(0 < batch.num_rows <= BATCH for batch in batches)
    assert all(
        batch.schema.remove_metadata().equals(table_schema(DESCRIPTION))
        for batch in batches
    )
    assert [row for batch in batches for row in batch.to_pylist()] == _sorted(rows)


@pytest.mark.anyio
async def test_a_reader_that_stops_early_closes_the_table(memory: MemoryDisk) -> None:
    """Closing the generator closes the file's descriptor."""
    world = _in_memory(memory)
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, _rows(10))
        before = memory.open_handles
        async with aclosing(store.read_table(record.digest)) as batches:
            async for batch in batches:
                assert batch.num_rows == BATCH
                assert memory.open_handles > before
                break
        assert memory.open_handles == before


@pytest.mark.anyio
async def test_a_missing_table_is_absent_or_unreadable(world: World) -> None:
    """`has_table` says no, `verify_table` returns `None`, and a read fails."""
    record = _record(_rows(2))
    with _opened(world) as files:
        store = _store(files)
        assert not await store.has_table(record.digest)
        assert await store.verify_table(record.digest) is None
        assert await store.verify_table(record.digest, expected=record) is None
        with raises_exactly(
            TableUnreadableError,
            f"the table {record.digest} is missing from the store",
        ):
            await _read(store, record.digest)
        world.make_directories(table_path(record.digest).parent)
        assert not await store.has_table(record.digest)


@pytest.mark.anyio
async def test_anything_but_a_regular_file_under_the_name_is_refused(
    world: World,
) -> None:
    """A link is never followed, and a directory is not a table."""
    record = _record(_rows(2))
    path = table_path(record.digest)
    world.plant_link(path, world.base / "elsewhere")
    with _opened(world) as files:
        store = _store(files)
        link = f"{_described(path)} is a link, which the store never follows"
        with raises_exactly(StoreUnusableError, link):
            await store.has_table(record.digest)
        with raises_exactly(StoreUnusableError, link):
            await _read(store, record.digest)
        with raises_exactly(StoreUnusableError, link):
            await store.verify_table(record.digest)
        world.remove(path)
        world.make_directories(path)
        with raises_exactly(
            StoreUnusableError, f"{_described(path)} is not a regular file"
        ):
            await store.has_table(record.digest)


# What every reader of a table checks.


def _schema_with(name: str, field: pa.Field) -> pa.Schema:
    schema = table_schema(DESCRIPTION)
    return schema.set(schema.get_field_index(name), field)


type Build = Callable[[list[dict[str, object]]], bytes]
"""The bytes of a stored file, from rows in `_id` order."""


def _misnamed(data: bytes) -> bytes:
    # The first byte of the name of the `mass` column in the schema that the
    # footer holds, made one that UTF-8 never holds. The footer has no
    # checksum, and its length and the magic number end the file.
    footer = len(data) - 8 - int.from_bytes(data[-8:-4], "little")
    at = data.index(b"mass", footer)
    return data[:at] + b"\xff" + data[at + 1 :]


def _not_utf8(column: str) -> Build:
    # The rows with the first byte of a string column's first value made one
    # that UTF-8 never holds. The library writes the string as it is, in a
    # page whose checksum passes.
    def build(rows: list[dict[str, object]]) -> bytes:
        table = pa.Table.from_pylist(rows, schema=table_schema(DESCRIPTION))
        values = [str(value).encode() for value in table.column(column).to_pylist()]
        values[0] = b"\xff" + values[0][1:]
        index = table.schema.get_field_index(column)
        array = pa.array(values, pa.binary()).view(pa.string())
        return _table_bytes(
            table.set_column(index, table.schema.field(index), array), None
        )

    return build


def _described_by(text: bytes) -> Build:
    return lambda rows: _parquet_bytes(rows, metadata={**_metadata(), SCHEMA_KEY: text})


def _with_schema(
    schema: pa.Schema, change: Mapping[str, object] | None = None
) -> Build:
    return lambda rows: _parquet_bytes(
        [{**row, **(change or {})} for row in rows], schema=schema
    )


_COLUMNS = (
    " does not hold the columns of its schema description and the table format,"
    " with their types"
)
_UNREADABLE = " holds a schema description that cannot be read"
_UNDECODABLE = "{path}, cannot be decoded"

_BAD_TABLES: list[tuple[str, Build, str]] = [
    ("garbage", lambda _: b"PAR1 not a table PAR1", _UNDECODABLE),
    ("empty", lambda _: b"", _UNDECODABLE),
    ("truncated", lambda rows: _parquet_bytes(rows)[:-12], _UNDECODABLE),
    (
        "a column name not UTF-8",
        lambda rows: _misnamed(_parquet_bytes(rows)),
        _UNDECODABLE,
    ),
    ("an _id not UTF-8", _not_utf8("_id"), _UNDECODABLE),
    ("a _source not UTF-8", _not_utf8("_source"), _UNDECODABLE),
    (
        "format 2",
        lambda rows: _parquet_bytes(rows, metadata={**_metadata(), FORMAT_KEY: b"2"}),
        " is not in table format 1",
    ),
    (
        "no format",
        lambda rows: _parquet_bytes(rows, metadata={SCHEMA_KEY: DESCRIPTION.canonical}),
        " is not in table format 1",
    ),
    (
        "no description",
        lambda rows: _parquet_bytes(rows, metadata={FORMAT_KEY: b"1"}),
        " holds no schema description",
    ),
    ("not JSON", _described_by(b'{"fields": ['), _UNREADABLE),
    ("not UTF-8", _described_by(b'{"fields": "\xff"}'), _UNREADABLE),
    ("too deep", _described_by(b"[" * 40 + b"]" * 40), _UNREADABLE),
    ("no schema", _described_by(b'{"fields": []}'), _UNREADABLE),
    (
        "not canonical",
        _described_by(DESCRIPTION.canonical.replace(b",", b", ")),
        " holds a schema description that is not canonical JSON",
    ),
    (
        "an extra column",
        _with_schema(
            table_schema(DESCRIPTION).append(pa.field("extra", pa.int64())),
            {"extra": 1},
        ),
        _COLUMNS,
    ),
    (
        "a nullable _source",
        _with_schema(_schema_with("_source", pa.field("_source", pa.string()))),
        _COLUMNS,
    ),
    (
        "a required _release",
        _with_schema(
            _schema_with("_release", pa.field("_release", pa.string(), nullable=False)),
            {"_release": "2026-01"},
        ),
        _COLUMNS,
    ),
    (
        "a narrow integer",
        _with_schema(
            _schema_with("count", pa.field("count", pa.int32(), nullable=False))
        ),
        _COLUMNS,
    ),
    (
        "another order",
        _with_schema(
            pa.schema(sorted(table_schema(DESCRIPTION), key=lambda field: field.name))
        ),
        _COLUMNS,
    ),
]
"""Each way a stored file breaks the format: its bytes, and the end of the
message after the subject."""


def _subject(operation: str, record: TableRecord) -> str:
    # A lock names the record set; without one, the table is named by its
    # digest.
    if operation == "verify":
        return f"the table of {record.name}"
    return f"the table {record.digest}"


async def _operate(
    store: ParquetTableStore, operation: str, record: TableRecord
) -> None:
    if operation == "read":
        await _read(store, record.digest)
    elif operation == "verify":
        await store.verify_table(record.digest, expected=record)
    else:
        await store.verify_table(record.digest)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("build", "ending"),
    [pytest.param(build, ending, id=kind) for kind, build, ending in _BAD_TABLES],
)
@pytest.mark.parametrize("operation", ["read", "verify", "rebuild"])
async def test_a_table_that_breaks_its_format_is_unreadable(
    world: World, build: Build, ending: str, operation: str
) -> None:
    """Each reader names the table by its record set, or by its digest without one."""
    rows = _sorted(_rows(6))
    record = _record(rows)
    path = table_path(record.digest)
    world.plant_file(path, build(rows))
    message = _subject(operation, record) + ending.format(path=f", {_described(path)}")
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(TableUnreadableError, message),
        _kept(errors),
    ):
        await _operate(_store(files), operation, record)
    assert errors[0].exit_code == 4


type Arrange = Callable[[list[dict[str, object]]], list[dict[str, object]]]
"""The stored rows, from rows in any order."""


def _out_of_order(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered = _sorted(rows)
    return [ordered[0], ordered[2], ordered[1], *ordered[3:]]


def _repeated(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered = _sorted(rows)
    return [*ordered[:3], {**ordered[3], "_id": ordered[2]["_id"]}, *ordered[4:]]


def _bad_id(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered = _sorted(rows)
    return [{**ordered[0], "_id": "Demo:0"}, *ordered[1:]]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arrange", "error", "ending"),
    [
        (
            _out_of_order,
            UnsortedIndexError,
            " is not in _id order: row 3 sorts before row 2",
        ),
        (
            _repeated,
            DuplicateRecordIdError,
            " has two records with one _id, in rows 3 and 4",
        ),
        (
            _bad_id,
            InvalidRecordIdError,
            " holds, in row 1, an _id that breaks its grammar",
        ),
    ],
)
@pytest.mark.parametrize("operation", ["read", "verify", "rebuild"])
async def test_stored_rows_that_break_the_index_carry_the_stored_origin(
    world: World,
    arrange: Arrange,
    error: type[DataError],
    ending: str,
    operation: str,
) -> None:
    """The rows are out of order, an `_id` repeats, or one breaks its grammar."""
    rows = _rows(8)
    record = _record(rows)
    world.plant_file(table_path(record.digest), _parquet_bytes(arrange(rows)))
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(error, _subject(operation, record) + ending),
        _kept(errors),
    ):
        await _operate(_store(files), operation, record)
    (raised,) = errors
    assert isinstance(raised, DataError)
    assert raised.origin is Origin.STORED
    assert exit_code(raised, Origin.STORED) == 4


@pytest.mark.anyio
async def test_no_reader_fails_on_the_informative_name(world: World) -> None:
    """A table found through a lock is read and verified whatever name it keeps."""
    rows = _sorted(_rows(5))
    record = _record(rows)
    metadata = {**_metadata(), RECORD_SET_KEY: b"Not A Name"}
    world.plant_file(table_path(record.digest), _parquet_bytes(rows, metadata=metadata))
    with _opened(world) as files:
        store = _store(files)
        batches = await _read(store, record.digest)
        assert [row for batch in batches for row in batch.to_pylist()] == rows
        assert await store.verify_table(record.digest, expected=record) == record
        with raises_exactly(
            TableUnreadableError,
            f"the table {record.digest} keeps no record-set name",
        ):
            await store.verify_table(record.digest)


# Verifying.


@pytest.mark.anyio
async def test_a_table_verifies_against_its_lock_and_its_digest(world: World) -> None:
    """With a lock, the record takes the lock's name; without, the table's."""
    rows = _rows(11)
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows, name=OTHER)
        assert await store.verify_table(record.digest) == record
        expected = replace(record, name=NAME)
        assert await store.verify_table(record.digest, expected=expected) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["read", "verify"])
async def test_a_flipped_byte_in_a_data_page_is_caught(
    world: World, operation: str
) -> None:
    """The page's checksum fails before any record is hashed: exit 4."""
    rows = _rows(12)
    with _opened(world) as files:
        record = await _write(_store(files), rows)
    path = table_path(record.digest)
    world.plant_file(path, _flipped_page(world.read(path)))
    message = f"{_subject(operation, record)}, {_described(path)}, cannot be decoded"
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(TableUnreadableError, message),
        _kept(errors),
    ):
        await _operate(_store(files), operation, record)
    assert errors[0].exit_code == 4


@pytest.mark.anyio
async def test_a_stored_hash_that_is_not_the_records_is_a_lock_mismatch(
    world: World,
) -> None:
    """Every record's hash is computed again from its stored values."""
    rows = _sorted(_rows(6))
    rows[2] = {**rows[2], "_record_sha256": digest(b"another record")}
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows)
        for operation in ("verify", "rebuild"):
            with raises_exactly(
                IndexLockMismatchError,
                f"{_subject(operation, record)} holds, in row 3, a _record_sha256"
                " that is not the hash of the record's values",
            ):
                await _operate(store, operation, record)


@pytest.mark.anyio
async def test_a_count_or_a_root_that_is_not_the_locks_is_a_lock_mismatch(
    world: World,
) -> None:
    """Each is compared with the lock's."""
    rows = _rows(7)
    other = digest(b"another root")
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows)
        for expected, message in (
            (
                replace(record, records=8),
                f"the table of {NAME} has records 7, not the 8 that its lock names",
            ),
            (
                replace(record, root_sha256=other),
                (
                    f"the table of {NAME} has the data root {record.root_sha256},"
                    f" not the {other} that its lock names"
                ),
            ),
            (
                replace(record, license_root_sha256=other),
                (
                    f"the table of {NAME} has the license root"
                    f" {record.license_root_sha256}, not the {other} that its"
                    " lock names"
                ),
            ),
        ):
            with raises_exactly(IndexLockMismatchError, message):
                await store.verify_table(record.digest, expected=expected)


@pytest.mark.anyio
async def test_a_table_under_another_digest_is_a_lock_mismatch(world: World) -> None:
    """A table moved to another record set's digest does not verify."""
    rows = _sorted(_rows(5))
    record = _record(rows)
    elsewhere = _record(rows[1:])
    world.plant_file(table_path(elsewhere.digest), _parquet_bytes(rows))
    with (
        _opened(world) as files,
        raises_exactly(
            IndexLockMismatchError,
            f"the table {elsewhere.digest} has the record-set digest"
            f" {record.digest}, not the {elsewhere.digest} that it is stored under",
        ),
    ):
        await _store(files).verify_table(elsewhere.digest)


@pytest.mark.anyio
async def test_a_description_that_is_not_the_locks_is_unreadable(world: World) -> None:
    """The stored description must be the one whose hash the lock holds."""
    rows = _rows(4)
    other = digest(b"another description")
    with _opened(world) as files:
        store = _store(files)
        record = await _write(store, rows)
        with raises_exactly(
            TableUnreadableError,
            f"the table of {NAME} holds the schema description"
            f" {DESCRIPTION.sha256}, not the {other} that its lock names",
        ):
            await store.verify_table(
                record.digest, expected=replace(record, schema_sha256=other)
            )


_BREAKS_DESCRIPTION = (
    " holds, in row 1, a record that breaks a rule of its schema description"
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "error", "ending"),
    [
        ({"mass": float("nan")}, FloatNotFiniteError, _BREAKS_DESCRIPTION),
        ({"_public_precision": "unknown"}, InvalidDateError, _BREAKS_DESCRIPTION),
        (
            {"_license": "no license"},
            InvalidRecordValueError,
            " holds, in row 1, a _license that is not a license ID",
        ),
        (
            {"_record_sha256": "sha256:00"},
            InvalidRecordValueError,
            " holds, in row 1, a _record_sha256 that is not a digest string",
        ),
    ],
)
async def test_a_stored_value_that_breaks_a_rule_carries_the_stored_origin(
    world: World,
    change: dict[str, object],
    error: type[DataError],
    ending: str,
) -> None:
    """The message names the row and holds none of its values."""
    rows = _sorted(_rows(3))
    record = _record(rows)
    rows[0] = {**rows[0], **change}
    world.plant_file(table_path(record.digest), _parquet_bytes(rows))
    errors: list[ProvsnapError] = []
    with (
        _opened(world) as files,
        raises_exactly(error, f"the table of {NAME}{ending}"),
        _kept(errors),
    ):
        await _store(files).verify_table(record.digest, expected=record)
    (raised,) = errors
    assert isinstance(raised, DataError)
    assert raised.origin is Origin.STORED


# Cancellation of a read.


def _reads(disk: ScriptedDisk) -> int:
    return sum(
        1
        for call in disk.calls
        if call.step is Step.READ and call.name == "records.parquet"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["read", "verify"])
async def test_a_canceled_read_stops_at_its_next_poll(
    memory: MemoryDisk, operation: str
) -> None:
    """The batch in progress ends; no later batch is read; the file is closed."""
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(40)
    with _opened(world, disk) as files:
        store = _store(files)
        record = await _write(store, rows)
        handles = memory.open_handles
        await _operate(store, operation, record)
        whole = _reads(disk)
        hold = Hold(timeout=WAIT)
        disk.on(Step.READ, hold, nth=whole // 2, match="records.parquet")

        async def operate() -> None:
            await _operate(store, operation, record)

        async with anyio.create_task_group() as group:
            group.start_soon(operate)
            assert await anyio.to_thread.run_sync(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
        assert whole + whole // 2 <= _reads(disk) < 2 * whole
        assert memory.open_handles == handles


# A failed read inside the Parquet library.


@pytest.mark.anyio
@pytest.mark.parametrize("at", ["opening", "last batch"])
@pytest.mark.parametrize("operation", ["read", "verify", "rebuild", "reuse"])
async def test_a_failed_read_inside_the_library_is_the_stores_error(
    memory: MemoryDisk, operation: str, at: str
) -> None:
    """The library raises the seam's error again: exit 7, and the table is kept.

    The table's first read is the library's read of the footer as it opens
    the file, and its last is a read of the last row group's pages.
    """
    world = _in_memory(memory)
    disk = ScriptedDisk(memory)
    rows = _rows(12)
    with _opened(world, disk) as files:
        store = _store(files)
        record = await _write(store, rows)
        path = table_path(record.digest)
        kept = world.read(path)

        async def operate() -> None:
            if operation == "reuse":
                await _write(store, rows)
            else:
                await _operate(store, operation, record)

        before = _reads(disk)
        await operate()
        whole = _reads(disk) - before
        nth = 1 if at == "opening" else whole
        disk.on(Step.READ, Fail(errno.EIO), nth=nth, match="records.parquet")
        errors: list[ProvsnapError] = []
        with (
            raises_exactly(IoFailedError, f"{_described(path)} cannot be read (EIO)"),
            _kept(errors),
        ):
            await operate()
        assert errors[0].exit_code == 7
    assert world.read(path) == kept
    assert world.names(TMP) == ()


@pytest.mark.anyio
@pytest.mark.parametrize("at", ["opening", "last batch"])
async def test_a_failed_read_of_a_run_inside_the_library_is_the_stores_error(
    memory: MemoryDisk, at: str
) -> None:
    """A sorted run that cannot be read ends the writing with the seam's error."""
    world = _in_memory(memory)
    rows = _rows(10)
    name = temporary_name(TemporaryKind.RUN, random.Random(SEED))  # noqa: S311 - the store's seeded source
    disk = ScriptedDisk(memory)
    with _opened(world, disk) as files:
        await _write(_store(files, sort_limit=1), rows)
    whole = _calls(disk, Step.READ, name)
    disk = ScriptedDisk(memory)
    disk.on(Step.READ, Fail(errno.EIO), nth=1 if at == "opening" else whole, match=name)
    with (
        _opened(world, disk) as files,
        raises_exactly(IoFailedError, f"the store's tmp/{name} cannot be read (EIO)"),
    ):
        await _write(_store(files, sort_limit=1), rows)
    assert world.names(TMP) == ()


# The reader by position, through which every table is read.


def test_a_file_below_the_root_is_read_by_position(world: World) -> None:
    """Reads span chunks and stop at the end of the file."""
    data = bytes(range(256)) * 5
    path = PurePosixPath("tables", "some", "file")
    world.plant_file(path, data)
    world.plant_file(PurePosixPath("loose"), b"abc")
    with _opened(world) as files:
        reader = files.open_reader(path)
        assert reader is not None
        with reader:
            assert reader.size() == len(data)
            assert reader.read_at(0, len(data)) == data
            assert reader.read_at(1000, 1000) == data[1000:]
            assert reader.read_at(len(data), 5) == b""
            assert reader.read_at(7, 0) == b""
            for offset, size in (
                (-1, 1),
                (0, -1),
                (untyped(1.0), 1),
                (0, untyped(value=True)),
            ):
                with raises_exactly(
                    InternalError,
                    "a read by position takes an offset and a size, each a whole"
                    " number",
                ):
                    reader.read_at(offset, size)
        reader.close()
        loose = files.open_reader(PurePosixPath("loose"))
        assert loose is not None
        with loose:
            assert loose.read_at(1, 10) == b"bc"
        assert files.open_reader(PurePosixPath("tables", "some", "other")) is None
        assert files.open_reader(PurePosixPath("tables", "none", "file")) is None
        for wrong in (PurePosixPath("/tables"), PurePosixPath(), untyped("loose")):
            with raises_exactly(
                InternalError, "a path below the store's root is relative, with no '..'"
            ):
                files.open_reader(wrong)


@pytest.mark.anyio
async def test_a_temporary_file_is_read_by_position(world: World) -> None:
    """A sorted run is read back as a table is."""
    data = bytes(range(200)) * 4
    with _opened(world) as files, files.create_temporary(TemporaryKind.RUN) as file:
        await anyio.to_thread.run_sync(lambda: file.append(data))
        assert file.read_at(0, len(data)) == data
        assert file.read_at(600, 500) == data[600:]
        with raises_exactly(
            InternalError,
            "a read by position takes an offset and a size, each a whole number",
        ):
            file.read_at(0, -1)
        file.remove()

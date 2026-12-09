# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the tables' checker, on stores built by hand.

Each test builds a store that holds the tables of the example lock of
"Example Locks (Informative)" in the lock specification and the blob of the
lock's pinned release file. `tablecheck.writer` writes the tables to the
record-set table format from the format's specification alone. Each test then
breaks one rule and expects the checker to report exactly that. The tests
import nothing of provsnap, as the checker does not.
"""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from oracle.example import EXAMPLE, record_set_sources, release_file
from oracle.lockv1 import (
    LockV1Error,
    RecordSetInput,
    digest,
    raw_sha256,
    read_lock,
    recompute_record_set,
    record_set_digest,
)
from tablecheck import READ_ONLY, RESERVED, SCHEMA_KEY, Rule, Violation, check_tables
from tablecheck.cli import main
from tablecheck.writer import RECORD_SET_KEY, build_table, table_metadata, write_table

LOCK: dict[str, Any] = EXAMPLE["input"]["lock"]
SOURCES = record_set_sources(EXAMPLE["computed_from"])
RELEASE = release_file(EXAMPLE["computed_from"])
ARTIFACT = "artifact chembl/chembl_37_sqlite.tar.gz"
NO_BLOB = "no blob in blobs/ holds the content that the lock pins"
ACTIVITIES = "chembl.egfr_activities"
COMPOUNDS = "pubchem.compounds"
ENTRIES = "rcsb.entries"
FILES = "rcsb.files"
TESTS = Path(__file__).resolve().parent.parent
SKIP_AS_ROOT = pytest.mark.skipif(
    os.geteuid() == 0, reason="root opens a file whatever its mode"
)


def table_hex(lock: dict[str, Any], name: str) -> str:
    """Give the 64 hexadecimal digits of a record set's digest in a lock.

    Args:
        lock: The lock.
        name: The record set's name.

    Returns:
        The digits that name its table's directory.
    """
    entries = lock["content"]["record_sets"]
    assessments = lock["licensing"]["record_sets"]
    for entry, assessment in zip(entries, assessments, strict=True):
        if entry["name"] == name:
            digest = record_set_digest(
                entry["root_sha256"],
                entry["schema_sha256"],
                assessment["license_root_sha256"],
            )
            return digest.removeprefix("sha256:")
    raise KeyError(name)


def table_path(name: str) -> str:
    """Give a record set's table's path in the store, relative to its root.

    Args:
        name: The record set's name in the example lock.

    Returns:
        `tables/<hex>/records.parquet`.
    """
    return f"tables/{table_hex(LOCK, name)}/records.parquet"


class Store:
    """A store that holds the example lock's tables and its pinned blob."""

    def __init__(self, base: Path) -> None:
        """Write the lock beside the store, and the store.

        Args:
            base: An empty directory.
        """
        self.root = base / "store"
        self.root.mkdir(mode=0o700)
        self.lock = base / "snapshot.lock"
        self.lock.write_text(json.dumps(LOCK, indent=2), encoding="utf-8")
        releases = {
            source["id"]: source["pin"]["release"]
            for source in LOCK["content"]["sources"]
        }
        self.tables = {
            name: build_table(
                name,
                source.schema,
                source.records,
                release=releases[name.partition(".")[0]],
                artifact=raw_sha256(RELEASE if name == ACTIVITIES else name.encode()),
            )
            for name, source in SOURCES.items()
        }
        for name, table in self.tables.items():
            self.write(name, table)
        self.blob(RELEASE)

    def path(self, name: str) -> Path:
        """Give a record set's table's file.

        Args:
            name: The record set's name.

        Returns:
            The file's path.
        """
        return self.root / table_path(name)

    def write(self, name: str, table: pa.Table, **options: Any) -> Path:  # noqa: ANN401 - pyarrow's options
        """Write a table in a record set's place, replacing any there.

        Args:
            name: The record set's name.
            table: The table.
            **options: Options for `pq.write_table` that replace the format's.

        Returns:
            The table's file.
        """
        path = self.path(name)
        path.unlink(missing_ok=True)
        return write_table(path, table, **options)

    def change(self, name: str, edit: Callable[[pa.Table], pa.Table]) -> Path:
        """Write a record set's table after a change.

        Args:
            name: The record set's name.
            edit: The change, given the valid table.

        Returns:
            The table's file.
        """
        return self.write(name, edit(self.tables[name]))

    def blob(self, data: bytes) -> Path:
        """Store a blob as the store does, under its raw digest.

        Args:
            data: The blob's bytes.

        Returns:
            The blob's file.
        """
        hexes = raw_sha256(data).removeprefix("sha256:")
        path = self.root / "blobs" / "sha256" / hexes[:2] / hexes[2:4] / hexes
        path.parent.mkdir(mode=0o700, parents=True)
        path.write_bytes(data)
        path.chmod(READ_ONLY)
        return path

    def check(self) -> list[Violation]:
        """Check the store's tables against the lock.

        Returns:
            Every violation.
        """
        return check_tables(self.lock, self.root)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """Give a store whose tables and blob agree with the example lock.

    Args:
        tmp_path: The test's own directory.

    Returns:
        The store.
    """
    return Store(tmp_path)


def column(
    table: pa.Table,
    name: str,
    values: pa.Array,
    *,
    nullable: bool | None = None,
) -> pa.Table:
    """Replace one column of a table, keeping its place and the metadata.

    Args:
        table: The table.
        name: The column's name.
        values: The new values, whose type becomes the column's.
        nullable: The field's new nullability, or `None` to keep it.

    Returns:
        The new table.
    """
    index = table.schema.get_field_index(name)
    field = table.schema.field(index).with_type(values.type)
    if nullable is not None:
        field = field.with_nullable(nullable)
    return table.set_column(index, field, values)


def first_row(
    table: pa.Table, name: str, value: object, arrow: pa.DataType
) -> pa.Table:
    """Replace one column's value in a table's first row.

    Args:
        table: The table.
        name: The column's name.
        value: The first row's new value.
        arrow: The column's Arrow type.

    Returns:
        The new table.
    """
    values = table.column(name).to_pylist()
    return column(table, name, pa.array([value, *values[1:]], arrow))


def summary(violations: list[Violation]) -> list[tuple[str, Rule]]:
    """Give each violation's subject and rule.

    Args:
        violations: The checker's violations.

    Returns:
        Their subjects and rules, in order.
    """
    return [(violation.subject, violation.rule) for violation in violations]


def lock_claims(name: str) -> dict[str, object]:
    """Give what the example lock says of a record set that the verifier checks.

    Args:
        name: The record set's name.

    Returns:
        Its `records`, `schema_sha256`, `root_sha256`, `license_root_sha256`,
        and `licenses`, by name.
    """
    entries = LOCK["content"]["record_sets"]
    assessments = LOCK["licensing"]["record_sets"]
    for entry, assessment in zip(entries, assessments, strict=True):
        if entry["name"] == name:
            return {
                "records": entry["records"],
                "schema_sha256": entry["schema_sha256"],
                "root_sha256": entry["root_sha256"],
                "license_root_sha256": assessment["license_root_sha256"],
                "licenses": assessment["licenses"],
            }
    raise KeyError(name)


def mismatches(
    name: str, description: object, records: list[dict[str, Any]]
) -> list[Violation]:
    """Give the verifier's mismatches for a table that holds other records.

    The blind verifier recomputes the record set from the records, and each
    value that differs from the lock's is a violation.

    Args:
        name: The record set whose place the table takes.
        description: The table's description.
        records: The table's records.

    Returns:
        The violations, sorted as the checker sorts them.
    """
    found = recompute_record_set(RecordSetInput(description, records))
    return sorted(
        Violation(
            name,
            Rule.VERIFIER,
            f"{member} is {value!r} in the lock, {found[member]!r} recomputed",
        )
        for member, value in lock_claims(name).items()
        if found[member] != value
    )


def with_first(name: str, member: str, value: object) -> list[dict[str, Any]]:
    """Give a record set's records with one value of its first row changed.

    Args:
        name: The record set's name.
        member: The value's column.
        value: The new value.

    Returns:
        The records in `_id` byte order, as the table holds them.
    """
    records = sorted(
        (dict(record) for record in SOURCES[name].records),
        key=lambda record: str(record["_id"]).encode(),
    )
    records[0][member] = value
    return records


def test_the_example_store_has_no_violation(store: Store) -> None:
    """Tables written to the format from the example lock's records pass."""
    assert store.check() == []


def test_the_path_to_the_store_and_the_lock_may_hold_a_link(
    store: Store, tmp_path: Path
) -> None:
    """The caller's own path may hold a link; only the store's inside may not."""
    (tmp_path / "linked").symlink_to(store.root)
    (tmp_path / "linked.lock").symlink_to(store.lock)
    assert check_tables(tmp_path / "linked.lock", tmp_path / "linked") == []


def test_the_record_set_name_in_the_metadata_is_informative(store: Store) -> None:
    """Another name under `provsnap.record_set` is no violation."""
    table = store.tables[ACTIVITIES]
    metadata = dict(table.schema.metadata) | {RECORD_SET_KEY: ENTRIES.encode()}
    store.write(ACTIVITIES, table.replace_schema_metadata(metadata))
    assert store.check() == []


def test_types_that_carry_a_type_name_pass(store: Store) -> None:
    """Every Arrow type that carries the described type name is that type."""

    def edit(table: pa.Table) -> pa.Table:
        ids = table.column("_id").combine_chunks()
        table = column(table, "_id", ids.cast(pa.large_string()))
        charge = table.column("charge").combine_chunks()
        table = column(table, "charge", charge.cast(pa.int8()))
        licenses = table.column("_license").combine_chunks()
        return column(table, "_license", licenses.dictionary_encode())

    store.change(COMPOUNDS, edit)
    assert store.check() == []


def test_an_empty_table_where_the_lock_has_records(store: Store) -> None:
    """A table with no row is read, and the verifier finds what it lacks."""
    store.write(ENTRIES, store.tables[ENTRIES].slice(0, 0))
    expected = mismatches(ENTRIES, SOURCES[ENTRIES].schema, [])
    assert [v.detail.split(" is ")[0] for v in expected] == [
        "license_root_sha256",
        "licenses",
        "records",
        "root_sha256",
    ]
    assert store.check() == expected


def test_a_lock_that_cannot_be_read(store: Store) -> None:
    """A missing lock is one violation, and nothing else is checked."""
    store.lock.unlink()
    assert store.check() == [
        Violation("lock", Rule.LOCK, "cannot be read: ENOENT"),
    ]


def test_a_lock_that_the_strict_reader_refuses(store: Store) -> None:
    """A lock that `read_lock` refuses is one violation with its condition."""
    store.lock.write_bytes(b"[]")
    with pytest.raises(LockV1Error) as refused:
        read_lock(b"[]")
    detail = f"the blind verifier's strict reader refuses it with {refused.value.code}"
    assert store.check() == [Violation("lock", Rule.LOCK, detail)]


def test_a_missing_store(store: Store, tmp_path: Path) -> None:
    """Without a store, every table and the pinned blob are missing."""
    missing = check_tables(store.lock, tmp_path / "nowhere")
    assert missing == sorted(
        [
            *(
                Violation(name, Rule.MISSING, "the store's root is missing")
                for name in SOURCES
            ),
            Violation(ARTIFACT, Rule.VERIFIER, NO_BLOB),
        ]
    )


def test_a_missing_table(store: Store) -> None:
    """A record set whose table is absent is reported, and only it."""
    store.path(ENTRIES).unlink()
    detail = f"its table {table_path(ENTRIES)} is missing"
    assert store.check() == [Violation(ENTRIES, Rule.MISSING, detail)]


def test_a_missing_table_directory(store: Store) -> None:
    """A record set whose table's directory is absent is reported."""
    store.path(ENTRIES).unlink()
    store.path(ENTRIES).parent.rmdir()
    detail = f"its table {table_path(ENTRIES)} is missing"
    assert store.check() == [Violation(ENTRIES, Rule.MISSING, detail)]


def test_a_linked_table(store: Store, tmp_path: Path) -> None:
    """A table that is a link is reported, though its target is a valid table."""
    path = store.path(ENTRIES)
    target = tmp_path / "elsewhere.parquet"
    target.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(target)
    detail = f"its table {table_path(ENTRIES)} is a symbolic link"
    assert store.check() == [Violation(ENTRIES, Rule.LINK, detail)]


def test_a_linked_table_directory(store: Store, tmp_path: Path) -> None:
    """A table's directory that is a link is reported, and not followed."""
    directory = store.path(ENTRIES).parent
    directory.rename(tmp_path / "moved")
    directory.symlink_to(tmp_path / "moved")
    detail = (
        f"{directory.name} on the path of its table {table_path(ENTRIES)} is a"
        " symbolic link"
    )
    assert store.check() == [Violation(ENTRIES, Rule.LINK, detail)]


def test_a_linked_tables_directory(store: Store, tmp_path: Path) -> None:
    """A `tables` that is a link is reported for every record set."""
    tables = store.root / "tables"
    tables.rename(tmp_path / "moved")
    tables.symlink_to(tmp_path / "moved")
    assert store.check() == [
        Violation(
            name,
            Rule.LINK,
            f"tables on the path of its table {table_path(name)} is a symbolic link",
        )
        for name in sorted(SOURCES)
    ]


def test_a_table_that_is_a_directory(store: Store) -> None:
    """A table's place that holds a directory is reported."""
    path = store.path(ENTRIES)
    path.unlink()
    path.mkdir()
    detail = f"its table {table_path(ENTRIES)} is not a regular file"
    assert store.check() == [Violation(ENTRIES, Rule.KIND, detail)]


def test_a_table_that_is_a_fifo(store: Store) -> None:
    """A table's place that holds a FIFO is reported, and never waited on."""
    path = store.path(ENTRIES)
    path.unlink()
    os.mkfifo(path)
    detail = f"its table {table_path(ENTRIES)} is not a regular file"
    assert store.check() == [Violation(ENTRIES, Rule.KIND, detail)]


def test_a_table_directory_that_is_a_file(store: Store) -> None:
    """A table's directory that is a file is reported."""
    directory = store.path(ENTRIES).parent
    store.path(ENTRIES).unlink()
    directory.rmdir()
    directory.write_bytes(b"")
    detail = (
        f"{directory.name} on the path of its table {table_path(ENTRIES)} is not a"
        " directory"
    )
    assert store.check() == [Violation(ENTRIES, Rule.KIND, detail)]


def test_a_table_with_another_mode(store: Store) -> None:
    """A table that is not of mode 0444 is reported, and still checked."""
    store.path(ENTRIES).chmod(0o644)
    detail = f"its table {table_path(ENTRIES)} has mode 0644, not 0444"
    assert store.check() == [Violation(ENTRIES, Rule.MODE, detail)]


@SKIP_AS_ROOT
def test_a_table_that_cannot_be_opened(store: Store) -> None:
    """A table that cannot be opened is reported, with its mode."""
    store.path(ENTRIES).chmod(0)
    path = table_path(ENTRIES)
    assert store.check() == [
        Violation(ENTRIES, Rule.MODE, f"its table {path} has mode 0000, not 0444"),
        Violation(
            ENTRIES,
            Rule.UNREADABLE,
            f"its table {path} cannot be opened or read: EACCES",
        ),
    ]


@SKIP_AS_ROOT
def test_a_table_directory_that_cannot_be_opened(store: Store) -> None:
    """A table's directory that cannot be searched is reported."""
    directory = store.path(ENTRIES).parent
    directory.chmod(0)
    try:
        violations = store.check()
    finally:
        directory.chmod(0o700)
    detail = f"its table {table_path(ENTRIES)} cannot be opened or read: EACCES"
    assert violations == [Violation(ENTRIES, Rule.UNREADABLE, detail)]


@pytest.mark.parametrize("data", [b"", b"not Parquet at all"], ids=["empty", "text"])
def test_a_table_that_is_not_parquet(store: Store, data: bytes) -> None:
    """A table that does not decode as Parquet is reported."""
    path = store.path(ENTRIES)
    path.chmod(0o600)
    path.write_bytes(data)
    path.chmod(READ_ONLY)
    detail = (
        f"its table {table_path(ENTRIES)} cannot be decoded as Parquet, or a page"
        " fails its checksum: ArrowInvalid"
    )
    assert store.check() == [Violation(ENTRIES, Rule.UNREADABLE, detail)]


def flip(path: Path, offset: int) -> None:
    """Flip every bit of one byte of a read-only file.

    Args:
        path: The file.
        offset: The byte's offset.
    """
    data = bytearray(path.read_bytes())
    data[offset] ^= 0xFF
    path.chmod(0o600)
    path.write_bytes(bytes(data))
    path.chmod(READ_ONLY)


def chunk_of(path: Path, name: str) -> tuple[int, int]:
    """Locate a column's chunk in a table's first row group.

    Args:
        path: The table's file.
        name: The column's path in the Parquet schema.

    Returns:
        The chunk's first byte and its size.
    """
    with path.open("rb") as file:
        parquet = pq.ParquetFile(
            file, pre_buffer=False, page_checksum_verification=True
        )
        group = parquet.metadata.row_group(0)
        for index in range(group.num_columns):
            chunk = group.column(index)
            if chunk.path_in_schema == name:
                start = (
                    chunk.dictionary_page_offset
                    if chunk.has_dictionary_page
                    else chunk.data_page_offset
                )
                return int(start), int(chunk.total_compressed_size)
    raise KeyError(name)


def test_a_flipped_byte_in_a_data_page(store: Store) -> None:
    """A page whose checksum fails is reported, and its records are not exported."""
    path = store.path(ENTRIES)
    start, size = chunk_of(path, "title")
    flip(path, start + size - 1)
    detail = (
        f"its table {table_path(ENTRIES)} cannot be decoded as Parquet, or a page"
        " fails its checksum: OSError"
    )
    assert store.check() == [Violation(ENTRIES, Rule.UNREADABLE, detail)]


def test_a_page_header_that_cannot_be_read(store: Store) -> None:
    """A page header that does not decode is reported, as the read is."""
    path = store.path(ENTRIES)
    start, _ = chunk_of(path, "title")
    flip(path, start)
    violations = store.check()
    assert summary(violations) == [(ENTRIES, Rule.UNREADABLE)] * 2
    assert violations[1].detail == (
        f"its table {table_path(ENTRIES)} has page headers of column title that"
        " cannot be read"
    )


def test_a_table_without_page_checksums(store: Store) -> None:
    """Each column whose pages carry no checksum is reported."""
    store.write(ENTRIES, store.tables[ENTRIES], write_page_checksum=False)
    violations = store.check()
    columns = [field.name for field in store.tables[ENTRIES].schema]
    columns[columns.index("_license_rule")] = "_license_rule.list.element"
    assert violations == sorted(
        Violation(
            ENTRIES,
            Rule.FORMAT,
            f"its table {table_path(ENTRIES)} has a page of column {name} with no"
            " checksum",
        )
        for name in columns
    )


def test_a_table_with_another_compression(store: Store) -> None:
    """Each column chunk that is not compressed with `ZSTD` is reported."""
    path = store.write(ENTRIES, store.tables[ENTRIES], compression="snappy")
    with path.open("rb") as file:
        parquet = pq.ParquetFile(
            file, pre_buffer=False, page_checksum_verification=True
        )
        group = parquet.metadata.row_group(0)
        columns = [group.column(i).path_in_schema for i in range(group.num_columns)]
    assert "_license_rule.list.element" in columns
    assert store.check() == sorted(
        Violation(
            ENTRIES,
            Rule.FORMAT,
            f"its table {table_path(ENTRIES)} compresses column {column} with"
            " SNAPPY, not ZSTD",
        )
        for column in columns
    )


@pytest.mark.parametrize(
    ("value", "shown"), [(None, "no"), (b"2", "another")], ids=["absent", "other"]
)
def test_a_table_of_another_format_version(
    store: Store, value: bytes | None, shown: str
) -> None:
    """A table without format version 1 in its metadata is reported."""
    table = store.tables[ENTRIES]
    metadata = dict(table.schema.metadata)
    del metadata[b"provsnap.table_format"]
    if value is not None:
        metadata[b"provsnap.table_format"] = value
    store.write(ENTRIES, table.replace_schema_metadata(metadata))
    detail = (
        f"its table {table_path(ENTRIES)} holds {shown} provsnap.table_format in its"
        " key-value metadata, not 1"
    )
    assert store.check() == [Violation(ENTRIES, Rule.FORMAT, detail)]


def with_description(table: pa.Table, description: bytes | None) -> pa.Table:
    """Store another description in a table's metadata.

    Args:
        table: The table.
        description: The bytes under `provsnap.schema`, or `None` for none.

    Returns:
        The new table.
    """
    metadata = dict(table.schema.metadata)
    del metadata[SCHEMA_KEY]
    if description is not None:
        metadata[SCHEMA_KEY] = description
    return table.replace_schema_metadata(metadata)


def test_a_table_without_a_description(store: Store) -> None:
    """A table with no `provsnap.schema` is reported, and its rows go unread."""
    store.change(ENTRIES, lambda table: with_description(table, None))
    detail = (
        f"its table {table_path(ENTRIES)} holds no provsnap.schema in its key-value"
        " metadata"
    )
    assert store.check() == [Violation(ENTRIES, Rule.DESCRIPTION, detail)]


@pytest.mark.parametrize(
    ("description", "code"),
    [
        (b"{", "canonical.type_mismatch"),
        (b'{"fields": []}', "schema.role_rule"),
    ],
    ids=["not-json", "refused"],
)
def test_a_description_that_the_verifier_refuses(
    store: Store, description: bytes, code: str
) -> None:
    """A stored description that the blind verifier refuses is reported."""
    store.change(ENTRIES, lambda table: with_description(table, description))
    detail = (
        f"its table {table_path(ENTRIES)} holds a description that the blind"
        f" verifier refuses with {code}"
    )
    assert store.check() == [Violation(ENTRIES, Rule.DESCRIPTION, detail)]


NOT_CANONICAL = (
    f"its table {table_path(ENTRIES)} holds a description that is not the canonical"
    " JSON of its canonical description"
)


def test_a_description_that_is_not_canonical_json(store: Store) -> None:
    """A description written with whitespace is reported, and still checked."""
    text = json.dumps(SOURCES[ENTRIES].schema, indent=1).encode()
    store.change(ENTRIES, lambda table: with_description(table, text))
    assert store.check() == [Violation(ENTRIES, Rule.DESCRIPTION, NOT_CANONICAL)]


def test_a_description_in_another_field_order_fails(store: Store) -> None:
    """Canonical JSON of a description whose fields are not sorted is refused."""
    schema = cast("dict[str, list[dict[str, object]]]", SOURCES[ENTRIES].schema)
    fields = sorted(schema["fields"], key=lambda field: str(field["name"]).encode())
    description = {**schema, "fields": fields[::-1]}
    metadata = table_metadata(ENTRIES, description, canonical=False)
    assert metadata[SCHEMA_KEY] != table_metadata(ENTRIES, description)[SCHEMA_KEY]
    store.change(ENTRIES, lambda table: with_description(table, metadata[SCHEMA_KEY]))
    assert store.check() == [Violation(ENTRIES, Rule.DESCRIPTION, NOT_CANONICAL)]


def test_the_stored_description_is_the_lock_schema(store: Store) -> None:
    """The stored bytes of every table are those whose digest is `schema_sha256`."""
    for name in SOURCES:
        with store.path(name).open("rb") as file:
            parquet = pq.ParquetFile(
                file, pre_buffer=False, page_checksum_verification=True
            )
            stored = parquet.schema_arrow.metadata[SCHEMA_KEY]
        assert digest(stored) == lock_claims(name)["schema_sha256"]


def test_a_table_that_lacks_a_reserved_column(store: Store) -> None:
    """A missing reserved column is reported, and the rows go unread."""
    store.change(ENTRIES, lambda table: table.drop_columns(["_license_rule"]))
    detail = f"its table {table_path(ENTRIES)} lacks the column _license_rule"
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


def test_a_table_that_lacks_a_described_column(store: Store) -> None:
    """A missing described column is reported."""
    store.change(ENTRIES, lambda table: table.drop_columns(["title"]))
    detail = f"its table {table_path(ENTRIES)} lacks the column title"
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


def test_a_table_with_an_extra_column(store: Store) -> None:
    """A column neither described nor reserved is reported, and the rows still read."""
    store.change(
        ENTRIES, lambda table: table.append_column("notes", pa.array(["a", "b"]))
    )
    detail = (
        f"its table {table_path(ENTRIES)} holds the column notes, which is neither"
        " described nor reserved"
    )
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


def test_a_table_with_a_column_twice(store: Store) -> None:
    """A column that the table holds twice is reported."""

    def edit(table: pa.Table) -> pa.Table:
        index = table.schema.get_field_index("title")
        return table.append_column(table.schema.field(index), table.column(index))

    store.change(ENTRIES, edit)
    detail = f"its table {table_path(ENTRIES)} holds the column title twice"
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


@pytest.mark.parametrize(
    ("name", "arrow", "carries", "expected"),
    [
        ("title", pa.large_binary(), "no type name", "string"),
        ("deposited_on", pa.string(), "the type name string", "date32"),
        ("_license_rule", pa.string(), "the type name string", "list<string>"),
        ("_source", pa.list_(pa.string()), "the type name list<string>", "string"),
    ],
    ids=["no-type-name", "described", "rules", "source"],
)
def test_a_column_of_another_type(
    store: Store, name: str, arrow: pa.DataType, carries: str, expected: str
) -> None:
    """A column whose Arrow type carries another type name is reported."""

    def edit(table: pa.Table) -> pa.Table:
        values = [None] * table.num_rows
        if pa.types.is_list(arrow):
            values = [[value] for value in table.column(name).to_pylist()]
        elif name == "_license_rule":
            values = ["a rule"] * table.num_rows
        return column(table, name, pa.array(values, arrow))

    store.change(ENTRIES, edit)
    # A list's item field is read back with the name that Parquet gives it.
    shown = str(arrow).replace("<item: ", "<element: ")
    detail = (
        f"its table {table_path(ENTRIES)} gives the column {name} the Arrow type"
        f" {shown}, which carries {carries}, not {expected}"
    )
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


@pytest.mark.parametrize(
    ("name", "nullable", "given", "said"),
    [
        ("_id", True, "nullable", "not nullable"),
        ("title", False, "not nullable", "nullable"),
        ("_release", False, "not nullable", "nullable"),
        ("_license_rule", True, "nullable", "not nullable"),
    ],
    ids=["id", "title", "release", "rules"],
)
def test_a_column_of_another_nullability(
    store: Store, name: str, *, nullable: bool, given: str, said: str
) -> None:
    """A field whose nullability differs from the description or format is reported."""

    def edit(table: pa.Table) -> pa.Table:
        values = table.column(name).combine_chunks()
        if name == "_release":
            values = pa.array(["1"] * table.num_rows)
        return column(table, name, values, nullable=nullable)

    store.change(ENTRIES, edit)
    detail = (
        f"its table {table_path(ENTRIES)} declares the column {name} {given}, but it"
        f" is {said}"
    )
    assert store.check() == [Violation(ENTRIES, Rule.COLUMN, detail)]


def test_rows_out_of_order(store: Store) -> None:
    """Rows not in ascending `_id` order are reported once, with a count."""
    store.change(COMPOUNDS, lambda table: table.take([2, 1, 0]))
    detail = (
        "an _id that sorts before the one before it: 2 rows, the first with _id"
        " 'pubchem.compound:2'"
    )
    assert store.check() == [Violation(COMPOUNDS, Rule.ORDER, detail)]


def test_a_repeated_id(store: Store) -> None:
    """A repeated `_id` is reported, and the verifier refuses the records."""
    store.change(COMPOUNDS, lambda table: table.take([0, 0, 1, 2]))
    assert store.check() == [
        Violation(
            COMPOUNDS,
            Rule.ORDER,
            "an _id equal to the one before it: 1 row, the first with _id"
            " 'pubchem.compound:10'",
        ),
        Violation(
            COMPOUNDS,
            Rule.VERIFIER,
            "the blind verifier refuses the exported records with record.duplicate_id",
        ),
    ]


def test_an_id_is_shown_with_its_escapes(store: Store) -> None:
    """A value shown in a violation is written in ASCII, with its escapes."""
    store.change(
        COMPOUNDS,
        lambda table: first_row(table, "_id", "pubchem.compound:é\n", pa.string()),
    )
    violations = store.check()
    assert summary(violations) == [
        (COMPOUNDS, Rule.ORDER),
        (COMPOUNDS, Rule.VERIFIER),
    ]
    assert violations[0].detail == (
        "an _id that sorts before the one before it: 1 row, the first with _id"
        " 'pubchem.compound:2'"
    )
    assert violations[1].detail == (
        "the blind verifier refuses the exported records with record.invalid_id"
    )


@pytest.mark.parametrize(
    ("name", "value", "finding"),
    [
        ("_source", "PubChem", "a _source that is not a source ID"),
        ("_release", "-1", "a _release that is not a release name"),
        ("_artifact", "sha256:ABC", "a _artifact that is not a digest string"),
    ],
    ids=["source", "release", "artifact"],
)
def test_a_reserved_value_that_breaks_its_rule(
    store: Store, name: str, value: str, finding: str
) -> None:
    """A reserved value outside its grammar is reported with its count."""
    store.change(COMPOUNDS, lambda table: first_row(table, name, value, pa.string()))
    detail = f"{finding}: 1 row, the first with _id 'pubchem.compound:10'"
    assert store.check() == [Violation(COMPOUNDS, Rule.VALUE, detail)]


def test_a_stored_record_hash_that_is_not_a_digest(store: Store) -> None:
    """A `_record_sha256` that is no digest is reported, and so is its mismatch."""
    store.change(
        COMPOUNDS, lambda table: first_row(table, "_record_sha256", "none", pa.string())
    )
    assert store.check() == [
        Violation(
            COMPOUNDS,
            Rule.VALUE,
            "a _record_sha256 that is not a digest string: 1 row, the first with _id"
            " 'pubchem.compound:10'",
        ),
        Violation(
            COMPOUNDS,
            Rule.VERIFIER,
            "pubchem.compound:10: stored _record_sha256 is 'none'",
        ),
    ]


def test_a_null_in_a_reserved_column(store: Store) -> None:
    """A null where the format allows none is reported, with the field's nullability."""
    store.change(
        COMPOUNDS,
        lambda table: column(
            table, "_artifact", pa.array([None, None, None], pa.string()), nullable=True
        ),
    )
    path = table_path(COMPOUNDS)
    assert store.check() == [
        Violation(
            COMPOUNDS,
            Rule.COLUMN,
            f"its table {path} declares the column _artifact nullable, but it is not"
            " nullable",
        ),
        Violation(
            COMPOUNDS,
            Rule.VALUE,
            "a null _artifact: 3 rows, the first with _id 'pubchem.compound:10'",
        ),
    ]


@pytest.mark.parametrize(
    ("rules", "finding"),
    [
        (["b", "a"], "rule IDs in _license_rule that are not sorted, each once"),
        (["a", "a"], "rule IDs in _license_rule that are not sorted, each once"),
        (["a", None], "a null rule ID in _license_rule"),
    ],
    ids=["unsorted", "repeated", "null"],
)
def test_rule_ids_that_break_their_rule(
    store: Store, rules: list[str | None], finding: str
) -> None:
    """`_license_rule` holds its rule IDs sorted, each once, and no null."""
    store.change(
        COMPOUNDS,
        lambda table: first_row(table, "_license_rule", rules, pa.list_(pa.string())),
    )
    detail = f"{finding}: 1 row, the first with _id 'pubchem.compound:10'"
    assert store.check() == [Violation(COMPOUNDS, Rule.VALUE, detail)]


def test_no_rule_ids_pass(store: Store) -> None:
    """An empty `_license_rule` is a record whose license no rule assigned."""
    store.change(
        COMPOUNDS,
        lambda table: first_row(table, "_license_rule", [], pa.list_(pa.string())),
    )
    assert store.check() == []


def test_a_string_that_is_not_utf_8(store: Store) -> None:
    """A string that Arrow's full validation refuses is reported."""

    def edit(table: pa.Table) -> pa.Table:
        offsets = pa.py_buffer(bytes([0, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0]))
        data = pa.py_buffer(b"\xff\xfe")
        titles = pa.Array.from_buffers(pa.string(), 2, [None, offsets, data])
        return column(table, "title", titles)

    store.change(ENTRIES, edit)
    detail = (
        "its table holds a value that Arrow's full validation refuses, such as a"
        " string that is not UTF-8"
    )
    assert store.check() == [Violation(ENTRIES, Rule.VALUE, detail)]


@pytest.mark.parametrize(
    ("name", "values", "code"),
    [
        ("xlogp", pa.array([float("nan"), 1.0, 2.0]), "canonical.float_not_finite"),
        (
            "_public_on",
            pa.array([3_000_000, 0, 0], pa.int32()).cast(pa.date32()),
            "canonical.date_out_of_range",
        ),
    ],
    ids=["nan", "date"],
)
def test_a_value_with_no_carrier_form(
    store: Store, name: str, values: pa.Array, code: str
) -> None:
    """A value that the record carrier cannot write is reported, and goes unverified."""
    store.change(COMPOUNDS, lambda table: column(table, name, values))
    detail = f"its table holds a value with no form in the record carrier: {code}"
    assert store.check() == [Violation(COMPOUNDS, Rule.VALUE, detail)]


def test_an_integer_outside_the_domain(store: Store) -> None:
    """An integer that Arrow holds but the lock's domain does not is refused."""
    store.change(
        COMPOUNDS,
        lambda table: column(table, "charge", pa.array([2**53, 0, 0], pa.uint64())),
    )
    detail = (
        "the blind verifier refuses the exported records with"
        " canonical.integer_out_of_domain"
    )
    assert store.check() == [Violation(COMPOUNDS, Rule.VERIFIER, detail)]


def test_a_changed_value(store: Store) -> None:
    """A value that differs from the lock's records fails the verifier."""
    store.change(
        ENTRIES, lambda table: first_row(table, "title", "Another title", pa.string())
    )
    records = with_first(ENTRIES, "title", "Another title")
    stored = store.tables[ENTRIES].column("_record_sha256")[0].as_py()
    changed = Violation(
        ENTRIES,
        Rule.VERIFIER,
        f"{records[0]['_id']}: stored _record_sha256 is {stored!r}",
    )
    root = mismatches(ENTRIES, SOURCES[ENTRIES].schema, records)
    assert [v.detail.split(" is ")[0] for v in root] == ["root_sha256"]
    assert store.check() == sorted([changed, *root])


def test_a_changed_license(store: Store) -> None:
    """A license that differs from the lock's fails the license root and counts."""
    store.change(
        ENTRIES, lambda table: first_row(table, "_license", "MIT", pa.string())
    )
    expected = mismatches(
        ENTRIES, SOURCES[ENTRIES].schema, with_first(ENTRIES, "_license", "MIT")
    )
    assert [v.detail for v in expected][1] == (
        "licenses is {'CC0-1.0': 2} in the lock, {'CC0-1.0': 1, 'MIT': 1} recomputed"
    )
    assert [v.detail.split(" is ")[0] for v in expected] == [
        "license_root_sha256",
        "licenses",
    ]
    assert store.check() == expected


def test_a_license_that_is_no_license_id(store: Store) -> None:
    """A `_license` that is no license ID is refused by the verifier."""
    store.change(
        ENTRIES, lambda table: first_row(table, "_license", "no license", pa.string())
    )
    detail = "the blind verifier refuses the exported records with record.invalid_value"
    assert store.check() == [Violation(ENTRIES, Rule.VERIFIER, detail)]


def test_a_table_under_another_digest(store: Store) -> None:
    """Another record set's table in a record set's place fails the verifier."""
    store.write(ENTRIES, store.tables[FILES])
    expected = mismatches(
        ENTRIES, SOURCES[FILES].schema, [dict(r) for r in SOURCES[FILES].records]
    )
    assert [v.detail.split(" is ")[0] for v in expected] == [
        "license_root_sha256",
        "root_sha256",
        "schema_sha256",
    ]
    description = Violation(
        ENTRIES,
        Rule.DESCRIPTION,
        f"its table {table_path(ENTRIES)} holds a description of digest"
        f" {lock_claims(FILES)['schema_sha256']}, not the record set's"
        f" schema_sha256 {lock_claims(ENTRIES)['schema_sha256']}",
    )
    assert store.check() == sorted([description, *expected])


def test_a_missing_blob(store: Store) -> None:
    """A pinned artifact with no blob in `blobs/` is reported."""
    path = store.blob(b"another blob")
    hexes = path.name
    release = store.root / "blobs" / "sha256" / hexes[:2]
    assert release.is_dir()
    for blob in (store.root / "blobs").rglob("*"):
        if blob.is_file() and blob != path:
            blob.unlink()
    assert store.check() == [Violation(ARTIFACT, Rule.VERIFIER, NO_BLOB)]


def test_a_blob_under_any_name_and_odd_entries(store: Store) -> None:
    """The pinned content is found by reading the blobs, whatever their names."""
    store.blob(b"\x1f\x8b not gzip")
    odd = store.root / "blobs" / "sha256" / "zz"
    odd.mkdir()
    (store.root / "blobs" / "sha256" / "ab").write_bytes(b"")
    assert store.check() == []


def test_blobs_that_are_not_regular_files(store: Store, tmp_path: Path) -> None:
    """A linked or unreadable blob is not read, so the pinned content is missing."""
    blob = next(path for path in (store.root / "blobs").rglob("*") if path.is_file())
    target = tmp_path / "target"
    target.write_bytes(RELEASE)
    blob.unlink()
    blob.symlink_to(target)
    assert store.check() == [Violation(ARTIFACT, Rule.VERIFIER, NO_BLOB)]
    blob.unlink()
    blob.mkdir()
    assert store.check() == [Violation(ARTIFACT, Rule.VERIFIER, NO_BLOB)]


def blob_path(path: Path, store: Store) -> str:
    """Give an entry of `blobs/` as the checker names it.

    Args:
        path: The entry.
        store: The store that holds it.

    Returns:
        Its path relative to the store's root.
    """
    return path.relative_to(store.root).as_posix()


UNREAD = "no blob that could be read in blobs/ holds the content that the lock pins"


@SKIP_AS_ROOT
def test_a_blob_that_cannot_be_opened(store: Store) -> None:
    """A blob that the check cannot open is reported, and not called absent."""
    blob = next(path for path in (store.root / "blobs").rglob("*") if path.is_file())
    blob.chmod(0)
    assert store.check() == [
        Violation(ARTIFACT, Rule.VERIFIER, UNREAD),
        Violation(
            blob_path(blob, store),
            Rule.UNREADABLE,
            "cannot be opened or read: EACCES",
        ),
    ]


@SKIP_AS_ROOT
def test_a_directory_of_blobs_that_cannot_be_opened(store: Store) -> None:
    """A directory of the blobs' fan-out that the check cannot open is reported."""
    blob = next(path for path in (store.root / "blobs").rglob("*") if path.is_file())
    directory = blob.parent
    directory.chmod(0)
    try:
        violations = store.check()
    finally:
        directory.chmod(0o700)
    assert violations == [
        Violation(ARTIFACT, Rule.VERIFIER, UNREAD),
        Violation(
            blob_path(directory, store),
            Rule.UNREADABLE,
            "cannot be opened or read: EACCES",
        ),
    ]


LIMITED = (
    "import resource, sys\n"
    "soft = int(sys.argv[3])\n"
    "_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
    "if hard != resource.RLIM_INFINITY:\n"
    "    soft = min(soft, hard)\n"
    "resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))\n"
    "from tablecheck.cli import main\n"
    "sys.exit(main(sys.argv[1:3]))\n"
)
"""The program, run with a soft limit on open files that its third argument gives."""


def test_the_blob_walk_stays_within_a_low_limit_on_open_files(store: Store) -> None:
    """Many directories of blobs before the pinned one hold no descriptor open."""
    pinned = next(path for path in (store.root / "blobs").rglob("*") if path.is_file())
    place = (pinned.parent.parent.name, pinned.parent.name)
    fan_out = [f"{number:02x}" for number in range(256)]
    before = [
        (outer, inner)
        for outer in fan_out
        for inner in fan_out
        if (outer, inner) < place
    ][:600]
    assert len(before) == 600
    for number, (outer, inner) in enumerate(before):
        data = f"blob {number}".encode()
        directory = store.root / "blobs" / "sha256" / outer / inner
        directory.mkdir(mode=0o700, parents=True)
        (directory / raw_sha256(data).removeprefix("sha256:")).write_bytes(data)
    done = subprocess.run(  # noqa: S603 - the interpreter that runs these tests
        [sys.executable, "-c", LIMITED, str(store.lock), str(store.root), "256"],
        cwd=TESTS,
        env=_program_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (
        0,
        "tablecheck: the tables have no violation\n",
        "",
    )


def test_every_reserved_column_is_in_the_writer() -> None:
    """The self-tests write the six reserved columns outside the description."""
    assert list(RESERVED) == [
        "_source",
        "_release",
        "_artifact",
        "_license",
        "_license_rule",
        "_record_sha256",
    ]


def test_the_program_on_tables_without_violations(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """The program exits with 0 and says so when the tables have no violation."""
    assert main([str(store.lock), str(store.root)]) == 0
    assert capsys.readouterr().out == "tablecheck: the tables have no violation\n"


def test_the_program_on_tables_with_violations(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """The program prints each violation and their count, and exits with 1."""
    store.path(ENTRIES).chmod(0o644)
    store.path(FILES).unlink()
    assert main([str(store.lock), str(store.root)]) == 1
    assert capsys.readouterr().out == (
        f"{ENTRIES}: mode: its table {table_path(ENTRIES)} has mode 0644, not 0444\n"
        f"{FILES}: missing: its table {table_path(FILES)} is missing\n"
        "tablecheck: 2 violations\n"
    )
    store.path(ENTRIES).chmod(READ_ONLY)
    assert main([str(store.lock), str(store.root)]) == 1
    assert capsys.readouterr().out.endswith("tablecheck: 1 violation\n")


def test_the_program_refuses_a_missing_argument(store: Store) -> None:
    """`argparse` exits with 2 for an argument that it refuses."""
    with pytest.raises(SystemExit) as exited:
        main([str(store.lock)])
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
    """`python -m tablecheck` runs from `tests/`, given only the session's path."""
    done = subprocess.run(  # noqa: S603 - the interpreter that runs these tests
        [sys.executable, "-m", "tablecheck", str(store.lock), str(store.root)],
        cwd=TESTS,
        env=_program_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (
        0,
        "tablecheck: the tables have no violation\n",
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

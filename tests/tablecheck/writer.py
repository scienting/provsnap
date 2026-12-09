# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tables written to the record-set table format, for the checker's self-tests.

The self-tests write their tables here, from the format as the engine
milestone's specification states it, and never with the code that writes a
store's tables. A table is one file, `tables/<hex>/records.parquet` of mode
0444, compressed with `ZSTD` and with a checksum in every page's header. Its
key-value metadata holds the canonical JSON of the canonical description, its
fields sorted by name, under `provsnap.schema`, beside `provsnap.record_set`
and `provsnap.table_format`. It holds the described columns and the six
reserved columns outside the description, and its rows are sorted by `_id` in
byte order. Each test then breaks one rule.
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from oracle.lockv1 import check_schema, jcs, record_sha256

from .check import FORMAT_KEY, FORMAT_VERSION, READ_ONLY, RESERVED, SCHEMA_KEY

RECORD_SET_KEY = b"provsnap.record_set"
"""The informative name of a table's record set in its key-value metadata."""

SCALARS: Mapping[str, pa.DataType] = {
    "bool": pa.bool_(),
    "int": pa.int64(),
    "float64": pa.float64(),
    "string": pa.string(),
    "date32": pa.date32(),
}
"""An Arrow type that carries each scalar type name."""


def arrow_type(type_name: str) -> pa.DataType:
    """Give an Arrow type that carries a type name.

    Args:
        type_name: One of the ten type names of the lock specification.

    Returns:
        The Arrow type.
    """
    if type_name.startswith("list<"):
        return pa.list_(SCALARS[type_name[len("list<") : -1]])
    return SCALARS[type_name]


def table_metadata(
    name: str, description: object, *, canonical: bool = True
) -> dict[bytes, bytes]:
    """Give a table's key-value metadata.

    Args:
        name: The record set's name.
        description: Its schema description.
        canonical: Whether to store the canonical description, its `fields`
            sorted by name, as the format does; `False` stores the
            description's canonical JSON with its fields in their given
            order, for a test that the checker refuses it.

    Returns:
        The description, the name, and the format's version.
    """
    stored = check_schema(description).canonical if canonical else description
    return {
        SCHEMA_KEY: jcs(stored),
        RECORD_SET_KEY: name.encode(),
        FORMAT_KEY: FORMAT_VERSION,
    }


def build_table(
    name: str,
    description: object,
    records: Sequence[Mapping[str, Any]],
    *,
    release: str | None,
    artifact: str,
) -> pa.Table:
    """Build a record set's table from its records.

    Args:
        name: The record set's name, whose first part is the source's ID.
        description: The schema description.
        records: The records as plain JSON, with dates as date strings and
            `_license` in each.
        release: The source's release, or `None` for a rolling pin.
        artifact: The digest string of the blob the records came from.

    Returns:
        The table, sorted by `_id`, with the described columns in the
        description's order, then the six reserved columns outside it, and the
        format's metadata.
    """
    schema = check_schema(description)
    ordered = sorted(records, key=lambda record: str(record["_id"]).encode())
    fields = list(schema.fields.values())
    columns: dict[str, pa.Array] = {
        field.name: pa.array(
            [_typed(field.type_name, record[field.name]) for record in ordered],
            arrow_type(field.type_name),
        )
        for field in fields
    }
    reserved: dict[str, list[object]] = {
        "_source": [name.partition(".")[0]] * len(ordered),
        "_release": [release] * len(ordered),
        "_artifact": [artifact] * len(ordered),
        "_license": [record["_license"] for record in ordered],
        "_license_rule": [[f"{name}.default"] for _ in ordered],
        "_record_sha256": [record_sha256(schema, record) for record in ordered],
    }
    arrow_fields = [
        pa.field(field.name, arrow_type(field.type_name), nullable=field.nullable)
        for field in fields
    ]
    for column, (type_name, nullable) in RESERVED.items():
        arrow_fields.append(pa.field(column, arrow_type(type_name), nullable=nullable))
        columns[column] = pa.array(reserved[column], arrow_type(type_name))
    arrow_schema = pa.schema(arrow_fields, metadata=table_metadata(name, description))
    return pa.Table.from_arrays(
        [columns[field.name] for field in arrow_fields], schema=arrow_schema
    )


def write_table(path: Path, table: pa.Table, **options: Any) -> Path:  # noqa: ANN401 - pyarrow's options
    """Write a table to the format's file, making its directory.

    Args:
        path: The table's file, which must not exist.
        table: The table.
        **options: Options for `pq.write_table` that replace the format's,
            which are `ZSTD` and page checksums.

    Returns:
        The file, with mode 0444.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    settings: dict[str, Any] = {"compression": "zstd", "write_page_checksum": True}
    pq.write_table(table, path, **(settings | options))
    path.chmod(READ_ONLY)
    return path


def _typed(type_name: str, value: object) -> object:
    # A date string becomes the day it names; every other value is Arrow's.
    if value is None:
        return None
    if type_name == "date32" and isinstance(value, str):
        return dt.date.fromisoformat(value)
    if type_name.startswith("list<") and isinstance(value, list):
        item = type_name[len("list<") : -1]
        return [_typed(item, element) for element in value]
    return value

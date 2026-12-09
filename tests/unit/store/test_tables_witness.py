# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests that the tables' witness finds no fault in the tables the store writes.

The example lock of "Example Locks (Informative)" in the lock specification
names four record sets, whose descriptions and records `tests/oracle/example.py`
gives. Each is written through `ParquetTableStore`, a row a batch in a seeded
shuffled order, in memory and through sorted runs, into a store in a fresh
temporary directory, with the pinned release file in `blobs/`. The tables'
witness, `tablecheck`, then reads every table in the one read mode, exports
its records in the record carrier, and runs the blind verifier on the lock.
The confirmation of ADR 0086 asks for this round trip, and the witness must
find no violation.
"""

import datetime as dt
import json
import os
import random
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from oracle.example import EXAMPLE, VECTORS, record_set_sources, release_file
from provsnap._core.canonical import digest
from provsnap._core.records import record_sha256
from provsnap._core.schema import Schema, parse_schema
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.files import StoreFiles
from provsnap._store.layout import blob_path
from provsnap._store.tables import SORT_LIMIT, ParquetTableStore, table_schema
from tablecheck import check_tables

SEED = 20261207
LOCK: dict[str, Any] = EXAMPLE["input"]["lock"]
"""The example lock, as plain JSON."""

RELEASE = release_file(EXAMPLE["computed_from"])
"""The bytes of the release file that the example lock pins."""

SOURCES = record_set_sources(EXAMPLE["computed_from"])
"""The descriptions and records of the example lock's record sets, by name."""


@pytest.fixture
def umask() -> Iterator[None]:
    """Set the umask 022 for the test, as a user's shell commonly has it.

    Yields:
        Nothing; the umask before the test is set again after it.
    """
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def _rows(name: str, description: Schema) -> list[dict[str, object]]:
    # The record set's records as rows of its table, with the reserved
    # columns that the engine adds: the source, its release, the release
    # file's digest, and the record's license and the rule that assigned it.
    source_id = name.partition(".")[0]
    (pin,) = (
        source["pin"]
        for source in LOCK["content"]["sources"]
        if source["id"] == source_id
    )
    types = {field.name: field.type_name for field in description.fields}
    rows: list[dict[str, object]] = []
    for record in SOURCES[name].records:
        row: dict[str, object] = {
            key: (
                dt.date.fromisoformat(value)
                if types[key] == "date32" and value is not None
                else value
            )
            for key, value in record.items()
            if key in types
        }
        row |= {
            "_source": source_id,
            "_release": pin["release"],
            "_artifact": digest(RELEASE),
            "_license": record["_license"],
            "_license_rule": [f"{name}.default"],
        }
        row["_record_sha256"] = record_sha256(description, row)
        rows.append(row)
    return rows


def _locked(name: str) -> tuple[object, ...]:
    # The record count, the description's hash, and both roots that the
    # lock names for a record set.
    (content,) = (
        entry for entry in LOCK["content"]["record_sets"] if entry["name"] == name
    )
    (licensing,) = (
        entry for entry in LOCK["licensing"]["record_sets"] if entry["name"] == name
    )
    return (
        content["records"],
        content["schema_sha256"],
        content["root_sha256"],
        licensing["license_root_sha256"],
    )


def _plant_release(root: Path) -> None:
    # The pinned release file, as a blob, in directories of mode 0700.
    path = root / blob_path(digest(RELEASE))
    here = root
    for part in path.relative_to(root).parent.parts:
        here /= part
        here.mkdir(exist_ok=True)
        here.chmod(0o700)
    path.write_bytes(RELEASE)
    path.chmod(0o444)


@pytest.mark.anyio
@pytest.mark.usefixtures("umask")
@pytest.mark.parametrize(
    "sort_limit", [SORT_LIMIT, 1], ids=["in-memory sort", "sorted runs"]
)
async def test_the_witness_finds_no_violation_in_the_tables(
    tmp_path: Path, sort_limit: int
) -> None:
    """Each record is the lock's, and the witness agrees with every table."""
    location = tmp_path / "store"
    root = StoreRoot.open(SystemDisk(), location, Access(user=os.geteuid()))
    try:
        files = StoreFiles(root, random.Random(SEED))  # noqa: S311 - a seeded source for a test
        store = ParquetTableStore(files, sort_limit=sort_limit)
        for name, source in SOURCES.items():
            description = parse_schema(VECTORS[source.schema_vector]["input"]["schema"])
            rows = _rows(name, description)
            random.Random(SEED).shuffle(rows)  # noqa: S311 - a seeded order for a test
            async with store.open_table(name, description) as writer:
                for row in rows:
                    batch = pa.RecordBatch.from_pylist(
                        [row], schema=table_schema(description)
                    )
                    await writer.add(batch)
                record = await writer.finish()
            assert record.name == name
            assert (
                record.records,
                record.schema_sha256,
                record.root_sha256,
                record.license_root_sha256,
            ) == _locked(name)
    finally:
        root.close()
    _plant_release(location)
    lock = tmp_path / "snapshot.lock"
    lock.write_text(json.dumps(LOCK, indent=2), encoding="utf-8")
    assert check_tables(lock, location) == []

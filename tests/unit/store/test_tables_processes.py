# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests that a process which reads a table exits cleanly.

Reads of Parquet from memory that Python owns, or from a Python file
object, with Arrow's own threads, aborted or hung some processes as they
exited. The table store reads in one mode, which never did. In this test,
thirty fresh child processes each read a stored table once through
`provsnap._store.tables` and exit, and every one must exit 0 within ten
seconds. One set of children reads through `read_table` under anyio. The
other runs the store's own read on its main thread with no event loop, and
exits as soon as the read ends, as the processes that faulted did. Whether
a read in another mode faults at the exit depends on the timing and on what
the read leaves alive, so the Parquet-read guard of `tests/_guards/parquet.py`
is what holds the store to its one mode. The suite runs on each Python that
the gate covers, so the children run on each of them too. A child inherits
the session's network guard through its `sitecustomize.py`.
"""

import os
import random
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pyarrow as pa
import pytest

from provsnap._core.arrow_types import describe_schema
from provsnap._core.records import record_sha256
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.files import StoreFiles
from provsnap._store.tables import ParquetTableStore, table_schema

CHILDREN = 30
"""The child processes that read the table, one read each."""

AT_ONCE = 6
"""The most children that run at the same time."""

LIMIT = 10.0
"""The seconds within which each child must have exited."""

ROWS = 5_000
"""The rows of the table that the children read."""

SEED = 20261207

DESCRIPTION = describe_schema(
    pa.schema(
        [
            pa.field("_id", pa.string(), nullable=False),
            pa.field("_public_on", pa.date32()),
            pa.field("_public_precision", pa.string(), nullable=False),
            pa.field("mass", pa.float64()),
            pa.field("label", pa.string()),
        ]
    ),
    {
        "_id": {"role": "key"},
        "_public_on": {
            "role": "date.public",
            "basis": "first_public",
            "bound": "exact",
            "accession": True,
        },
    },
    {"_id", "_public_on", "_public_precision", "mass", "label"},
)

CHILD = """\
import os
import random
import sys
from pathlib import Path

import anyio

from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.files import StoreFiles
from provsnap._store.tables import ParquetTableStore


async def main() -> None:
    root = StoreRoot.open(SystemDisk(), Path(sys.argv[1]), Access(user=os.geteuid()))
    try:
        store = ParquetTableStore(StoreFiles(root, random.Random(0)))
        rows = 0
        async for batch in store.read_table(sys.argv[2]):
            rows += batch.num_rows
    finally:
        root.close()
    print(rows)


anyio.run(main)
"""
"""The program of a child that reads the table at the root and digest it is
given through `read_table`, whose worker threads read the batches."""

MAIN_THREAD_CHILD = """\
import os
import random
import sys
from pathlib import Path

from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.files import StoreFiles
from provsnap._store.layout import table_path
from provsnap._store.tables import BATCH_ROWS, _Reading


def main() -> int:
    root = StoreRoot.open(SystemDisk(), Path(sys.argv[1]), Access(user=os.geteuid()))
    try:
        files = StoreFiles(root, random.Random(0))
        subject = f"the table {sys.argv[2]}"
        reading = _Reading.open(files, table_path(sys.argv[2]), subject, BATCH_ROWS)
        try:
            rows = 0
            while (batch := reading.next_batch()) is not None:
                rows += batch.num_rows
        finally:
            reading.close()
    finally:
        root.close()
    return rows


print(main())
"""
"""The program of a child that runs the store's own read of the table, the
calls that `read_table` makes in its worker threads, on its main thread with
no event loop, and exits as soon as the read ends."""

PROGRAMS = {"anyio": CHILD, "main thread": MAIN_THREAD_CHILD}
"""The children's programs, by the shape of their read."""


def _row(number: int) -> dict[str, object]:
    row: dict[str, object] = {
        "_id": f"demo:{number:05d}",
        "_public_on": None,
        "_public_precision": "unknown",
        "mass": number * 1.5,
        "label": f"item {number % 97}",
        "_source": "demo",
        "_release": None,
        "_artifact": "sha256:" + "a" * 64,
        "_license": "CC0-1.0",
        "_license_rule": [],
    }
    row["_record_sha256"] = record_sha256(DESCRIPTION, row)
    return row


def _write_table(root: Path) -> str:
    # Writes the table on the system's disk, and returns its digest.
    rows = [_row(number) for number in range(ROWS)]
    batch = pa.RecordBatch.from_pylist(rows, schema=table_schema(DESCRIPTION))

    async def write() -> str:
        opened = StoreRoot.open(SystemDisk(), root, Access(user=os.geteuid()))
        try:
            files = StoreFiles(opened, random.Random(SEED))  # noqa: S311 - a seeded source for a test
            async with ParquetTableStore(files).open_table(
                "demo.items", DESCRIPTION
            ) as writer:
                await writer.add(batch)
                record = await writer.finish()
        finally:
            opened.close()
        return record.digest

    return anyio.run(write)


def _start(program: str, root: Path, digest: str) -> subprocess.Popen[str]:
    # The command is this interpreter running one of the fixed programs above.
    return subprocess.Popen(  # noqa: S603 - see the comment above
        [sys.executable, "-c", program, str(root), digest],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _outcomes(program: str, root: Path, digest: str) -> list[tuple[int, str, str]]:
    # Each child's exit code, output, and error output, a few children at a
    # time; one that has not exited within the limit fails the test.
    outcomes: list[tuple[int, str, str]] = []
    for first in range(0, CHILDREN, AT_ONCE):
        count = min(AT_ONCE, CHILDREN - first)
        children = [_start(program, root, digest) for _ in range(count)]
        deadline = time.monotonic() + LIMIT
        try:
            for child in children:
                left = max(deadline - time.monotonic(), 0.0)
                output, errors = child.communicate(timeout=left)
                outcomes.append((child.returncode, output, errors))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
    return outcomes


@pytest.mark.parametrize("program", list(PROGRAMS))
def test_thirty_processes_each_read_a_table_and_exit_cleanly(
    tmp_path: Path, program: str
) -> None:
    """Every child prints the table's row count and exits 0 within the limit."""
    root = tmp_path / "store"
    digest = _write_table(root)
    outcomes = _outcomes(PROGRAMS[program], root, digest)
    assert len(outcomes) == CHILDREN
    assert outcomes == [(0, f"{ROWS}\n", "")] * CHILDREN

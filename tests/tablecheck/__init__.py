# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An independent checker of a store's record-set tables, the tables' witness.

A checker that shared code with the table store would share its mistakes, so
three rules keep it independent, as they keep the blind verifier of locks in
`tests/oracle/` and the store checker in `tests/storecheck/` (ADR 0016):

- It uses pyarrow, the Python standard library, and the blind verifier,
  which is itself the standard library only.
- It is written from the engine milestone's specification, the lock
  specification, and the decision records, without reading the code that
  writes or reads the tables.
- It never imports provsnap, directly or through another module of
  `tests/`, which the layering guard of `tests/_guards/layering.py` checks.

It reads Parquet in the engine's one read mode alone, which the Parquet-read
guard of `tests/_guards/parquet.py` checks: `pq.ParquetFile` over a file
object with `pre_buffer=False` and `page_checksum_verification=True`, and
`iter_batches` with `use_threads=False`.

`check_tables` reads the tables that a lock's record sets name and exports
each record set in "The Record Carrier" in the lock specification. It runs
the blind verifier on the lock, the exported record sets, and the pinned
artifacts that it finds in `blobs/`, and returns every `Violation`; a test
asserts that the list is empty. The same check runs as a program, with the
directory `tests/` on the import path:

```console
$ python -m tablecheck snapshot.lock ~/.local/share/provsnap/store
```

It prints each violation on a line and exits with 0 when there is none,
with 1 when there is one or more, and with 2 for an argument it refuses.
A disagreement between the checker and the tables is a finding against one
of them, or against the specification of the table format.
"""

from .carrier import carrier_lines
from .check import (
    COMPRESSION,
    FORMAT_KEY,
    FORMAT_VERSION,
    READ_ONLY,
    RECORDS,
    RESERVED,
    SCHEMA_KEY,
    TABLES,
    Rule,
    Violation,
    check_tables,
)
from .pages import Page, PageError, read_pages

__all__ = [
    "COMPRESSION",
    "FORMAT_KEY",
    "FORMAT_VERSION",
    "READ_ONLY",
    "RECORDS",
    "RESERVED",
    "SCHEMA_KEY",
    "TABLES",
    "Page",
    "PageError",
    "Rule",
    "Violation",
    "carrier_lines",
    "check_tables",
    "read_pages",
]

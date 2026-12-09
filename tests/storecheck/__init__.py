# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An independent checker of a store directory, the store's witness.

A checker that shared code with the store would share its mistakes, so
three rules keep it independent, as they keep the blind verifier of locks
in `tests/oracle/` (ADR 0016):

- It uses the Python standard library, and the blind verifier's gzip
  decoder and record-set digest, which are themselves the standard library
  only.
- It is written from the store's design and decision records, without
  reading the store's code.
- It never imports provsnap, which the layering guard of
  `tests/_guards/layering.py` checks (ADR 0083).

`check_store` reads a store at rest and returns every `Violation`; a test
asserts that the list is empty. The same check runs as a program, with the
directory `tests/` on the import path:

```console
$ python -m storecheck ~/.local/share/provsnap/store --temporary partial
```

It prints each violation on a line and exits with 0 when there is none,
with 1 when there is one or more, and with 2 for an argument it refuses.
A disagreement between the checker and the store is a finding against one
of them, or against the store's design.
"""

from .check import (
    BLOB_COLUMNS,
    BLOB_TABLE,
    ENCODING_COLUMNS,
    ENCODING_TABLE,
    PARTIAL_COLUMNS,
    PARTIAL_TABLE,
    RECORD_SET_COLUMNS,
    RECORD_SET_TABLE,
    REVALIDATION_COLUMNS,
    REVALIDATION_TABLE,
    ROWS_VERSION,
    SNAPSHOT_COLUMNS,
    SNAPSHOT_RECORD_SET_COLUMNS,
    SNAPSHOT_RECORD_SET_TABLE,
    SNAPSHOT_TABLE,
    Rule,
    Temporary,
    Violation,
    check_store,
)

__all__ = [
    "BLOB_COLUMNS",
    "BLOB_TABLE",
    "ENCODING_COLUMNS",
    "ENCODING_TABLE",
    "PARTIAL_COLUMNS",
    "PARTIAL_TABLE",
    "RECORD_SET_COLUMNS",
    "RECORD_SET_TABLE",
    "REVALIDATION_COLUMNS",
    "REVALIDATION_TABLE",
    "ROWS_VERSION",
    "SNAPSHOT_COLUMNS",
    "SNAPSHOT_RECORD_SET_COLUMNS",
    "SNAPSHOT_RECORD_SET_TABLE",
    "SNAPSHOT_TABLE",
    "Rule",
    "Temporary",
    "Violation",
    "check_store",
]

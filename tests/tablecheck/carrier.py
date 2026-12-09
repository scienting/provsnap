# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Write the rows of a record-set table in the lock specification's record carrier.

"The Record Carrier" in the lock specification is the form in which a
verifier receives a record set's records: JSON Lines in UTF-8, one object
per record with a member for every described column and `_license`. Each
value takes the JSON form that "The Mapping" in the lock specification gives
it.
This module writes those lines from Arrow record batches, column by column,
directed by each column's declared type name and never by the value:

- `bool`, `int`, and `string` values, and null, are written as JSON writes
  them, and a dictionary-encoded string is written as its value.
- A `float64` is written in the form of "Numbers" in the lock specification,
  which the carrier's writer should use.
- A `date32` is written as its date string.
- A list is written as an array of its elements' forms.

A value that has no form, such as NaN or a date outside the calendar, raises
the blind verifier's error with the condition that the mapping gives it. So
the witness reports it instead of writing a line that a reader would take
for another value. Every other value is written as the table holds it,
and the blind verifier judges it.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import pyarrow as pa

from oracle.lockv1 import format_date, format_float

LICENSE = "_license"
RECORD_HASH = "_record_sha256"
CARRIED_RESERVED = (LICENSE, RECORD_HASH)
"""The reserved columns outside the description that each line carries:
`_license`, which the carrier requires, and `_record_sha256`, which a
verifier compares with the hash it recomputes."""

_DATES = frozenset({"date32", "list<date32>"})
_DAYS = {"date32": pa.int32(), "list<date32>": pa.list_(pa.int32())}


@dataclass(frozen=True, slots=True)
class _Token:
    """A JSON number token, written as its text."""

    text: str


def carrier_lines(batch: pa.RecordBatch, types: Mapping[str, str]) -> list[bytes]:
    """Write one batch of a table's rows as carrier lines.

    Args:
        batch: The rows, with every column that `types` names and the
            reserved columns `_license` and `_record_sha256`.
        types: Each described column's type name, by its name.

    Returns:
        One line for each row, in the batch's order, each ended by a
        linefeed.

    Raises:
        LockV1Error: `canonical.float_not_finite` for NaN or an infinity, and
            `canonical.date_out_of_range` for a day outside the calendar.
    """
    columns: dict[str, list[object]] = {}
    for name, type_name in types.items():
        column = batch.column(name)
        if type_name in _DATES:
            # A day count is written as its date string, whatever date the
            # interpreter's own calendar could hold.
            column = column.cast(_DAYS[type_name])
        columns[name] = [_form(type_name, value) for value in column.to_pylist()]
    for name in CARRIED_RESERVED:
        columns[name] = batch.column(name).to_pylist()
    names = sorted(columns)
    return [
        _line({name: columns[name][row] for name in names})
        for row in range(batch.num_rows)
    ]


def _form(type_name: str, value: object) -> object:
    if value is None:
        return None
    if type_name.startswith("list<") and isinstance(value, list):
        item = type_name[len("list<") : -1]
        return [_form(item, element) for element in value]
    if type_name == "float64" and isinstance(value, float):
        return _Token(format_float(value))
    if type_name == "date32" and type(value) is int:
        return format_date(value)
    return value


def _line(record: Mapping[str, object]) -> bytes:
    members = ",".join(
        f"{_json(name)}:{_json(value)}" for name, value in record.items()
    )
    return f"{{{members}}}\n".encode()


def _json(value: object) -> str:
    if isinstance(value, _Token):
        return value.text
    if isinstance(value, Sequence) and not isinstance(value, str):
        return f"[{','.join(_json(item) for item in value)}]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)

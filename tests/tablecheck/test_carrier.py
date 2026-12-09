# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the record carrier's writer, against the blind verifier's reader."""

import math
from typing import Any

import pyarrow as pa
import pytest

from oracle.lockv1 import (
    LockV1Error,
    RecordSetInput,
    check_schema,
    read_json_lines,
    recompute_record_set,
)
from tablecheck import carrier_lines
from tablecheck.writer import build_table

FIELDS: list[dict[str, Any]] = [
    {"name": "_id", "type": "string", "nullable": False, "hashed": True, "role": "key"},
    {
        "name": "_public_on",
        "type": "date32",
        "nullable": True,
        "hashed": True,
        "role": "date.public",
        "basis": "a test's own date",
        "bound": "exact",
        "accession": False,
    },
    {
        "name": "_public_precision",
        "type": "string",
        "nullable": False,
        "hashed": True,
        "role": None,
    },
    *(
        {
            "name": name,
            "type": type_name,
            "nullable": True,
            "hashed": True,
            "role": None,
        }
        for name, type_name in [
            ("flag", "bool"),
            ("count", "int"),
            ("mass", "float64"),
            ("label", "string"),
            ("day", "date32"),
            ("flags", "list<bool>"),
            ("counts", "list<int>"),
            ("masses", "list<float64>"),
            ("labels", "list<string>"),
            ("days", "list<date32>"),
        ]
    ),
]
DESCRIPTION = {"fields": FIELDS}
TYPES = {field["name"]: field["type"] for field in FIELDS}
RECORDS: list[dict[str, Any]] = [
    {
        "_id": "test.record:1",
        "_public_on": "2020-01-31",
        "_public_precision": "day",
        "flag": True,
        "count": -(2**53) + 1,
        "mass": -0.0,
        "label": 'caf\u00e9 "quoted" \\ \n\u2028',
        "day": "0001-01-01",
        "flags": [False, True],
        "counts": [2**53 - 1, 0],
        "masses": [0.1, 1e21, 5e-324, 22.9],
        "labels": ["", "\U0001f600"],
        "days": ["9999-12-31", "1970-01-01"],
        "_license": "CC0-1.0",
    },
    {
        "_id": "test.record:2",
        "_public_on": None,
        "_public_precision": "unknown",
        "flag": None,
        "count": None,
        "mass": None,
        "label": None,
        "day": None,
        "flags": [],
        "counts": None,
        "masses": [],
        "labels": None,
        "days": [],
        "_license": "LicenseRef-test",
    },
]


def lines(table: pa.Table) -> list[bytes]:
    """Write every batch of a table as carrier lines.

    Args:
        table: The table.

    Returns:
        The lines.
    """
    return [
        line for batch in table.to_batches() for line in carrier_lines(batch, TYPES)
    ]


def test_every_type_name_round_trips_through_the_verifier() -> None:
    """The verifier reads every exported value as the record it came from."""
    table = build_table(
        "test.records",
        DESCRIPTION,
        RECORDS,
        release=None,
        artifact="sha256:" + "0" * 64,
    )
    found = recompute_record_set(
        RecordSetInput(DESCRIPTION, read_json_lines(b"".join(lines(table))))
    )
    expected = recompute_record_set(RecordSetInput(DESCRIPTION, RECORDS))
    assert found["problems"] == []
    assert {key: found[key] for key in expected if key != "problems"} == {
        key: value for key, value in expected.items() if key != "problems"
    }


def test_the_forms_of_numbers_and_dates() -> None:
    """Floats take the shortest form, -0.0 is 0, and days are date strings."""
    table = build_table(
        "test.records",
        DESCRIPTION,
        RECORDS,
        release=None,
        artifact="sha256:" + "0" * 64,
    )
    first = lines(table)[0].decode()
    assert '"mass":0,' in first
    assert '"masses":[0.1,1e+21,5e-324,22.9]' in first
    assert '"day":"0001-01-01"' in first
    assert '"days":["9999-12-31","1970-01-01"]' in first
    assert '"label":"caf\u00e9 \\"quoted\\" \\\\ \\n\u2028"' in first
    assert first.endswith("}\n")
    assert check_schema(DESCRIPTION).fields.keys() <= TYPES.keys()


def test_members_are_the_described_columns_license_and_record_hash() -> None:
    """Each line holds the described columns, `_license`, and `_record_sha256`."""
    table = build_table(
        "test.records", DESCRIPTION, RECORDS, release="1", artifact="sha256:" + "0" * 64
    )
    (record, _) = read_json_lines(b"".join(lines(table)))
    assert isinstance(record, dict)
    assert sorted(record) == sorted([*TYPES, "_license", "_record_sha256"])


def test_a_dictionary_of_strings_is_written_as_its_values() -> None:
    """A dictionary-encoded string column is written as its strings."""
    batch = pa.record_batch(
        {
            "label": pa.array(["a", None, "a"]).dictionary_encode(),
            "_license": ["CC0-1.0"] * 3,
            "_record_sha256": ["sha256:" + "1" * 64] * 3,
        }
    )
    written = carrier_lines(batch, {"label": "string"})
    assert written[0].startswith(b'{"_license":"CC0-1.0","_record_sha256":')
    assert [line.split(b',"label":')[1] for line in written] == [
        b'"a"}\n',
        b"null}\n",
        b'"a"}\n',
    ]


@pytest.mark.parametrize(
    ("type_name", "values", "message"),
    [
        ("float64", pa.array([math.nan]), "canonical.float_not_finite: nan"),
        ("float64", pa.array([-math.inf]), "canonical.float_not_finite: -inf"),
        (
            "list<float64>",
            pa.array([[1.0, math.inf]], pa.list_(pa.float64())),
            "canonical.float_not_finite: inf",
        ),
        (
            "date32",
            pa.array([-800_000], pa.int32()).cast(pa.date32()),
            "canonical.date_out_of_range: -800000",
        ),
        (
            "list<date32>",
            pa.array([[3_000_000]], pa.list_(pa.int32())).cast(pa.list_(pa.date32())),
            "canonical.date_out_of_range: 3000000",
        ),
    ],
    ids=["nan", "infinity", "list-infinity", "date", "list-date"],
)
def test_a_value_with_no_form(type_name: str, values: pa.Array, message: str) -> None:
    """A value that the carrier cannot write raises the verifier's condition."""
    batch = pa.record_batch(
        {
            "value": values,
            "_license": ["CC0-1.0"],
            "_record_sha256": ["sha256:" + "1" * 64],
        }
    )
    with pytest.raises(LockV1Error) as caught:
        carrier_lines(batch, {"value": type_name})
    assert type(caught.value) is LockV1Error
    assert str(caught.value) == message

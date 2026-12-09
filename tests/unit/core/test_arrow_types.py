# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Arrow types that carry each type name, and declared descriptions.

Covers "The Type Vocabulary", "The Description", and "Field Attributes" in the
lock specification (`docs/spec/lock-v1.md`).
"""

import subprocess
import sys
from collections.abc import Mapping

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.arrow_types import describe_schema, type_name_of
from provsnap._core.canonical import JsonValue
from provsnap._core.errors import (
    DuplicateColumnNameError,
    InternalError,
    InvalidColumnNameError,
    InvalidFieldError,
    ProvsnapError,
    RoleRuleError,
)
from provsnap._core.schema import parse_schema

RESERVED = [
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32()),
    pa.field("_public_precision", pa.string(), nullable=False),
]
"""The three described reserved columns, as a declared schema holds them."""

ROLES: dict[str, Mapping[str, JsonValue]] = {
    "_id": {"role": "key"},
    "_public_on": {
        "role": "date.public",
        "basis": "first_public",
        "bound": "exact",
        "accession": True,
    },
}
"""The roles of the reserved columns, with the members of `date.public`."""

HASHED = frozenset({"_id", "_public_on", "_public_precision"})
"""The reserved columns, which are hashed."""


@pytest.mark.parametrize(
    ("arrow_type", "name"),
    [
        (pa.bool_(), "bool"),
        (pa.int16(), "int"),
        (pa.uint8(), "int"),
        (pa.float64(), "float64"),
        (pa.large_string(), "string"),
        (pa.dictionary(pa.int16(), pa.string_view()), "string"),
        (pa.date32(), "date32"),
        (pa.list_(pa.bool_()), "list<bool>"),
        (pa.list_(pa.float64()), "list<float64>"),
        (pa.list_(pa.large_string()), "list<string>"),
    ],
)
def test_an_arrow_type_carries_its_type_name(
    arrow_type: pa.DataType, name: str
) -> None:
    """Widths, offsets, and dictionary encoding do not matter."""
    assert type_name_of(arrow_type) == name


@pytest.mark.parametrize(
    "arrow_type",
    [
        pa.list_(pa.int32(), 2),
        pa.list_view(pa.int32()),
        pa.map_(pa.string(), pa.int32()),
        pa.time32("s"),
        pa.duration("s"),
        pa.large_binary(),
        pa.uuid(),
        pa.list_(pa.dictionary(pa.int8(), pa.int32())),
        pa.dictionary(pa.int8(), pa.binary()),
    ],
)
def test_other_arrow_types_are_outside_the_vocabulary(arrow_type: pa.DataType) -> None:
    """Fixed-size lists, list views, maps, times, and extensions are refused."""
    message = f"the Arrow type {arrow_type} is outside the type vocabulary"
    with raises_exactly(InvalidFieldError, message):
        type_name_of(arrow_type)


def test_type_name_of_takes_only_arrow_types() -> None:
    """A type name in text is a defect in the caller."""
    with raises_exactly(InternalError, "expected an Arrow data type, not str"):
        type_name_of(untyped("int64"))


@pytest.mark.parametrize("name", ["item", "element", "my item", "a: b<c", ""])
def test_the_name_of_a_list_item_field_never_matters(name: str) -> None:
    """Any name is accepted, the empty one included, with either nullability."""
    for nullable in (True, False):
        field = pa.field(name, pa.int64(), nullable=nullable)
        assert type_name_of(pa.list_(field)) == "list<int>"


def test_a_description_is_derived_from_a_declaration() -> None:
    """A column gives its name, type name, and nullability; the declaration the rest."""
    schema = pa.schema(
        [
            pa.field("mass", pa.float64()),
            *RESERVED,
            pa.field(
                "item",
                pa.dictionary(pa.int8(), pa.large_string()),
                nullable=False,
            ),
            pa.field("counts", pa.list_(pa.int16()), nullable=False),
        ]
    )
    roles = {**ROLES, "mass": {"role": "property", "unit": "Da", "method": "sum"}}
    described = describe_schema(schema, roles, HASHED | {"item", "mass"})
    expected: JsonValue = {
        "fields": [
            {"name": "_id", "type": "string", "nullable": False, "hashed": True}
            | {"role": "key"},
            {"name": "_public_on", "type": "date32", "nullable": True, "hashed": True}
            | dict(ROLES["_public_on"]),
            {
                "name": "_public_precision",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "counts",
                "type": "list<int>",
                "nullable": False,
                "hashed": False,
                "role": None,
            },
            {
                "name": "item",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "mass",
                "type": "float64",
                "nullable": True,
                "hashed": True,
                "role": "property",
                "unit": "Da",
                "method": "sum",
            },
        ]
    }
    assert described == parse_schema(expected)
    assert described.description == expected


def test_a_role_never_overrides_a_member_that_every_field_has() -> None:
    """Name, type, nullability, and hashing come from the schema and the hashed set."""
    schema = pa.schema([*RESERVED, pa.field("mass", pa.int64())])
    roles: dict[str, Mapping[str, JsonValue]] = {
        **ROLES,
        "mass": {
            "role": "property",
            "unit": "Da",
            "method": "sum",
            "name": "other",
            "type": "string",
            "nullable": False,
            "hashed": True,
        },
    }
    fields = describe_schema(schema, roles, HASHED).description["fields"]
    assert isinstance(fields, list)
    (field,) = [
        field
        for field in fields
        if isinstance(field, dict) and field["role"] == "property"
    ]
    assert field == {
        "name": "mass",
        "type": "int",
        "nullable": True,
        "hashed": False,
        "role": "property",
        "unit": "Da",
        "method": "sum",
    }


def test_a_description_needs_an_arrow_schema() -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected an Arrow schema, not list"):
        describe_schema(untyped(RESERVED), ROLES, HASHED)


@pytest.mark.parametrize(
    ("roles", "hashed"),
    [
        ({**ROLES, "mass": {"role": "key"}}, HASHED),
        (ROLES, HASHED | {"mass"}),
    ],
)
def test_a_declaration_names_only_columns_of_its_schema(
    roles: Mapping[str, Mapping[str, JsonValue]], hashed: frozenset[str]
) -> None:
    """A role or a hashed column with no column is a defect in the caller."""
    with raises_exactly(
        InternalError, "a role or a hashed column names no column of the schema"
    ):
        describe_schema(pa.schema(RESERVED), roles, hashed)


@pytest.mark.parametrize(
    ("columns", "roles", "error", "message"),
    [
        (
            [pa.field("t", pa.time32("s"))],
            {},
            InvalidFieldError,
            "the Arrow type time32[s] is outside the type vocabulary",
        ),
        (
            [pa.field("_record_sha256", pa.string())],
            {},
            InvalidColumnNameError,
            (
                "_record_sha256 is reserved: a description holds no column that"
                " starts with _ except _id, _public_on, and _public_precision"
            ),
        ),
        (
            [pa.field("item", pa.string()), pa.field("item", pa.int64())],
            {},
            DuplicateColumnNameError,
            "two columns are named 'item'",
        ),
        (
            [pa.field("mass", pa.date32())],
            {"mass": {"role": "property", "unit": "Da", "method": "sum"}},
            RoleRuleError,
            "mass: the role property allows no date32",
        ),
        (
            [pa.field("mass", pa.float64())],
            {"mass": {"role": "property", "unit": "Da"}},
            InvalidFieldError,
            "mass: the members of the field do not fit the role 'property'",
        ),
        (
            [pa.field("mass", pa.float64())],
            {"mass": {"unit": "Da", "method": "sum"}},
            InvalidFieldError,
            "mass: the members of the field do not fit the role None",
        ),
        (
            [pa.field("mass", pa.float64())],
            {"mass": {"role": "property", "unit": "", "method": "sum"}},
            InvalidFieldError,
            "mass: unit must be a non-empty string, not ''",
        ),
    ],
)
def test_a_description_that_a_reader_refuses_is_refused(
    columns: list[pa.Field],
    roles: dict[str, Mapping[str, JsonValue]],
    error: type[ProvsnapError],
    message: str,
) -> None:
    """The derived description goes through `parse_schema`, with its errors."""
    with raises_exactly(error, message):
        describe_schema(pa.schema([*RESERVED, *columns]), {**ROLES, **roles}, HASHED)


NEEDS_ID = (
    "the schema needs exactly one field _id, with type string, nullable False,"
    " hashed True, and role key"
)


@pytest.mark.parametrize(
    ("columns", "roles", "hashed", "message"),
    [
        (
            RESERVED[:2],
            ROLES,
            HASHED - {"_public_precision"},
            (
                "the schema needs exactly one field _public_precision, with type"
                " string, nullable False, hashed True, and role None"
            ),
        ),
        (
            RESERVED,
            {"_id": ROLES["_id"]},
            HASHED,
            (
                "the schema needs exactly one field _public_on, with type date32,"
                " nullable True, hashed True, and role date.public"
            ),
        ),
        (RESERVED, ROLES, HASHED - {"_id"}, NEEDS_ID),
        (
            [RESERVED[0].with_nullable(nullable=True), *RESERVED[1:]],
            ROLES,
            HASHED,
            NEEDS_ID,
        ),
    ],
)
def test_the_reserved_columns_are_checked_as_a_reader_checks_them(
    columns: list[pa.Field],
    roles: dict[str, Mapping[str, JsonValue]],
    hashed: frozenset[str],
    message: str,
) -> None:
    """A missing, unhashed, nullable, or role-less reserved column is refused."""
    with raises_exactly(RoleRuleError, message):
        describe_schema(pa.schema(columns), roles, hashed)


def test_the_digest_modules_do_not_load_pyarrow() -> None:
    """The digest modules import neither this module nor the adapters' types."""
    modules = ", ".join(
        f"provsnap._core.{name}"
        for name in ("artifacts", "canonical", "json_text", "merkle", "records")
    )
    script = f"import sys, {modules}; print('pyarrow' in sys.modules)"
    result = subprocess.run(  # noqa: S603 - this interpreter, with a fixed script
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        check=True,
        text=True,
    )
    assert result.stdout == "False\n"

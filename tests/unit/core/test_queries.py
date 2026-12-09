# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the query record sets of the `chembl` source.

Covers "Options of the Built-in Sources" in the lock specification
(`docs/spec/lock-v1.md`).
"""

from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

from provsnap._core.canonical import JsonValue
from provsnap._core.dates import parse_window
from provsnap._core.errors import (
    ColumnMismatchError,
    DateOutOfRangeError,
    DuplicateColumnNameError,
    IntegerOutOfDomainError,
    InvalidColumnNameError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    RoleRuleError,
    TypeMismatchError,
)
from provsnap._core.filters import SrcIdFilter
from provsnap._core.model import freeze_object, validation_message
from provsnap._core.queries import (
    Query,
    QueryRows,
    check_query_record,
    key_column_problem,
    public_year_problem,
    query_description,
    query_record_id,
    query_schema,
    query_standard_values,
    select_rows,
    standard_fields,
)

ACTIVITY_COLUMNS: list[dict[str, JsonValue]] = [
    {
        "name": "activity_id",
        "type": "int",
        "nullable": False,
        "hashed": True,
        "role": None,
    },
    {
        "name": "standard_relation",
        "type": "string",
        "nullable": True,
        "hashed": True,
        "role": None,
    },
    {
        "name": "standard_value",
        "type": "float64",
        "nullable": True,
        "hashed": True,
        "role": None,
    },
    {"name": "year", "type": "int", "nullable": True, "hashed": True, "role": None},
]
"""The declared columns of the query of the example lock, from
"Example Locks (Informative)" in the lock specification."""

ACTIVITY_SCHEMA = (
    "sha256:cf1bc0bff3489906b0bd6784d36d5b0f03663e3728ea433687771d027423f3c1"
)
"""The schema hash of `chembl.egfr_activities` in the lock example."""


def _query(**changes: object) -> dict[str, Any]:
    value: dict[str, Any] = {
        "name": "egfr_activities",
        "sql": "SELECT 1",
        "id_prefix": "chembl.activity",
        "key": ["activity_id"],
        "public_year": "year",
        "source_column": None,
        "sources": {"exclude": None, "include": None},
        "columns": [dict(column) for column in ACTIVITY_COLUMNS],
    }
    value.update(changes)
    return value


PAIR = QueryRows(
    id_prefix="demo.pair",
    key=("molregno", "target"),
    public_year="year",
    source_column=None,
    sources=SrcIdFilter(exclude=None, include=None),
)
"""The members of a query that decide its rows, with no source filter."""


def _message(value: object) -> str:
    with pytest.raises(ValidationError) as caught:
        Query.model_validate(value)
    return validation_message(caught.value, "query")


def test_the_standard_fields_of_a_query_record_set() -> None:
    """The three fields exactly as the lock specification writes them.

    `_id`, a lower-bound `_public_on` that is not an accession date, and
    `_public_precision`.
    """
    assert standard_fields() == [
        {
            "name": "_id",
            "type": "string",
            "nullable": False,
            "hashed": True,
            "role": "key",
        },
        {
            "name": "_public_on",
            "type": "date32",
            "nullable": True,
            "hashed": True,
            "role": "date.public",
            "basis": "publication year of the source document",
            "bound": "lower_bound",
            "accession": False,
        },
        {
            "name": "_public_precision",
            "type": "string",
            "nullable": False,
            "hashed": True,
            "role": None,
        },
    ]


def test_the_standard_fields_are_a_fresh_copy() -> None:
    """Changing one copy changes no other."""
    first = standard_fields()
    untyped(first[0])["name"] = "changed"
    assert untyped(standard_fields()[0])["name"] == "_id"


def test_the_description_is_the_standard_fields_and_the_columns() -> None:
    """A copy of each declared column follows the three standard fields."""
    column = dict(ACTIVITY_COLUMNS[0])
    description = query_description([column])
    assert description == {"fields": [*standard_fields(), column]}
    column["name"] = "changed"
    assert untyped(description["fields"])[3]["name"] == "activity_id"


def test_the_schema_hash_of_the_lock_example() -> None:
    """The declared columns of the example give its record set's schema hash."""
    assert query_schema(ACTIVITY_COLUMNS).sha256 == ACTIVITY_SCHEMA


def test_columns_that_break_the_schema_rules_are_refused_with_their_codes() -> None:
    """A declared `_id` is a second column of that name."""
    column = {"name": "_id", "type": "int", "nullable": False, "hashed": True}
    with raises_exactly(
        InvalidColumnNameError,
        "_x is reserved: a description holds no column that starts with _ except"
        " _id, _public_on, and _public_precision",
    ):
        query_schema([{**column, "name": "_x", "role": None}])
    with raises_exactly(DuplicateColumnNameError, "two columns are named '_id'"):
        query_schema([{**column, "role": None}])
    with raises_exactly(
        RoleRuleError,
        "the schema needs exactly one field _id, with type string, nullable"
        " False, hashed True, and role key",
    ):
        query_schema([{**column, "name": "k", "role": "key", "type": "string"}])


COLUMNS_BY_NAME = {str(column["name"]): column for column in ACTIVITY_COLUMNS}


@pytest.mark.parametrize(
    ("change", "fits"),
    [
        ({}, True),
        ({"type": "string"}, True),
        ({"type": "float64"}, False),
        ({"type": "list<int>"}, False),
        ({"nullable": True}, False),
        ({"hashed": False}, False),
    ],
)
def test_a_key_column_is_a_hashed_non_null_int_or_string(
    change: dict[str, JsonValue],
    fits: bool,  # noqa: FBT001 - a test parameter
) -> None:
    """Each of the three conditions on a key column is needed."""
    columns = {"k": {**COLUMNS_BY_NAME["activity_id"], "name": "k", **change}}
    problem = key_column_problem("k", columns)
    expected = None if fits else "'k' is not a hashed, non-null int or string column"
    assert problem == expected


def test_a_key_column_is_declared() -> None:
    """A name that no column has is not a key column."""
    problem = key_column_problem("assay", COLUMNS_BY_NAME)
    assert problem == "'assay' is not a hashed, non-null int or string column"


@pytest.mark.parametrize(
    ("public_year", "problem"),
    [
        (None, None),
        ("year", None),
        ("activity_id", None),
        ("standard_value", "public_year 'standard_value' is not a declared int column"),
        ("published", "public_year 'published' is not a declared int column"),
    ],
)
def test_the_year_is_null_or_a_declared_int_column(
    public_year: str | None, problem: str | None
) -> None:
    """Any declared `int` column, nullable or not, may give the year."""
    assert public_year_problem(public_year, COLUMNS_BY_NAME) == problem


def test_the_id_follows_the_sorted_key() -> None:
    """The order of the mapping does not matter: names sort in byte order."""
    assert query_record_id("demo.pair", {"target": "a b", "molregno": 17}) == (
        "demo.pair:17/a%20b"
    )
    assert query_record_id("demo.pair", {"b": 2, "a_2": 1, "a": 0}) == (
        "demo.pair:0/1/2"
    )


def test_the_id_components_are_checked() -> None:
    """A bad name, a bad value, and a bad whole are each refused."""
    with raises_exactly(
        InvalidColumnNameError,
        "'Target' is not a column name: a-z or _, then up to 63 of a-z, 0-9, _",
    ):
        query_record_id("demo.pair", {"Target": "x"})
    with raises_exactly(
        TypeMismatchError, "expected an integer or a string, not float"
    ):
        query_record_id("demo.pair", {"x": 1.5})
    with raises_exactly(
        IntegerOutOfDomainError,
        "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1",
    ):
        query_record_id("demo.pair", {"x": 2**53})
    with raises_exactly(InvalidRecordIdError, "an _id component is empty"):
        query_record_id("demo.pair", {"x": ""})
    with raises_exactly(
        InvalidRecordIdError,
        "'Demo:1' is not an _id: at most 255 ASCII characters, a prefix of a-z,"
        " 0-9, ., _, -, a colon, and printable characters with no space",
    ):
        query_record_id("Demo", {"x": 1})


def test_the_standard_values_of_a_row() -> None:
    """A year gives January 1 with the precision year."""
    row = {"molregno": 17, "target": "CHEMBL203", "year": 2019}
    values = query_standard_values("demo.pair", ["molregno", "target"], "year", row)
    assert values == {
        "_id": "demo.pair:17/CHEMBL203",
        "_public_on": "2019-01-01",
        "_public_precision": "year",
    }


@pytest.mark.parametrize(("public_year", "year"), [(None, 2019), ("year", None)])
def test_no_year_gives_no_date(public_year: str | None, year: int | None) -> None:
    """A null year, or no year column, gives the precision unknown."""
    row = {"k": 1, "year": year}
    values = query_standard_values("demo.pair", ["k"], public_year, row)
    assert values == {
        "_id": "demo.pair:1",
        "_public_on": None,
        "_public_precision": "unknown",
    }


@pytest.mark.parametrize(("year", "date"), [(1, "0001-01-01"), (9999, "9999-01-01")])
def test_the_first_and_last_years(year: int, date: str) -> None:
    """Years 1 and 9999 are inside the range, and written with four digits."""
    values = query_standard_values("demo.x", ["k"], "year", {"k": 1, "year": year})
    assert values["_public_on"] == date


@pytest.mark.parametrize("year", [0, -1, 10000])
def test_a_year_out_of_range_is_refused(year: int) -> None:
    """A year outside 1 to 9999 has no `date32` value."""
    with raises_exactly(DateOutOfRangeError, "a publication year lies from 1 to 9999"):
        query_standard_values("demo.x", ["k"], "year", {"k": 1, "year": year})


@pytest.mark.parametrize(
    ("year", "kind"), [("2019", "str"), (2019.0, "float"), (True, "bool")]
)
def test_a_year_is_an_integer(year: object, kind: str) -> None:
    """A year of another type is a mismatch, never converted."""
    with raises_exactly(TypeMismatchError, f"expected an integer year, not {kind}"):
        query_standard_values("demo.x", ["k"], "year", {"k": 1, "year": year})


@pytest.mark.parametrize("missing", ["k", "year"])
def test_a_row_has_its_key_and_year_columns(missing: str) -> None:
    """A row without a column it needs is refused, naming the column."""
    row = {"k": 1, "year": 2019}
    del row[missing]
    with raises_exactly(ColumnMismatchError, f"the row lacks the column {missing!r}"):
        query_standard_values("demo.x", ["k"], "year", row)


def _record(**changes: object) -> dict[str, object]:
    record: dict[str, object] = {
        "_id": "demo.pair:17/CHEMBL203",
        "_public_on": 17897,
        "_public_precision": "year",
        "molregno": 17,
        "target": "CHEMBL203",
        "year": 2019,
    }
    record.update(changes)
    return record


def test_a_record_that_agrees_with_its_columns_passes() -> None:
    """Its _id, date, and precision follow from its own columns."""
    check_query_record(PAIR, _record())
    check_query_record(
        PAIR, _record(year=None, _public_on=None, _public_precision="unknown")
    )


@pytest.mark.parametrize(
    ("changes", "name"),
    [
        ({"_id": "demo.pair:CHEMBL203/17"}, "_id"),
        ({"_public_on": 18262}, "_public_on"),
        ({"_public_on": None}, "_public_on"),
        ({"_public_precision": "day"}, "_public_precision"),
    ],
)
def test_a_record_that_disagrees_is_refused(
    changes: dict[str, object], name: str
) -> None:
    """Each standard value is checked on its own."""
    with raises_exactly(
        InvalidRecordValueError, f"{name} does not follow from the query's columns"
    ):
        check_query_record(PAIR, _record(**changes))


@pytest.mark.parametrize("missing", ["_id", "_public_on", "_public_precision"])
def test_a_record_has_its_standard_columns(missing: str) -> None:
    """A record without a standard column is refused, naming it."""
    record = _record()
    del record[missing]
    with raises_exactly(ColumnMismatchError, f"the row lacks the column {missing!r}"):
        check_query_record(PAIR, record)


def test_the_query_of_the_lock_example() -> None:
    """A declaration that holds, with its schema hash."""
    query = Query.model_validate(_query())
    assert query.key == ("activity_id",)
    assert query.schema_sha256 == ACTIVITY_SCHEMA


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"name": "Egfr"},
            "name: String should match pattern '^[a-z][a-z0-9_]{0,63}$'",
        ),
        ({"sql": ""}, "sql: String should have at least 1 character"),
        (
            {"id_prefix": "Chembl"},
            "id_prefix: String should match pattern '^[a-z0-9][a-z0-9._-]{0,63}$'",
        ),
        ({"key": []}, "key: the array needs at least 1 element(s), and has 0"),
        (
            {"key": ["year", "activity_id"]},
            "key: the array is not sorted in byte order, or has a repeat",
        ),
        (
            {"key": ["activity_id", "activity_id"]},
            "key: the array is not sorted in byte order, or has a repeat",
        ),
        (
            {"key": ["year"]},
            "query: key: 'year' is not a hashed, non-null int or string column",
        ),
        (
            {"public_year": "standard_value"},
            "query: public_year 'standard_value' is not a declared int column",
        ),
        (
            {"public_year": "Year"},
            "public_year: String should match pattern '^[a-z_][a-z0-9_]{0,63}$'",
        ),
        (
            {"columns": list(reversed(ACTIVITY_COLUMNS))},
            "columns: the array is not sorted by name, or has a repeat",
        ),
        (
            {"columns": [{**ACTIVITY_COLUMNS[0], "name": "_activity"}]},
            (
                "columns[0]: a declared column is a field object whose name does not"
                " start with _"
            ),
        ),
        (
            {"columns": [{"type": "int"}]},
            (
                "columns[0]: a declared column is a field object whose name does not"
                " start with _"
            ),
        ),
        (
            {"columns": [{**ACTIVITY_COLUMNS[0], "unit": 1}]},
            (
                "columns[0]: unit: a member of a field object is a string, a"
                " boolean, or null"
            ),
        ),
        (
            {"columns": [{**ACTIVITY_COLUMNS[0], "unit": "1"}]},
            (
                "query: the columns do not form a valid description:"
                " schema.invalid_field: activity_id: the members of the field do"
                " not fit the role None"
            ),
        ),
    ],
)
def test_a_query_that_breaks_a_rule_is_refused(
    changes: dict[str, object], message: str
) -> None:
    """Each member's pattern, the order of arrays, and the declaration's rules."""
    assert _message(_query(**changes)) == message


def test_the_schema_hash_is_computed_once() -> None:
    """The property returns what validation computed, and agrees with it."""
    query = Query.model_validate(_query())
    assert query.schema_sha256 == ACTIVITY_SCHEMA
    assert query.schema_sha256 is query.schema_sha256
    assert hash(query) == hash(Query.model_validate(_query()))


@pytest.mark.parametrize(
    ("column", "message"),
    [
        ([], "columns[0]: a declared column is a field object, not list"),
        (
            {**ACTIVITY_COLUMNS[0], "nullable": 0},
            (
                "columns[0]: nullable: a member of a field object is a string, a"
                " boolean, or null"
            ),
        ),
    ],
)
def test_a_declared_column_is_a_field_object(column: object, message: str) -> None:
    """An object whose members are strings, booleans, or null."""
    assert _message(_query(columns=[column])) == message


def test_a_frozen_column_given_from_python_is_checked_again() -> None:
    """A column given frozen is thawed and checked as if parsed."""
    columns = [freeze_object(column) for column in ACTIVITY_COLUMNS]
    assert (
        Query.model_validate(_query(columns=columns)).schema_sha256 == ACTIVITY_SCHEMA
    )


FILTERED = PAIR.model_copy(
    update={
        "source_column": "src_id",
        "sources": SrcIdFilter(exclude=("37", "38"), include=None),
    }
)
"""The same query, with a filter that drops two sources."""


@pytest.mark.parametrize(
    ("src_id", "passes"), [(1, True), (37, False), (38, False), (None, True), (0, True)]
)
def test_a_record_passes_the_source_filter_of_its_query(
    src_id: int | None,
    passes: bool,  # noqa: FBT001 - a test parameter
) -> None:
    """A null source passes a filter that excludes, and fails one that includes."""
    record = _record(src_id=src_id)
    assert FILTERED.passes(record) is passes
    if passes:
        check_query_record(FILTERED, record)
    else:
        with raises_exactly(
            InvalidRecordValueError,
            "the source column does not pass the source filter of the query",
        ):
            check_query_record(FILTERED, record)
    including = FILTERED.model_copy(
        update={"sources": SrcIdFilter(exclude=None, include=("1",))}
    )
    assert including.passes(record) is (src_id == 1)


def test_the_source_of_a_row_is_an_integer() -> None:
    """A row's `src_id` is read from its declared column, in decimal."""
    assert FILTERED.source_of(_record(src_id=7)) == "7"
    assert PAIR.source_of(_record()) is None
    with raises_exactly(ColumnMismatchError, "the row lacks the column 'src_id'"):
        FILTERED.source_of(_record())
    # The column is an `int` column, and a boolean is never an integer there.
    for value, kind in (("7", "str"), (True, "bool")):
        with raises_exactly(
            TypeMismatchError, f"expected an integer src_id, not {kind}"
        ):
            FILTERED.source_of(_record(src_id=value))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"source_column": "src_id"},
            "query: source_column is null exactly when sources has no list",
        ),
        (
            {"sources": {"exclude": ["37"], "include": None}},
            "query: source_column is null exactly when sources has no list",
        ),
        (
            {
                "source_column": "standard_value",
                "sources": {"exclude": ["37"], "include": None},
            },
            (
                "query: source_column 'standard_value' is not a declared, hashed"
                " int column"
            ),
        ),
        (
            {"sources": {"exclude": ["037"], "include": None}, "source_column": "year"},
            "sources.exclude[0]: String should match pattern '^(0|[1-9][0-9]{0,15})$'",
        ),
        (
            {"sources": {"exclude": [37], "include": None}, "source_column": "year"},
            "sources.exclude[0]: Input should be a valid string",
        ),
        (
            {
                "sources": {"exclude": ["9007199254740992"], "include": None},
                "source_column": "year",
            },
            "sources.exclude[0]: the src_id 9007199254740992 is above 2^53 - 1",
        ),
        (
            {
                "sources": {"exclude": ["38", "37"], "include": None},
                "source_column": "year",
            },
            "sources.exclude: the array is not sorted in byte order, or has a repeat",
        ),
    ],
)
def test_a_query_states_its_source_filter_with_its_column(
    changes: dict[str, object], message: str
) -> None:
    """The column is a hashed int column, and the values are canonical `src_id`."""
    assert _message(_query(**changes)) == message


def test_a_query_with_a_source_filter_holds() -> None:
    """Its column gives each row's `src_id`."""
    query = Query.model_validate(
        _query(source_column="year", sources={"exclude": ["0", "37"], "include": None})
    )
    assert query.sources.exclude == ("0", "37")


ROWS = [
    {"molregno": 1, "target": "A", "year": 2015, "src_id": 1},
    {"molregno": 2, "target": "A", "year": 2016, "src_id": 37},
    {"molregno": 3, "target": "A", "year": None, "src_id": 1},
    {"molregno": 4, "target": "A", "year": 2021, "src_id": None},
]


def test_the_source_filter_comes_before_the_window() -> None:
    """A row that the filter drops is no candidate of the window."""
    window = parse_window(None, "2020-01-01")
    chosen = select_rows(FILTERED, ROWS, window)
    assert chosen.value() == {
        "selected": ["demo.pair:1/A"],
        "excluded": {"imprecise": 0, "undated": 1},
    }
    assert select_rows(PAIR, ROWS, None).value() == {
        "selected": [f"demo.pair:{n}/A" for n in (1, 2, 3, 4)],
        "excluded": None,
    }

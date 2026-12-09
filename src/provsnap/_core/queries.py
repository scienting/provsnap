# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The query record sets of the `chembl` source.

Implements the `chembl` part of "Options of the Built-in Sources" in the
lock specification (`docs/spec/lock-v1.md`). That is the record of one query
in a lock, the schema description that its declared columns make, and the
`_id` and the public date of a result row. It is also the source filter on the
declared column that gives each row's `src_id`, the rows that the filter and
the window select, and the check of a stored record against its query. The
recipe's side of a query declaration, "ChEMBL Queries" in the lock
specification, is in `provsnap._core.recipe`; the two share the rules for the
key, the year, and the source column. ADR 0036, The ChEMBL Query Contract and
SQL Sandbox, gives the reasons, and ADR 0059, One Source Filter for Every
Source, those for the source filter.

A query's declared columns are field objects, as "Field Attributes" in the
lock specification defines them, held as parsed JSON objects, because
`provsnap._core.schema` is the one judge of a field.
"""

import datetime as dt
from collections.abc import Iterable, Mapping
from typing import Annotated, Self

from pydantic import (
    Field,
    InstanceOf,
    PlainSerializer,
    PlainValidator,
    PrivateAttr,
    WithJsonSchema,
    model_validator,
)

from provsnap._core import dates
from provsnap._core.canonical import JsonValue, type_mismatch
from provsnap._core.errors import (
    ColumnMismatchError,
    DateOutOfRangeError,
    InvalidRecordValueError,
    ProvsnapError,
)
from provsnap._core.filters import SrcIdFilter
from provsnap._core.model import (
    Array,
    ColumnName,
    FrozenObject,
    Model,
    NonEmptyArray,
    NonEmptyText,
    ShortName,
    ascending,
    freeze_object,
    provsnap_error_message,
    rule_error,
    thaw_object,
)
from provsnap._core.records import check_record_id, record_id_component
from provsnap._core.schema import Schema, check_column_name, parse_schema
from provsnap._core.values import date32_string

ID_PREFIX_PATTERN = "^[a-z0-9][a-z0-9._-]{0,63}$"
"""The pattern of the prefix of the `_id` values of a query record set."""

KEY_TYPES = ("int", "string")
"""The types that a key column may have."""

FIRST_YEAR = 1
"""The earliest publication year that a row may give."""

LAST_YEAR = 9999
"""The latest publication year that a row may give."""

_STANDARD_FIELDS: tuple[tuple[tuple[str, JsonValue], ...], ...] = (
    (
        ("name", "_id"),
        ("type", "string"),
        ("nullable", False),
        ("hashed", True),
        ("role", "key"),
    ),
    (
        ("name", "_public_on"),
        ("type", "date32"),
        ("nullable", True),
        ("hashed", True),
        ("role", "date.public"),
        ("basis", "publication year of the source document"),
        ("bound", "lower_bound"),
        ("accession", False),
    ),
    (
        ("name", "_public_precision"),
        ("type", "string"),
        ("nullable", False),
        ("hashed", True),
        ("role", None),
    ),
)


def standard_fields() -> list[JsonValue]:
    """Return the three standard fields of a query record set.

    They are the same for every query, exactly as "Options of the Built-in
    Sources" in the lock specification writes them: `_id` as the key,
    `_public_on` as a lower-bound publication date that is not an accession
    date, and `_public_precision`.

    Returns:
        A fresh copy of the three field objects.
    """
    return [dict(members) for members in _STANDARD_FIELDS]


def query_description(
    columns: Iterable[Mapping[str, JsonValue]],
) -> dict[str, JsonValue]:
    """Return the schema description of a query record set.

    Args:
        columns: The query's declared columns, as field objects.

    Returns:
        `{"fields": [...]}`: the three standard fields, then a copy of each
        declared column.
    """
    fields = standard_fields()
    for column in columns:
        fields.append(dict(column))
    return {"fields": fields}


def query_schema(columns: Iterable[Mapping[str, JsonValue]]) -> Schema:
    """Check a query's declared columns and return its schema.

    The declared columns and the three standard fields must form a valid
    description.

    Args:
        columns: The query's declared columns, as field objects.

    Returns:
        The checked schema, whose `sha256` the query record set must have.

    Raises:
        ProvsnapError: Each error that `parse_schema` raises, such as
            `InvalidColumnNameError` for a column whose name starts with `_`.
    """
    return parse_schema(query_description(columns))


def key_column_problem(
    name: str, columns: Mapping[str, Mapping[str, JsonValue]]
) -> str | None:
    """Tell what keeps a column from being part of a query's key.

    A key column is a declared column of type `int` or `string`, with
    `nullable: false` and `hashed: true`.

    Args:
        name: The column that the key names.
        columns: The declared columns, by name.

    Returns:
        `None` if the column fits; otherwise what is wrong, for a message.
    """
    column = columns.get(name)
    if (
        column is None
        or column.get("type") not in KEY_TYPES
        or column.get("nullable") is not False
        or column.get("hashed") is not True
    ):
        return f"{name!r} is not a hashed, non-null int or string column"
    return None


def public_year_problem(
    public_year: str | None, columns: Mapping[str, Mapping[str, JsonValue]]
) -> str | None:
    """Tell what keeps a column from giving a query's publication year.

    `public_year` is null, or the name of a declared column of type `int`.

    Args:
        public_year: The column that `public_year` names, or `None`.
        columns: The declared columns, by name.

    Returns:
        `None` if it fits; otherwise what is wrong, for a message.
    """
    if public_year is None:
        return None
    column = columns.get(public_year)
    if column is None or column.get("type") != "int":
        return f"public_year {public_year!r} is not a declared int column"
    return None


def source_column_problem(
    source_column: str | None, columns: Mapping[str, Mapping[str, JsonValue]]
) -> str | None:
    """Tell what keeps a column from giving the `src_id` of a query's rows.

    `source_column` is null, or the name of a declared column of type `int`
    with `hashed: true`, so that the data root covers the value that the
    source filter tested.

    Args:
        source_column: The column that `source_column` names, or `None`.
        columns: The declared columns, by name.

    Returns:
        `None` if it fits; otherwise what is wrong, for a message.
    """
    if source_column is None:
        return None
    column = columns.get(source_column)
    if (
        column is None
        or column.get("type") != "int"
        or column.get("hashed") is not True
    ):
        return f"source_column {source_column!r} is not a declared, hashed int column"
    return None


def query_record_id(id_prefix: str, key_values: Mapping[str, object]) -> str:
    """Return the `_id` of one row of a query.

    The `_id` is the prefix, a colon, and the row's key values as `_id`
    components, an integer in decimal and text percent-encoded, joined by
    `/`, in the byte order of the key column names. The order in which a
    recipe names the key does not matter.

    Args:
        id_prefix: The query's `id_prefix`.
        key_values: Each key column's name, mapped to the row's value: an
            `int` or a `str`.

    Returns:
        The `_id`.

    Raises:
        InvalidColumnNameError: If a key name is not a column name.
        TypeMismatchError: If a value is neither an `int` nor a `str`.
        IntegerOutOfDomainError: If an integer lies outside the domain.
        InvalidUnicodeError: If a string holds a surrogate.
        InvalidRecordIdError: If a string value is empty, or the `_id`
            breaks the grammar of "The `_id`" in the lock specification.

    Examples:
        >>> query_record_id("demo.pair", {"target": "CHEMBL203", "molregno": 17})
        'demo.pair:17/CHEMBL203'
    """
    names = sorted(check_column_name(name) for name in key_values)
    local = "/".join(record_id_component(key_values[name]) for name in names)
    return check_record_id(f"{id_prefix}:{local}")


def query_standard_values(
    id_prefix: str,
    key: Iterable[str],
    public_year: str | None,
    row: Mapping[str, object],
) -> dict[str, JsonValue]:
    """Return the three standard values of one row.

    The `_id` comes from the key columns. When `public_year` names a column,
    `_public_on` is January 1 of that year with the precision `year`, and a
    null year gives a null date with the precision `unknown`; with no such
    column, every precision is `unknown`.

    Args:
        id_prefix: The query's `id_prefix`.
        key: The query's key column names.
        public_year: The column that gives the year, or `None`.
        row: The row's typed values, by column name.

    Returns:
        `_id`, `_public_on` as a date string or `None`, and
        `_public_precision`.

    Raises:
        ColumnMismatchError: If the row lacks a key column or the year
            column.
        TypeMismatchError: If a year is not an `int`.
        DateOutOfRangeError: If a year falls outside 1 to 9999.
        ProvsnapError: Each error that `query_record_id` raises.
    """
    record_id = query_record_id(id_prefix, {name: _column(row, name) for name in key})
    year = None if public_year is None else _column(row, public_year)
    if year is None:
        return {
            "_id": record_id,
            "_public_on": None,
            "_public_precision": dates.Precision.UNKNOWN.value,
        }
    if type(year) is not int:
        raise type_mismatch(year, "an integer year")
    if not FIRST_YEAR <= year <= LAST_YEAR:
        msg = "a publication year lies from 1 to 9999"
        raise DateOutOfRangeError(msg)
    return {
        "_id": record_id,
        "_public_on": dt.date(year, 1, 1).isoformat(),
        "_public_precision": dates.Precision.YEAR.value,
    }


def _column(row: Mapping[str, object], name: str) -> object:
    if name not in row:
        msg = f"the row lacks the column {name!r}"
        raise ColumnMismatchError(msg)
    return row[name]


def _declared_column(column: object) -> FrozenObject:
    # A declared column is a field object whose name does not start with _,
    # held frozen. Its members are strings, booleans, or null; the rest of the
    # field is judged with the whole schema.
    if type(column) is FrozenObject:
        column = thaw_object(column)
    if type(column) is not dict:
        msg = f"a declared column is a field object, not {type(column).__name__}"
        raise rule_error(msg)
    for member, value in column.items():
        if value is not None and type(value) is not str and type(value) is not bool:
            msg = (
                f"{member}: a member of a field object is a string, a boolean, or null"
            )
            raise rule_error(msg)
    name = column.get("name")
    if type(name) is not str or name.startswith("_"):
        msg = "a declared column is a field object whose name does not start with _"
        raise rule_error(msg)
    return freeze_object(column)


_COLUMN_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "required": ["name", "type", "nullable", "hashed", "role"],
    "additionalProperties": {"type": ["string", "boolean", "null"]},
}

DeclaredColumn = Annotated[
    FrozenObject,
    PlainValidator(_declared_column),
    PlainSerializer(thaw_object),
    WithJsonSchema(_COLUMN_SCHEMA),
]
"""One declared output column of a query: a field object."""

IdPrefix = Annotated[str, Field(pattern=ID_PREFIX_PATTERN)]
"""The `_id` prefix of a query record set."""


class QueryRows(Model):
    """The members of a query that decide its rows.

    They give each row its `_id` and its public date, and keep or drop it by
    its source. A source filter is stated exactly when `source_column` names
    the column that it tests.

    Attributes:
        id_prefix: The prefix of the record set's `_id` values.
        key: The columns that form the `_id`, sorted by name, not empty.
        public_year: The `int` column that gives the publication year, or
            `None`.
        source_column: The `int` column that gives each row's `src_id`, or
            `None`.
        sources: The source filter on the value of `source_column`.
    """

    id_prefix: IdPrefix
    key: Annotated[NonEmptyArray[ColumnName], ascending()]
    public_year: ColumnName | None
    source_column: ColumnName | None
    sources: SrcIdFilter

    @model_validator(mode="after")
    def _a_filter_has_its_column(self) -> Self:
        if (self.source_column is None) == self.sources.filters():
            msg = "source_column is null exactly when sources has no list"
            raise rule_error(msg)
        return self

    def source_of(self, row: Mapping[str, object]) -> str | None:
        """Return the value that the source filter tests for one row.

        Args:
            row: The row's typed values, by column name.

        Returns:
            The decimal form of the row's `src_id`, or `None` for a null or
            when the query states no filter.

        Raises:
            ColumnMismatchError: If the row lacks the source column.
            TypeMismatchError: If the value is not an `int`.
        """
        if self.source_column is None:
            return None
        value = _column(row, self.source_column)
        if value is None:
            return None
        if type(value) is not int:
            raise type_mismatch(value, "an integer src_id")
        return str(value)

    def passes(self, row: Mapping[str, object]) -> bool:
        """Tell whether a row passes the query's source filter.

        Args:
            row: The row's typed values, by column name.

        Returns:
            Whether the filter keeps it. A row with a null source is kept by
            a filter that excludes and dropped by one that includes.

        Raises:
            ColumnMismatchError: If the row lacks the source column.
            TypeMismatchError: If the value is not an `int`.
        """
        return self.sources.passes(self.source_of(row))


class Query(QueryRows):
    """The record of one ChEMBL query in a lock.

    Attributes:
        name: The record set's short name.
        sql: The query text exactly as the recipe supplied it, not empty.
        columns: The declared output columns, sorted by name. Each is a field
            object, and with the three standard fields they form a valid schema
            description.
    """

    name: ShortName
    sql: NonEmptyText
    columns: Annotated[
        Array[DeclaredColumn], ascending(lambda column: column["name"], "by name")
    ]

    _schema_sha256: str = PrivateAttr()

    @model_validator(mode="after")
    def _the_declaration_holds(self) -> Self:
        columns = [thaw_object(column) for column in self.columns]
        try:
            self._schema_sha256 = query_schema(columns).sha256
        except ProvsnapError as error:
            msg = (
                "the columns do not form a valid description:"
                f" {provsnap_error_message(error)}"
            )
            raise rule_error(msg) from None
        by_name = {str(column["name"]): column for column in columns}
        for name in self.key:
            problem = key_column_problem(name, by_name)
            if problem is not None:
                msg = f"key: {problem}"
                raise rule_error(msg)
        problem = public_year_problem(self.public_year, by_name)
        if problem is not None:
            raise rule_error(problem)
        problem = source_column_problem(self.source_column, by_name)
        if problem is not None:
            raise rule_error(problem)
        return self

    @property
    def schema_sha256(self) -> str:
        """The `schema_sha256` that the query's record set must have.

        It is computed once, when the query is validated.
        """
        return self._schema_sha256


def check_query_record(query: QueryRows, record: Mapping[str, object]) -> None:
    """Check a stored record of a query record set.

    Its `_id`, `_public_on`, and `_public_precision` must be the values
    that `query_standard_values` gives for its own columns, and its source
    column must pass the query's source filter.

    Args:
        query: The query's members that decide its rows.
        record: The record's typed values, by column name, as
            `provsnap._core.records` takes them: `_public_on` is a `date32`
            value or `None`.

    Raises:
        InvalidRecordValueError: If a standard value does not follow from the
            record's columns, or its source does not pass the filter.
        ColumnMismatchError: If the record lacks a standard column, a key
            column, the year column, or the source column.
        ProvsnapError: Each error that `query_standard_values` raises.
    """
    expected = query_standard_values(
        query.id_prefix, query.key, query.public_year, record
    )
    public_on = _column(record, "_public_on")
    stored: dict[str, object] = {
        "_id": _column(record, "_id"),
        "_public_on": None if public_on is None else date32_string(public_on),
        "_public_precision": _column(record, "_public_precision"),
    }
    for name, value in expected.items():
        if stored[name] != value:
            msg = f"{name} does not follow from the query's columns"
            raise InvalidRecordValueError(msg)
    if not query.passes(record):
        msg = "the source column does not pass the source filter of the query"
        raise InvalidRecordValueError(msg)


class SelectedRows(Model):
    """The rows of a query that its source filter and its window select.

    Attributes:
        selected: The `_id` of each selected row, sorted in byte order.
        excluded: The window's counts of the candidates that it could not
            judge, or `None` without a window.
    """

    selected: Array[str]
    excluded: InstanceOf[dates.Excluded] | None

    def value(self) -> dict[str, JsonValue]:
        """Return the selection as a JSON value.

        Returns:
            `{"selected": [...], "excluded": {"imprecise", "undated"} or
            null}`.
        """
        excluded: JsonValue = None
        if self.excluded is not None:
            excluded = {
                "imprecise": self.excluded.imprecise,
                "undated": self.excluded.undated,
            }
        return {"selected": list(self.selected), "excluded": excluded}


def select_rows(
    query: QueryRows,
    rows: Iterable[Mapping[str, object]],
    window: dates.Window | None,
) -> SelectedRows:
    """Select the rows of a query by its source filter, then its window.

    The filter tests each row after the statement runs. A row that the filter
    drops is no candidate of the window, so the window counts it neither as
    undated nor as imprecise; a row is selected when it passes both.

    Args:
        query: The query's members that decide its rows.
        rows: The rows that the statement returned, each with its declared
            columns as typed values.
        window: The selection's window, or `None`.

    Returns:
        The `_id` of each selected row, and the window's counts.

    Raises:
        ProvsnapError: Each error that `query_standard_values` or
            `QueryRows.passes` raises for a row.
    """
    selected: list[str] = []
    judged: list[dates.Outcome] = []
    for row in rows:
        if not query.passes(row):
            continue
        values = query_standard_values(
            query.id_prefix, query.key, query.public_year, row
        )
        if window is not None:
            interval = dates.public_interval(
                values["_public_on"], values["_public_precision"]
            )
            outcome = dates.window_outcome(interval, window)
            judged.append(outcome)
            if outcome is not dates.Outcome.PASS:
                continue
        selected.append(str(values["_id"]))
    excluded = None if window is None else dates.count_excluded(judged)
    return SelectedRows(selected=tuple(sorted(selected)), excluded=excluded)

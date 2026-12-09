# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for dates, the type vocabulary, and the value mapping.

Covers "Dates and Timestamps" and "The Value Mapping" in the lock specification
(`docs/spec/lock-v1.md`).
"""

import datetime as dt
import math

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.canonical import MAX_INTEGER, canonical_json
from provsnap._core.errors import (
    DateOutOfRangeError,
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidDateError,
    InvalidUnicodeError,
    NullNotAllowedError,
    TypeMismatchError,
)
from provsnap._core.values import (
    FIRST_DAY,
    LAST_DAY,
    LIST_ITEM_TYPES,
    SCALAR_TYPES,
    TYPE_NAMES,
    canonical_value,
    check_bool,
    check_timestamp_string,
    convert_source_value,
    date32_days,
    date32_string,
    date_of,
    float64_from_decimal_text,
    float64_from_integer,
    int_from_integer_text,
    parse_date_string,
)

OUT_OF_DOMAIN = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
ARABIC_INDIC_2021 = "".join(chr(0x0660 + int(digit)) for digit in "2021")


def test_the_vocabulary_is_the_ten_type_names() -> None:
    """Five scalar names and a list name for each."""
    assert SCALAR_TYPES == ("bool", "int", "float64", "string", "date32")
    assert {f"list<{name}>": name for name in SCALAR_TYPES} == LIST_ITEM_TYPES
    assert len(TYPE_NAMES) == 10


def test_the_date32_range_is_years_1_to_9999() -> None:
    """0001-01-01 and 9999-12-31, as day counts."""
    assert (FIRST_DAY, LAST_DAY) == (-719162, 2932896)


@pytest.mark.parametrize(
    ("value", "days"),
    [
        (0, 0),
        (FIRST_DAY, FIRST_DAY),
        (LAST_DAY, LAST_DAY),
        (dt.date(1970, 1, 1), 0),
        (dt.date(2021, 9, 29), 18899),
        (dt.date(1, 1, 1), FIRST_DAY),
    ],
)
def test_a_date32_value_is_a_day_count_or_a_date(value: object, days: int) -> None:
    """A day count passes as it is, and a date becomes its day count."""
    assert date32_days(value) == days


@pytest.mark.parametrize(
    "value", [FIRST_DAY - 1, LAST_DAY + 1, pytest.param(10**5000, id="5001-digits")]
)
def test_a_day_count_outside_the_range_is_rejected(value: int) -> None:
    """Days before year 1 or after year 9999 fail."""
    message = "a date32 value lies outside 0001-01-01 to 9999-12-31"
    with raises_exactly(DateOutOfRangeError, message):
        date32_days(value)


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (dt.datetime(2021, 9, 29, tzinfo=dt.UTC), "datetime"),
        (True, "bool"),
        ("2021-09-29", "str"),
        (18899.0, "float"),
    ],
)
def test_a_date32_value_has_one_of_two_forms(value: object, kind: str) -> None:
    """A datetime, a bool, and text are mismatches."""
    message = f"expected a date32 day count or a datetime.date, not {kind}"
    with raises_exactly(TypeMismatchError, message):
        date32_days(value)


def test_a_day_count_names_a_calendar_day() -> None:
    """Day 0 is 1970-01-01, and the strings are zero-padded."""
    assert date_of(18899) == dt.date(2021, 9, 29)
    assert date_of(-1) == dt.date(1969, 12, 31)
    assert date32_string(FIRST_DAY) == "0001-01-01"
    assert date32_string(LAST_DAY) == "9999-12-31"
    assert date32_string(dt.date(2024, 2, 29)) == "2024-02-29"


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("1970-01-01", 0),
        ("2021-09-29", 18899),
        ("2020-02-29", 18321),
        ("0001-01-01", FIRST_DAY),
        ("9999-12-31", LAST_DAY),
    ],
)
def test_a_date_string_names_its_day(text: str, days: int) -> None:
    """Each part is read in its place: year, month, day."""
    assert parse_date_string(text) == days


@pytest.mark.parametrize(
    "text",
    [
        "2021-9-29",
        "2021-09-29T00:00:00Z",
        " 2021-09-29",
        "2021-09-29\n",
        "21-09-29",
        "2021/09/29",
        f"{ARABIC_INDIC_2021}-09-29",
    ],
)
def test_a_malformed_date_string_is_invalid(text: str) -> None:
    """Only `YYYY-MM-DD` in ASCII digits is a date string."""
    message = f"{text!r} is not a date string of the form YYYY-MM-DD"
    with raises_exactly(InvalidDateError, message):
        parse_date_string(text)


@pytest.mark.parametrize(
    "text", ["2021-02-29", "2021-02-30", "2021-13-01", "2021-00-10", "0000-01-01"]
)
def test_an_impossible_date_is_invalid(text: str) -> None:
    """A date string must name a real day from year 1 to 9999."""
    message = f"{text!r} names no day from 0001-01-01 to 9999-12-31"
    with raises_exactly(InvalidDateError, message):
        parse_date_string(text)


def test_parse_date_string_takes_only_str() -> None:
    """A day count is a mismatch."""
    with raises_exactly(InternalError, "expected a date string, not int"):
        parse_date_string(18899)


@pytest.mark.parametrize(
    "text",
    ["2026-11-28T03:14:15Z", "2026-11-28T00:00:00Z", "2026-11-28T23:59:59Z"],
)
def test_a_timestamp_string_is_kept(text: str) -> None:
    """Every second of the day, in UTC, is a timestamp."""
    assert check_timestamp_string(text) is text


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-28T24:00:00Z",
        "2026-11-28T23:60:00Z",
        "2026-11-28T23:59:60Z",
        "2026-11-28T03:14:15",
        "2026-11-28 03:14:15Z",
        "2026-11-28T03:14:15+00:00",
        "2026-11-28T03:14:15.5Z",
        "2026-11-28T3:14:15Z",
    ],
)
def test_a_malformed_timestamp_is_invalid(text: str) -> None:
    """The time runs from 00:00:00 to 23:59:59, with a literal `Z`."""
    message = f"{text!r} is not a timestamp string of the form YYYY-MM-DDTHH:MM:SSZ"
    with raises_exactly(InvalidDateError, message):
        check_timestamp_string(text)


def test_the_date_of_a_timestamp_must_be_real() -> None:
    """The date part is checked as a date string."""
    message = "'2026-02-30' names no day from 0001-01-01 to 9999-12-31"
    with raises_exactly(InvalidDateError, message):
        check_timestamp_string("2026-02-30T00:00:00Z")


def test_check_timestamp_string_takes_only_str() -> None:
    """A datetime is a mismatch."""
    with raises_exactly(InternalError, "expected a timestamp string, not int"):
        check_timestamp_string(0)


def test_check_bool_takes_only_bool() -> None:
    """True and False pass; 1 does not."""
    for value in (True, False):
        assert check_bool(value) is value
    with raises_exactly(TypeMismatchError, "expected a boolean, not int"):
        check_bool(1)


@pytest.mark.parametrize(
    ("type_name", "value", "expected"),
    [
        ("bool", False, b"false"),
        ("int", -9007199254740991, b"-9007199254740991"),
        ("float64", 22.9, b"22.9"),
        ("float64", -0.0, b"0"),
        ("string", "", b'""'),
        ("string", chr(0xFEFF) + "SELECT 1", b'"\xef\xbb\xbfSELECT 1"'),
        ("date32", dt.date(2021, 9, 29), b'"2021-09-29"'),
        ("date32", 18899, b'"2021-09-29"'),
        ("list<int>", [9606, 10090], b"[9606,10090]"),
        ("list<string>", ["b", "a"], b'["b","a"]'),
        ("list<date32>", [0, dt.date(2021, 9, 29)], b'["1970-01-01","2021-09-29"]'),
        ("list<bool>", [], b"[]"),
    ],
)
def test_a_typed_value_maps_by_its_declared_type(
    type_name: str, value: object, expected: bytes
) -> None:
    """Each type maps to its JSON form; a list keeps its order."""
    mapped = canonical_value(type_name, value, nullable=False)
    assert canonical_json(mapped) == expected


def test_a_leading_u_feff_in_a_string_value_is_hashed_verbatim() -> None:
    """`U+FEFF` inside a value is an ordinary character, never dropped."""
    value = chr(0xFEFF) + "SELECT 1"
    assert canonical_value("string", value, nullable=False) == value
    assert canonical_json(value) == b'"\xef\xbb\xbfSELECT 1"'


@pytest.mark.parametrize("type_name", sorted(TYPE_NAMES))
def test_null_is_a_value_only_in_a_nullable_column(type_name: str) -> None:
    """Every type takes null when nullable, and none otherwise."""
    assert canonical_value(type_name, None, nullable=True) is None
    message = f"a null in a non-nullable column of type {type_name}"
    with raises_exactly(NullNotAllowedError, message):
        canonical_value(type_name, None, nullable=False)


def test_a_list_holds_no_null() -> None:
    """A null element fails, even in a nullable column."""
    with raises_exactly(
        NullNotAllowedError, "a value of type list<int> holds a null element"
    ):
        canonical_value("list<int>", [1, None], nullable=True)


@pytest.mark.parametrize(
    ("type_name", "value", "message"),
    [
        ("int", 1.0, "expected an integer, not float"),
        ("int", True, "expected an integer, not bool"),
        ("int", "1", "expected an integer, not str"),
        ("float64", 1, "expected a float, not int"),
        ("float64", "1.5", "expected a float, not str"),
        ("string", 314.4, "expected a string, not float"),
        ("bool", 1, "expected a boolean, not int"),
        (
            "date32",
            "2021-09-29",
            "expected a date32 day count or a datetime.date, not str",
        ),
        (
            "list<int>",
            (1, 2),
            "expected a list for a column of type list<int>, not tuple",
        ),
        ("list<int>", 1, "expected a list for a column of type list<int>, not int"),
        ("list<int>", [True], "expected an integer, not bool"),
        ("list<string>", [["a"]], "expected a string, not list"),
    ],
)
def test_a_value_of_the_wrong_form_is_a_mismatch(
    type_name: str, value: object, message: str
) -> None:
    """The declared type directs the mapping, never the value."""
    with raises_exactly(TypeMismatchError, message):
        canonical_value(type_name, value, nullable=True)


def test_the_domain_holds_for_mapped_values() -> None:
    """Out-of-domain integers, NaN, surrogates, and far dates fail."""
    with raises_exactly(IntegerOutOfDomainError, OUT_OF_DOMAIN):
        canonical_value("int", MAX_INTEGER + 1, nullable=False)
    with raises_exactly(FloatNotFiniteError, "nan is not a finite float64"):
        canonical_value("list<float64>", [float("nan")], nullable=False)
    with raises_exactly(
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ):
        canonical_value("string", "\ud800", nullable=False)
    with raises_exactly(
        DateOutOfRangeError, "a date32 value lies outside 0001-01-01 to 9999-12-31"
    ):
        canonical_value("date32", LAST_DAY + 1, nullable=False)


@pytest.mark.parametrize(
    ("type_name", "shown"),
    [("float32", "'float32'"), ("list<list<int>>", "'list<list<int>>'"), (1, "1")],
)
def test_an_unknown_type_name_is_a_defect(type_name: object, shown: str) -> None:
    """Only the ten names are types, even for a null value.

    A type name comes from a checked schema, so another one is a defect.
    """
    message = f"{shown} is not one of the ten type names"
    with raises_exactly(InternalError, message):
        canonical_value(untyped(type_name), None, nullable=True)
    with raises_exactly(InternalError, message):
        convert_source_value(untyped(type_name), None)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1.2", 1.2),
        ("-1.000", -1.0),
        ("0", 0.0),
        ("-0", -0.0),
        ("1E5", 1e5),
        ("1e+5", 1e5),
        ("2.5e-3", 0.0025),
        ("0.1000000000000000055511151231257827", 0.1),
        ("9007199254740993", 9007199254740992.0),
        ("1e-400", 0.0),
    ],
)
def test_decimal_text_rounds_to_the_nearest_float64(text: str, value: float) -> None:
    """Rounding is to nearest, ties to even; an underflow is zero."""
    result = float64_from_decimal_text(text)
    assert result == value
    assert math.copysign(1.0, result) == math.copysign(1.0, value)


@pytest.mark.parametrize(
    "text",
    ["NaN", "Infinity", "0x1p3", ".5", "+1.5", "1.", "01", "1_0", " 1", "1 ", "1e", ""],
)
def test_text_outside_the_decimal_grammar_is_a_mismatch(text: str) -> None:
    """Only the number grammar of RFC 8259 is decimal text."""
    with raises_exactly(TypeMismatchError, f"{text!r} is not decimal text"):
        float64_from_decimal_text(text)


@pytest.mark.parametrize(("text", "shown"), [("1e309", "inf"), ("-1e309", "-inf")])
def test_decimal_text_that_rounds_to_an_infinity_is_rejected(
    text: str, shown: str
) -> None:
    """A `float64` is finite."""
    with raises_exactly(FloatNotFiniteError, f"{shown} is not a finite float64"):
        float64_from_decimal_text(text)


def test_float64_from_decimal_text_takes_only_str() -> None:
    """A float is a mismatch here; it converts through its own rule."""
    with raises_exactly(InternalError, "expected decimal text, not float"):
        float64_from_decimal_text(1.5)


@pytest.mark.parametrize(
    ("value", "result"),
    [
        (5, 5.0),
        (-5, -5.0),
        (2**53 + 1, 2.0**53),
        (2**53 + 3, 2.0**53 + 4),
        (10**400 // 10**100, 1e300),
    ],
)
def test_an_integer_rounds_to_the_nearest_float64(value: int, result: float) -> None:
    """Ties go to the even significand, beyond the integer domain too."""
    assert float64_from_integer(value) == result


def test_an_integer_beyond_the_float64_range_is_rejected() -> None:
    """The nearest value would be an infinity."""
    with raises_exactly(
        FloatNotFiniteError, "the integer lies beyond the float64 range"
    ):
        float64_from_integer(10**400)


@pytest.mark.parametrize(("value", "kind"), [(True, "bool"), ("5", "str")])
def test_float64_from_integer_takes_only_int(value: object, kind: str) -> None:
    """A bool is not an integer, and text is a defect in the caller."""
    with raises_exactly(InternalError, f"expected an integer, not {kind}"):
        float64_from_integer(value)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("0", 0),
        ("-1", -1),
        ("150000000", 150000000),
        ("9007199254740991", MAX_INTEGER),
        ("-9007199254740991", -MAX_INTEGER),
    ],
)
def test_integer_text_gives_its_value(text: str, value: int) -> None:
    """The domain is closed at both ends."""
    assert int_from_integer_text(text) == value


@pytest.mark.parametrize(
    "text", ["-0", "0042", "5.0", "5e0", "+5", " 5", "5 ", "", "-", "0x10", "1_000"]
)
def test_text_outside_the_integer_grammar_is_a_mismatch(text: str) -> None:
    """Leading zeros, -0, fractions, and signs are not integer text."""
    with raises_exactly(TypeMismatchError, f"{text!r} is not integer text"):
        int_from_integer_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "9007199254740992",
        "-9007199254740992",
        "10000000000000000",
        pytest.param("9" * 5000, id="5000-digits"),
    ],
)
def test_integer_text_outside_the_domain_is_rejected(text: str) -> None:
    """Long text fails as out of the domain, never as a library error."""
    with raises_exactly(IntegerOutOfDomainError, OUT_OF_DOMAIN):
        int_from_integer_text(text)


def test_int_from_integer_text_takes_only_str() -> None:
    """An int is a mismatch here; it converts through its own rule."""
    with raises_exactly(InternalError, "expected integer text, not int"):
        int_from_integer_text(5)


@pytest.mark.parametrize(
    ("type_name", "source", "typed"),
    [
        ("string", "314.4", "314.4"),
        ("float64", 1.2, 1.2),
        ("float64", "1.2", 1.2),
        ("float64", 5, 5.0),
        ("int", 5, 5),
        ("int", "150000000", 150000000),
        ("bool", True, True),
        ("date32", "2021-09-29", 18899),
        ("list<float64>", [1, "2.5", 3.0], [1.0, 2.5, 3.0]),
        ("list<date32>", ["1970-01-01"], [0]),
        ("int", None, None),
    ],
)
def test_a_source_value_converts_to_its_declared_type(
    type_name: str, source: object, typed: object
) -> None:
    """The conversion rules of the lock specification, and only those."""
    result = convert_source_value(type_name, source)
    assert result == typed
    assert type(result) is type(typed)


@pytest.mark.parametrize(
    ("type_name", "source", "message"),
    [
        ("string", 314.4, "a source value of type float does not convert to string"),
        ("string", 314, "a source value of type int does not convert to string"),
        ("int", 5.0, "a source value of type float does not convert to int"),
        ("int", True, "a source value of type bool does not convert to int"),
        ("float64", True, "a source value of type bool does not convert to float64"),
        ("bool", 1, "a source value of type int does not convert to bool"),
        ("bool", "true", "a source value of type str does not convert to bool"),
        ("date32", 18899, "a source value of type int does not convert to date32"),
        ("string", ["a"], "a source value of type list does not convert to string"),
        ("list<int>", 1, "expected a list for a column of type list<int>, not int"),
        ("list<int>", [[1]], "a source value of type list does not convert to int"),
    ],
)
def test_a_source_value_that_does_not_convert_is_a_mismatch(
    type_name: str, source: object, message: str
) -> None:
    """A number never becomes text, and a float never becomes an int."""
    with raises_exactly(TypeMismatchError, message):
        convert_source_value(type_name, source)


def test_a_source_list_holds_no_null() -> None:
    """A null element of a source list is rejected as it is converted."""
    message = "a source list for a column of type list<int> holds a null"
    with raises_exactly(NullNotAllowedError, message):
        convert_source_value("list<int>", [1, None])


def test_a_source_value_converts_through_its_own_rule() -> None:
    """Each conversion keeps the errors of its rule."""
    with raises_exactly(TypeMismatchError, "'-0' is not integer text"):
        convert_source_value("int", "-0")
    with raises_exactly(FloatNotFiniteError, "inf is not a finite float64"):
        convert_source_value("float64", "1e309")
    with raises_exactly(
        InvalidDateError, "'2021-9-29' is not a date string of the form YYYY-MM-DD"
    ):
        convert_source_value("date32", "2021-9-29")

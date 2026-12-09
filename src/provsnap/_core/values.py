# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Dates, the type vocabulary, and the value mapping.

Implements "Dates and Timestamps", "The Type Vocabulary", "The Mapping", and
"Schema-Declared Typing" in the lock specification (`docs/spec/lock-v1.md`).
They give date and timestamp strings, the ten type names, typed values to
JSON values, and source values to typed values; the Arrow types that carry
each type name are in `provsnap._core.arrow_types`. ADR 0018, Canonical JSON
and the Number Domain, gives the reasons.

A typed value is what a column of its declared type holds in Python, in the
form pyarrow's `to_pylist` gives:

- `bool`: a `bool`.
- `int`: an `int`, never a `bool`.
- `float64`: a `float`.
- `string`: a `str`.
- `date32`: an `int` count of days from 1970-01-01, or a
  `datetime.date`.
- `list<T>`: a `list` of typed values of `T`, none of them null.
- Any type: `None` for null.

Every other form is a mismatch. Nothing is converted silently: a source value
becomes a typed value only through `convert_source_value`, by the rules
that it lists.
"""

import datetime as dt
import re
from collections.abc import Callable

from provsnap._core.canonical import (
    MAX_INTEGER,
    JsonValue,
    check_float,
    check_integer,
    check_string,
    misuse,
    type_mismatch,
)
from provsnap._core.errors import (
    DateOutOfRangeError,
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidDateError,
    NullNotAllowedError,
    TypeMismatchError,
)

SCALAR_TYPES = ("bool", "int", "float64", "string", "date32")
"""The five scalar type names."""

LIST_ITEM_TYPES = {f"list<{name}>": name for name in SCALAR_TYPES}
"""The five list type names, each mapped to the type name of its items."""

TYPE_NAMES = frozenset((*SCALAR_TYPES, *LIST_ITEM_TYPES))
"""The closed vocabulary of ten type names."""

_EPOCH = dt.date(1970, 1, 1).toordinal()

FIRST_DAY = dt.date.min.toordinal() - _EPOCH
"""The smallest `date32` value, 0001-01-01, as days from 1970-01-01."""

LAST_DAY = dt.date.max.toordinal() - _EPOCH
"""The largest `date32` value, 9999-12-31, as days from 1970-01-01."""

_DATE_STRING = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
_TIMESTAMP_STRING = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z", re.ASCII
)
_DECIMAL_TEXT = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", re.ASCII
)
_INTEGER_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)", re.ASCII)
_MAX_INTEGER_DIGITS = len(str(MAX_INTEGER))
_LAST_HOUR = 23
_LAST_MINUTE = 59
_OUT_OF_DOMAIN = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"


def date32_days(value: object) -> int:
    """Return the day count of a `date32` value.

    Args:
        value: A day count from 1970-01-01, which is day 0, or a
            `datetime.date`.

    Returns:
        The day count.

    Raises:
        TypeMismatchError: If `value` is neither an `int` nor a
            `datetime.date`. A `datetime.datetime` is a mismatch.
        DateOutOfRangeError: If the day count lies outside 0001-01-01 to
            9999-12-31.
    """
    if type(value) is dt.date:
        return value.toordinal() - _EPOCH
    if type(value) is not int:
        raise type_mismatch(value, "a date32 day count or a datetime.date")
    if not FIRST_DAY <= value <= LAST_DAY:
        msg = "a date32 value lies outside 0001-01-01 to 9999-12-31"
        raise DateOutOfRangeError(msg)
    return value


def date_of(value: object) -> dt.date:
    """Return the calendar day of a `date32` value.

    Args:
        value: A `date32` value, as `date32_days` takes it.

    Returns:
        The day, in the proleptic Gregorian calendar.
    """
    return dt.date.fromordinal(date32_days(value) + _EPOCH)


def date32_string(value: object) -> str:
    """Return the date string of a `date32` value.

    Args:
        value: A `date32` value, as `date32_days` takes it.

    Returns:
        The date as `YYYY-MM-DD`.

    Examples:
        >>> date32_string(18899)
        '2021-09-29'
    """
    return date_of(value).isoformat()


def parse_date_string(text: object) -> int:
    """Return the `date32` day count that a date string names.

    Args:
        text: A date string: `YYYY-MM-DD` in ASCII digits, naming a real day
            from 0001-01-01 to 9999-12-31.

    Returns:
        The day count from 1970-01-01.

    Raises:
        InternalError: If `text` is not a `str`.
        InvalidDateError: If it is not of that form, or names no real day.
    """
    if type(text) is not str:
        raise misuse(text, "a date string")
    match = _DATE_STRING.fullmatch(text)
    if match is None:
        msg = f"{text!r} is not a date string of the form YYYY-MM-DD"
        raise InvalidDateError(msg)
    try:
        day = dt.date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError as error:
        msg = f"{text!r} names no day from 0001-01-01 to 9999-12-31"
        raise InvalidDateError(msg) from error
    return day.toordinal() - _EPOCH


def check_timestamp_string(text: object) -> str:
    """Check a timestamp string, `YYYY-MM-DDTHH:MM:SSZ`.

    Args:
        text: The timestamp: a date string, `T`, a time from `00:00:00`
            to `23:59:59`, and `Z`.

    Returns:
        `text`, unchanged.

    Raises:
        InternalError: If `text` is not a `str`.
        InvalidDateError: If it is not a timestamp string.
    """
    if type(text) is not str:
        raise misuse(text, "a timestamp string")
    match = _TIMESTAMP_STRING.fullmatch(text)
    if (
        match is None
        or int(match[2]) > _LAST_HOUR
        or int(match[3]) > _LAST_MINUTE
        or int(match[4]) > _LAST_MINUTE
    ):
        msg = f"{text!r} is not a timestamp string of the form YYYY-MM-DDTHH:MM:SSZ"
        raise InvalidDateError(msg)
    parse_date_string(match[1])
    return text


def check_bool(value: object) -> bool:
    """Check that a value is a boolean.

    Args:
        value: The value to check.

    Returns:
        `value`, unchanged.

    Raises:
        TypeMismatchError: If `value` is not a `bool`.
    """
    if type(value) is not bool:
        raise type_mismatch(value, "a boolean")
    return value


def canonical_value(type_name: str, value: object, *, nullable: bool) -> JsonValue:
    """Map a typed value to its JSON value, by its declared type.

    The declared type directs the mapping, never the value. A list keeps its
    order.

    Args:
        type_name: The column's type name, such as `float64`.
        value: The typed value.
        nullable: Whether the column may hold null.

    Returns:
        The JSON value: `None`, a `bool`, an `int`, a `float`, a
        `str` (a date string for a `date32`), or a `list` of those.

    Raises:
        InternalError: If `type_name` is not one of the ten type names.
        NullNotAllowedError: If the value is null in a non-nullable column,
            or a list holds a null.
        TypeMismatchError: If the value's form does not fit the type, such as
            a `float` in an `int` column.
        IntegerOutOfDomainError: If an `int` lies outside the domain.
        FloatNotFiniteError: If a `float64` is NaN or an infinity.
        InvalidUnicodeError: If a string holds a surrogate.
        DateOutOfRangeError: If a `date32` lies outside its range.
    """
    _check_type_name(type_name)
    if value is None:
        if nullable:
            return None
        msg = f"a null in a non-nullable column of type {type_name}"
        raise NullNotAllowedError(msg)
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is None:
        return _SCALAR_MAPPINGS[type_name](value)
    if type(value) is not list:
        raise type_mismatch(value, f"a list for a column of type {type_name}")
    items: list[JsonValue] = []
    for item in value:
        if item is None:
            msg = f"a value of type {type_name} holds a null element"
            raise NullNotAllowedError(msg)
        items.append(_SCALAR_MAPPINGS[item_type](item))
    return items


def _check_type_name(type_name: object) -> None:
    # A type name comes from a checked schema, so another one is a defect.
    if type(type_name) is not str or type_name not in TYPE_NAMES:
        msg = f"{type_name!r} is not one of the ten type names"
        raise InternalError(msg)


_SCALAR_MAPPINGS: dict[str, Callable[[object], JsonValue]] = {
    "bool": check_bool,
    "int": check_integer,
    "float64": check_float,
    "string": check_string,
    "date32": date32_string,
}


def float64_from_decimal_text(text: object) -> float:
    r"""Convert decimal text to a `float64`.

    Args:
        text: Text in the number grammar of RFC 8259:
            `-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?`.

    Returns:
        The `float64` nearest to the exact decimal value, ties to even.

    Raises:
        InternalError: If `text` is not a `str`.
        TypeMismatchError: If `text` is not decimal text, such as `NaN`,
            `.5`, or `+1.5`.
        FloatNotFiniteError: If the nearest `float64` is an infinity.
    """
    if type(text) is not str:
        raise misuse(text, "decimal text")
    if _DECIMAL_TEXT.fullmatch(text) is None:
        msg = f"{text!r} is not decimal text"
        raise TypeMismatchError(msg)
    # `float()` rounds a decimal string correctly, to nearest and ties to even.
    return check_float(float(text))


def float64_from_integer(value: object) -> float:
    """Convert an integer to a `float64`.

    An integer and its decimal text convert to the same `float64`.

    Args:
        value: Any `int`, inside the integer domain or not.

    Returns:
        The `float64` nearest to the integer, ties to even.

    Raises:
        InternalError: If `value` is not an `int`.
        FloatNotFiniteError: If the nearest `float64` is an infinity.
    """
    if type(value) is not int:
        raise misuse(value, "an integer")
    try:
        # `float()` rounds an int correctly, to nearest and ties to even.
        return float(value)
    except OverflowError as error:
        msg = "the integer lies beyond the float64 range"
        raise FloatNotFiniteError(msg) from error


def int_from_integer_text(text: object) -> int:
    """Convert integer text to an int.

    Args:
        text: Text that matches `-?(0|[1-9][0-9]*)` and is not `-0`.

    Returns:
        Its value.

    Raises:
        InternalError: If `text` is not a `str`.
        TypeMismatchError: If `text` is not integer text, such as `0042`,
            `-0`, or `5.0`.
        IntegerOutOfDomainError: If the value lies outside the domain.
    """
    if type(text) is not str:
        raise misuse(text, "integer text")
    if _INTEGER_TEXT.fullmatch(text) is None or text == "-0":
        msg = f"{text!r} is not integer text"
        raise TypeMismatchError(msg)
    # Longer text lies outside the domain, and int() refuses text of more than
    # 4300 digits. The bound spares int() the long text only: any bound from
    # 16 to 4300 digits gives the same results, as check_integer decides.
    if len(text.removeprefix("-")) > _MAX_INTEGER_DIGITS:
        raise IntegerOutOfDomainError(_OUT_OF_DOMAIN)
    return check_integer(int(text))


def convert_source_value(type_name: str, source: object) -> object:
    """Convert a source value to a typed value of its declared type.

    These conversions are the only ones:

    - `string`: text, exactly as given. A number is a mismatch.
    - `float64`: a float, decimal text, or an integer.
    - `int`: an integer, or integer text. A float is a mismatch, even an
      integral one.
    - `bool`: a boolean.
    - `date32`: a date string.
    - `list<T>`: a list, each element converted as a `T`, in order. A
      null element is not allowed.

    Args:
        type_name: The column's declared type name.
        source: The value as the source gave it: `None`, a `bool`, an
            `int`, a `float`, a `str`, or a `list` of those.

    Returns:
        The typed value, which `canonical_value` then maps.

    Raises:
        InternalError: If `type_name` is not one of the ten type names.
        NullNotAllowedError: If a source list holds a null.
        TypeMismatchError: If the source value does not convert to the type.
        IntegerOutOfDomainError: If an integer lies outside the domain.
        FloatNotFiniteError: If a `float64` is, or rounds to, an infinity or
            NaN.
        InvalidUnicodeError: If text holds a surrogate.
        InvalidDateError: If a date string is malformed or impossible.
    """
    _check_type_name(type_name)
    if source is None:
        return None
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is not None:
        if type(source) is not list:
            raise type_mismatch(source, f"a list for a column of type {type_name}")
        if None in source:
            msg = f"a source list for a column of type {type_name} holds a null"
            raise NullNotAllowedError(msg)
        return [convert_source_value(item_type, item) for item in source]
    convert = _SOURCE_CONVERSIONS[type_name].get(type(source))
    if convert is None:
        kind = type(source).__name__
        msg = f"a source value of type {kind} does not convert to {type_name}"
        raise TypeMismatchError(msg)
    return convert(source)


_SOURCE_CONVERSIONS: dict[str, dict[type, Callable[[object], object]]] = {
    "bool": {bool: check_bool},
    "int": {int: check_integer, str: int_from_integer_text},
    "float64": {
        float: check_float,
        int: float64_from_integer,
        str: float64_from_decimal_text,
    },
    "string": {str: check_string},
    "date32": {str: parse_date_string},
}

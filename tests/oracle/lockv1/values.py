# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The type vocabulary and the value mapping.

This module implements "The Value Mapping" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0018 records its reasons. A value passes two
steps. `convert` turns a source or carrier value into a typed value of the
declared type, and `map_value` turns a typed value into its JSON value. Typed
values are Python `None`, `bool`, `int` (an integer, or a `date32` day count),
`float`, `str`, and lists of those.
"""

import json
import math
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from .canonical import (
    MAX_DEPTH,
    MAX_INTEGER,
    check_text,
    format_date,
    in_domain,
    jcs,
    json_depth,
    parse_date,
    show_integer,
    text_from_file,
    text_nests_too_deep,
)
from .errors import fail

SCALAR_TYPES = ("bool", "int", "float64", "string", "date32")
"""The five scalar type names."""

TYPE_NAMES = frozenset(SCALAR_TYPES + tuple(f"list<{name}>" for name in SCALAR_TYPES))
"""The closed vocabulary of ten type names."""

_DECIMAL_TEXT = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_INTEGER_TEXT = re.compile(r"-?(0|[1-9][0-9]*)")
_ARROW_SCALARS = {
    "bool": "bool",
    "double": "float64",
    "string": "string",
    "large_string": "string",
    "string_view": "string",
    "date32[day]": "date32",
} | {f"{sign}int{bits}": "int" for sign in ("", "u") for bits in (8, 16, 32, 64)}
_ARROW_DICTIONARY = re.compile(
    r"dictionary<values=(string|large_string|string_view),"
    r" indices=u?int(8|16|32|64), ordered=[01]>"
)
_ARROW_SCALAR = (
    r"bool|u?int(?:8|16|32|64)|double|string|large_string|string_view|date32\[day\]"
    r"|dictionary<values=(?:string|large_string|string_view),"
    r" indices=u?int(?:8|16|32|64), ordered=[01]>"
)
# The item field's name is ignored, so it may hold anything, ": " and "<"
# included; the item type is matched from the end.
_ARROW_LIST = re.compile(rf"list<.*: ({_ARROW_SCALAR})( not null)?>", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Number:
    """A JSON number token, kept as its text.

    It is not a `str`, so no number token can pass where a JSON string is
    required. A source that writes a number as text, such as `"1.2"` for a
    `float64` column, gives its value as a `Number` too.

    Attributes:
        text: The token as written.
    """

    text: str


def load_carrier(text: str) -> object:
    """Parse one carrier line, number tokens kept as text.

    Args:
        text: One line of a JSON Lines file, decoded, without its linefeed.

    Returns:
        The value, with every number token as a `Number`.

    Raises:
        LockV1Error: `canonical.type_mismatch` for text that is not JSON,
            and `record.column_mismatch` for a member that occurs twice.
    """
    return _parse(text, Number, "record.column_mismatch")


def payload_text(text: str) -> str:
    """Make the RFC 8785 text of a nested payload.

    Args:
        text: The payload as JSON text.

    Returns:
        The canonical JSON of the payload, every number read as a `float64`.

    Raises:
        LockV1Error: `canonical.type_mismatch` for text that is not JSON,
            `canonical.duplicate_key` for a key that occurs twice in an
            object, `canonical.float_not_finite` for a number that rounds to
            an infinity, and `canonical.invalid_unicode` for a surrogate.
    """
    return jcs(_parse(text, _decimal_text, "canonical.duplicate_key")).decode()


def payload_from_body(data: bytes) -> str:
    """Make the RFC 8785 text of a whole response body.

    Args:
        data: The body's bytes.

    Returns:
        The canonical JSON of the payload.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for a body that is not UTF-8 or
            that starts with a byte-order mark, and the codes of `payload_text`.
    """
    return payload_text(text_from_file(data))


def read_schema(data: bytes) -> object:
    """Read a schema description file, a whole input.

    A number token stays a `Number`, never converted, so a token of any length
    is read; no attribute of a description is a number, so `check_schema`
    rejects any that appears.

    Args:
        data: The file's bytes.

    Returns:
        The parsed description.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for bytes that are not UTF-8
            or that start with a byte-order mark, `canonical.type_mismatch`
            for text that is not JSON, and `canonical.duplicate_key` for a
            key that occurs twice in an object.
    """
    return _parse(text_from_file(data), Number, "canonical.duplicate_key")


def unique_members(
    code: str,
) -> Callable[[list[tuple[str, object]]], dict[str, object]]:
    """Build a JSON object hook that rejects a repeated key with `code`.

    Keys are compared after their escapes are decoded.

    Args:
        code: The error condition for a repeated key.

    Returns:
        The hook, for `json.loads(object_pairs_hook=...)`.
    """

    def members(pairs: list[tuple[str, object]]) -> dict[str, object]:
        """Build one object, rejecting a repeated key."""
        found: dict[str, object] = {}
        for key, value in pairs:
            if key in found:
                fail(code, f"key {key!r} occurs twice")
            found[key] = value
        return found

    return members


def _parse(text: str, number: Callable[[str], object] | None, duplicate: str) -> object:
    """Parse JSON: no NaN, repeated key, or depth over 32.

    The depth is tested on the text before it is parsed, so the parser never
    nests deeper than the cap. A `RecursionError` can then only come from a
    stack that was short before the text was read: it is not a condition, and
    it propagates. The depth of the parsed value is tested again after the
    parse.
    """
    if text_nests_too_deep(text):
        fail("canonical.nesting_too_deep", f"deeper than {MAX_DEPTH}")
    try:
        value = json.loads(
            text,
            parse_int=number,
            parse_float=number,
            parse_constant=_not_json,
            object_pairs_hook=unique_members(duplicate),
        )
    except json.JSONDecodeError as error:
        fail("canonical.type_mismatch", f"not JSON: {error}")
    if json_depth(value) > MAX_DEPTH:
        fail("canonical.nesting_too_deep", f"deeper than {MAX_DEPTH}")
    return value


def _not_json(token: str) -> object:
    """Reject NaN and the infinities, which are not JSON."""
    fail("canonical.type_mismatch", f"not JSON: {token}")


def type_of_arrow(arrow_type: str) -> str:
    """Name the type of an Arrow logical type, as pyarrow spells it.

    Args:
        arrow_type: The Arrow type as pyarrow's `str()` writes it.

    Returns:
        One of `TYPE_NAMES`.

    Raises:
        LockV1Error: `schema.invalid_field` for an Arrow type outside the vocabulary.
    """
    listed = _ARROW_LIST.fullmatch(arrow_type)
    name = _arrow_scalar(listed.group(1) if listed else arrow_type)
    if name is None:
        fail("schema.invalid_field", f"Arrow type {arrow_type!r} is not allowed")
    return f"list<{name}>" if listed else name


def _arrow_scalar(arrow_type: str) -> str | None:
    """Name the scalar type of an Arrow type, or None."""
    if _ARROW_DICTIONARY.fullmatch(arrow_type):
        return "string"
    return _ARROW_SCALARS.get(arrow_type)


def float_from_bits(hex_digits: str) -> float:
    """Read a `float64` from its 16 hex digits, high byte first.

    Args:
        hex_digits: The IEEE 754 bit pattern.

    Returns:
        The binary64 value, which may be NaN or an infinity.
    """
    return struct.unpack(">d", bytes.fromhex(hex_digits))[0]


def convert(type_name: str, value: object) -> object:
    """Convert a source or carrier value to its declared type.

    The rules are those of "Schema-Declared Typing" and "The Record Carrier" in
    the lock specification. Text is `str`, a number written as text is a
    `Number`, and a binary integer, binary64 value, or boolean is `int`,
    `float`, or `bool`.

    Args:
        type_name: The column's declared type, one of `TYPE_NAMES`.
        value: The source value, or `None` for a null.

    Returns:
        The typed value, which `map_value` checks against the type's domain.

    Raises:
        LockV1Error: `canonical.type_mismatch` for a value in another form than its
            type takes; `canonical.integer_out_of_domain` and
            `canonical.float_not_finite` for a number outside its type's domain; and
            `date.invalid` for a malformed date.
    """
    if value is None:
        return None
    item_type = _item_type(type_name, value)
    if item_type is not None:
        return [convert(item_type, item) for item in cast("list[object]", value)]
    typed = _convert_scalar(type_name, value)
    if typed is None:
        kind = "number" if isinstance(value, Number) else type(value).__name__
        fail("canonical.type_mismatch", f"a {kind} in a {type_name} column")
    return typed


def _item_type(type_name: str, value: object) -> str | None:
    """Name a list type's item type, once the value is a list."""
    if not type_name.startswith("list<"):
        return None
    if not isinstance(value, list):
        fail("canonical.type_mismatch", f"not a list in a {type_name} column")
    return type_name[5:-1]


def _convert_scalar(type_name: str, value: object) -> object:
    """Convert one non-null scalar, or return None."""
    if isinstance(value, bool):
        return value if type_name == "bool" else None
    if isinstance(value, Number):
        if type_name == "int":
            return _integer_text(value.text)
        return _decimal_text(value.text) if type_name == "float64" else None
    if isinstance(value, str):
        if type_name == "date32":
            return parse_date(value)
        return value if type_name == "string" else None
    if isinstance(value, int) and type_name in {"int", "date32"}:
        return value
    if isinstance(value, int) and type_name == "float64":
        try:
            return float(value)
        except OverflowError:
            fail("canonical.float_not_finite", "an integer beyond the float64 range")
    if isinstance(value, float) and type_name == "float64":
        return value
    return None


def _integer_text(text: str) -> int:
    """Read integer text in an `int` column."""
    if not _INTEGER_TEXT.fullmatch(text) or text == "-0":
        fail("canonical.type_mismatch", f"not integer text: {text!r}")
    if not in_domain(text):
        fail("canonical.integer_out_of_domain", text)
    return int(text)


def _decimal_text(text: str) -> float:
    """Read decimal text in a `float64` column."""
    if not _DECIMAL_TEXT.fullmatch(text):
        fail("canonical.type_mismatch", f"not decimal text: {text!r}")
    value = float(text)
    if math.isinf(value):
        fail("canonical.float_not_finite", text)
    return value


def map_value(type_name: str, value: object, *, nullable: bool = True) -> object:
    """Map a typed value to its JSON value.

    Args:
        type_name: The column's declared type, one of `TYPE_NAMES`.
        value: The typed value.
        nullable: Whether the column may hold a null.

    Returns:
        The JSON value that enters canonical JSON.

    Raises:
        LockV1Error: `canonical.null_not_allowed` for a null in a non-nullable column
            or in a list; `canonical.type_mismatch` for a value of another type; and
            `canonical.integer_out_of_domain`, `canonical.float_not_finite`,
            `canonical.invalid_unicode`, or `canonical.date_out_of_range` for a
            value outside its type's domain.
    """
    if value is None:
        if not nullable:
            fail("canonical.null_not_allowed", "null in a non-nullable column")
        return None
    item_type = _item_type(type_name, value)
    if item_type is not None:
        value = cast("list[object]", value)
        if any(item is None for item in value):
            fail("canonical.null_not_allowed", "null list element")
        return [map_value(item_type, item, nullable=False) for item in value]
    if isinstance(value, bool) != (type_name == "bool"):
        fail("canonical.type_mismatch", f"{value!r} in a {type_name} column")
    if type_name == "bool":
        return value
    if type_name in {"int", "date32"} and type(value) is int:
        if type_name == "date32":
            return format_date(value)
        if abs(value) > MAX_INTEGER:
            fail("canonical.integer_out_of_domain", show_integer(value))
        return value
    if type_name == "float64" and isinstance(value, float):
        if not math.isfinite(value):
            fail("canonical.float_not_finite", repr(value))
        return value
    if type_name == "string" and type(value) is str:
        return check_text(value)
    fail("canonical.type_mismatch", f"{value!r} in a {type_name} column")

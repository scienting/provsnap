# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""JSON text from outside: nested payloads and the record carrier.

Implements "Nesting Limit", "Source-Text Columns and Computed Values", and
"The Record Carrier" in the lock specification (`docs/spec/lock-v1.md`), for
text. A nested payload is kept whole in one string column as its RFC 8785
text, and the record carrier is a file of records, one JSON object per line.
ADR 0018, Canonical JSON and the Number Domain, holds the rule for a nested
payload.

Every text is first checked for its nesting depth, without parsing. It is then
read with the standard library's JSON reader under three changes. A repeated
key is an error, the tokens `NaN`, `Infinity`, and `-Infinity` are
rejected, and a number token is read by the rules of "Schema-Declared Typing"
in the lock specification.
"""

import json
from collections.abc import Callable, Iterator
from typing import override

from provsnap._core.canonical import (
    MAX_NESTING,
    JsonValue,
    canonical_json,
    check_string,
    decode_utf8,
    misuse,
    type_mismatch,
)
from provsnap._core.errors import (
    ColumnMismatchError,
    DuplicateKeyError,
    DuplicateRecordIdError,
    InvalidRecordValueError,
    NestingTooDeepError,
    TypeMismatchError,
)
from provsnap._core.license_ids import is_license_id
from provsnap._core.schema import UNDESCRIBED_RESERVED_COLUMNS, Schema
from provsnap._core.values import (
    LIST_ITEM_TYPES,
    convert_source_value,
    float64_from_decimal_text,
    int_from_integer_text,
)

_NUMBER_TYPES = frozenset({"int", "float64"})
_JSON_WHITESPACE = b" \t\r"
_OPENING = frozenset("[{")
_CLOSING = frozenset("]}")


class _NumberToken:
    """A number token of a carrier line, kept as text until its type is known."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        """Keep the token.

        Args:
            text: The token as the line spells it, such as `1.80`.
        """
        self.text = text

    @override
    def __repr__(self) -> str:
        """Show the token as the line spells it.

        Returns:
            The token's text.
        """
        return self.text


def check_text_depth(text: str) -> None:
    """Check that JSON text nests at most 32 deep.

    The check counts brackets outside strings in one pass from left to right,
    without parsing, so that no reader meets a text deep enough to exhaust
    its stack. Each character is read once, so hostile text costs no more
    than its length.

    Args:
        text: The JSON text.

    Raises:
        InternalError: If `text` is not a `str`.
        NestingTooDeepError: If arrays and objects nest more than 32 deep.
    """
    if type(text) is not str:
        raise misuse(text, "JSON text")
    _check_depth(iter(text))


def _check_depth(characters: Iterator[str]) -> None:
    # One shared iterator, so each character is consumed once: a string is
    # read to its closing quote by the inner loop, and the escaped character
    # after a backslash is consumed there too. A text that ends inside a
    # string is left for the reader, which refuses it.
    depth = 0
    for character in characters:
        if character == '"':
            for inside in characters:
                if inside == '"':
                    break
                if inside == "\\":
                    next(characters, None)
        elif character in _OPENING:
            depth += 1
            if depth > MAX_NESTING:
                msg = f"the JSON text nests more than {MAX_NESTING} deep"
                raise NestingTooDeepError(msg)
        elif character in _CLOSING:
            depth -= 1


def payload_text(text: str) -> str:
    """Return the value of a nested payload's column.

    The payload is parsed as JSON, every number token becomes the nearest
    binary64 value, and the result is serialized as canonical JSON. So an
    integer beyond 2^53 can lose its last digits, and a trailing zero is not
    kept: a value whose exact digits matter needs a column of its own. Text
    that begins with `U+FEFF` is not JSON.

    Args:
        text: The payload's JSON text, taken from a larger value.

    Returns:
        The payload's RFC 8785 text, which the `string` column holds.

    Raises:
        InternalError: If `text` is not a `str`.
        TypeMismatchError: If it is not JSON. `NaN` and `Infinity` are
            not JSON.
        DuplicateKeyError: If an object has one key twice, after escapes are
            decoded.
        FloatNotFiniteError: If a number token rounds to an infinity.
        InvalidUnicodeError: If a string or a key holds a surrogate.
        NestingTooDeepError: If it nests more than 32 deep.

    Examples:
        >>> payload_text('{"b": [1.0, 0.10], "a": null}')
        '{"a":null,"b":[1,0.1]}'
    """
    check_text_depth(text)
    value: JsonValue = _parse_json(
        lambda: json.loads(
            text,
            object_pairs_hook=_payload_object,
            # `json` reads a token with a fraction or an exponent through
            # `float()`, which rounds to nearest, ties to even; an integer
            # token is read by the same rule, as decimal text.
            parse_int=float64_from_decimal_text,
            parse_constant=_reject_constant,
        )
    )
    return canonical_json(value).decode()


def payload_from_body(body: bytes) -> str:
    """Return the column value of a payload that is a whole response body.

    The body is a whole text input, so it is decoded as UTF-8 and may not
    start with a byte-order mark.

    Args:
        body: The bytes of the response body.

    Returns:
        The payload's RFC 8785 text, as `payload_text` gives it.

    Raises:
        InternalError: If `body` is not `bytes`.
        InvalidUnicodeError: If the body is not UTF-8 or starts with a
            byte-order mark.
        TypeMismatchError: As `payload_text` does.
        DuplicateKeyError: As `payload_text` does.
        FloatNotFiniteError: As `payload_text` does.
        NestingTooDeepError: As `payload_text` does.
    """
    return payload_text(decode_utf8(body))


def parse_carrier_line(schema: Schema, line: bytes) -> dict[str, object]:
    """Read one line of the record carrier as a record.

    The line is one JSON object. It has a member for every described column
    and for `_license`, and it may have members for the other five reserved
    columns, which are ignored. Each value is read by its column's declared
    type: a number token as integer text or decimal text, a string as a
    string, or a date string for a `date32`.

    Args:
        schema: The record set's schema, from `parse_schema`.
        line: The bytes of the line, without its linefeed.

    Returns:
        The record: each described column with its typed value, and
        `_license`, ready for `record_sha256` and `license_root`.

    Raises:
        InternalError: If `line` is not `bytes`.
        InvalidUnicodeError: If the line is not well-formed UTF-8, starts
            with a byte-order mark, or holds a surrogate.
        TypeMismatchError: If the line is not JSON, or a value is in the
            wrong JSON form for its column.
        NestingTooDeepError: If the line nests more than 32 deep.
        ColumnMismatchError: If the line is not an object, or a member is
            missing, unknown, or repeated.
        InvalidRecordValueError: If `_license` is not a license ID.
        IntegerOutOfDomainError: If an integer lies outside the domain.
        FloatNotFiniteError: If a number token rounds to an infinity.
        InvalidDateError: If a date string is malformed or impossible.
    """
    text = decode_utf8(line)
    check_text_depth(text)
    members = _parse_json(
        lambda: json.loads(
            text,
            object_pairs_hook=_carrier_object,
            parse_float=_NumberToken,
            parse_int=_NumberToken,
            parse_constant=_reject_constant,
        )
    )
    if type(members) is not dict:
        msg = f"a carrier line is a JSON object, not {type(members).__name__}"
        raise ColumnMismatchError(msg)
    described = {field.name for field in schema.fields}
    absent = (described | {"_license"}) - members.keys()
    extra = members.keys() - described - UNDESCRIBED_RESERVED_COLUMNS
    if absent or extra:
        msg = (
            "a carrier line holds every described column and _license, and"
            f" else only reserved columns; it lacks {sorted(absent)} and has"
            f" {sorted(map(str, extra))}"
        )
        raise ColumnMismatchError(msg)
    license_id = members["_license"]
    if not is_license_id(license_id):
        msg = f"_license {license_id!r} is not a license ID"
        raise InvalidRecordValueError(msg)
    record = {
        field.name: _carrier_value(field.type_name, members[field.name])
        for field in schema.fields
    }
    record["_license"] = license_id
    return record


def parse_carrier_file(schema: Schema, data: bytes) -> list[dict[str, object]]:
    """Read a whole carrier file, one record per line.

    Each line is one JSON object followed by a linefeed, and JSON whitespace
    around the object is allowed. An empty file is an empty record set.

    Args:
        schema: The record set's schema, from `parse_schema`.
        data: The bytes of the file.

    Returns:
        The records, in the file's order, as `parse_carrier_line` reads them.

    Raises:
        InternalError: If `data` is not `bytes`.
        TypeMismatchError: If the file does not end with a linefeed, or has
            a line with nothing but JSON whitespace; or as
            `parse_carrier_line` does.
        DuplicateRecordIdError: If two records have one `_id`.
        ProvsnapError: Each error that `parse_carrier_line` raises.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    if not data:
        return []
    if not data.endswith(b"\n"):
        msg = "a carrier file ends with a line feed"
        raise TypeMismatchError(msg)
    records: list[dict[str, object]] = []
    seen: set[object] = set()
    for number, line in enumerate(data[:-1].split(b"\n"), start=1):
        if not line.strip(_JSON_WHITESPACE):
            msg = f"line {number} of the carrier file holds no record"
            raise TypeMismatchError(msg)
        record = parse_carrier_line(schema, line)
        if record["_id"] in seen:
            msg = f"two records of the carrier file have the _id {record['_id']}"
            raise DuplicateRecordIdError(msg)
        seen.add(record["_id"])
        records.append(record)
    return records


def _parse_json[T](load: Callable[[], T]) -> T:
    # Runs one `json.loads` call over a text whose depth has been checked.
    try:
        return load()
    except json.JSONDecodeError as error:
        # The reader's own message and position vary between Python versions,
        # so they stay in the chained cause.
        msg = "the text is not JSON"
        raise TypeMismatchError(msg) from error


def _reject_constant(token: str) -> None:
    msg = f"the text is not JSON: {token} is not a JSON value"
    raise TypeMismatchError(msg)


def _payload_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    members: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in members:
            msg = f"a payload object has the key {check_string(key)!r} twice"
            raise DuplicateKeyError(msg)
        members[key] = value
    return members


def _carrier_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    members: dict[str, object] = {}
    for key, value in pairs:
        if key in members:
            msg = f"the member {check_string(key)!r} occurs twice"
            raise ColumnMismatchError(msg)
        members[key] = value
    return members


def _carrier_value(type_name: str, value: object) -> object:
    # A value must have the JSON form of its declared type; any other form is
    # a type mismatch.
    if value is None:
        return None
    if type(value) is _NumberToken:
        if type_name not in _NUMBER_TYPES:
            msg = f"a column of type {type_name} takes no number token"
            raise TypeMismatchError(msg)
        return (
            int_from_integer_text(value.text)
            if type_name == "int"
            else float64_from_decimal_text(value.text)
        )
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is not None:
        if type(value) is not list:
            raise type_mismatch(value, f"an array for a column of type {type_name}")
        return [_carrier_value(item_type, item) for item in value]
    if type_name in _NUMBER_TYPES:
        raise type_mismatch(value, f"a number token for a column of type {type_name}")
    return convert_source_value(type_name, value)

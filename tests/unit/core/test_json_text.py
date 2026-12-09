# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for nested payloads and the record carrier.

Covers "Source-Text Columns and Computed Values", "Nesting Limit", and
"The Record Carrier" in the lock specification (`docs/spec/lock-v1.md`).
"""

from collections.abc import Iterator

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core import json_text
from provsnap._core.errors import (
    ColumnMismatchError,
    DuplicateKeyError,
    DuplicateRecordIdError,
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidDateError,
    InvalidRecordValueError,
    InvalidUnicodeError,
    NestingTooDeepError,
    TypeMismatchError,
)
from provsnap._core.json_text import (
    check_text_depth,
    parse_carrier_file,
    parse_carrier_line,
    payload_from_body,
    payload_text,
)
from provsnap._core.records import record_sha256
from provsnap._core.schema import parse_schema

SCHEMA = parse_schema(
    {
        "fields": [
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
                "basis": "release",
                "bound": "exact",
                "accession": True,
            },
            {
                "name": "_public_precision",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "count",
                "type": "int",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "flag",
                "type": "bool",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "mass",
                "type": "float64",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "masses",
                "type": "list<float64>",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
            {
                "name": "text",
                "type": "string",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
        ]
    }
)

BASE = (
    '"_id": "demo.item:1", "_public_on": "2021-09-29", "_public_precision": "day",'
    ' "_license": "CC0-1.0"'
)


def _line(members: str) -> bytes:
    return ("{" + BASE + ", " + members + "}").encode()


MEMBERS = (
    "a carrier line holds every described column and _license, and else only"
    " reserved columns; it lacks "
)
FULL = '"count": 2, "flag": true, "mass": 1.80, "masses": [1, 2.50], "text": "x"'


@pytest.mark.parametrize(
    ("text", "canonical"),
    [
        (
            '{"b": [1.0, 1E2, 0.10], "a": {"z": null}}',
            '{"a":{"z":null},"b":[1,100,0.1]}',
        ),
        ("9007199254740993", "9007199254740992"),
        ('  ["\\u00e9", true, false]\n', '["' + chr(0xE9) + '",true,false]'),
        ('{"\\u0061": 1}', '{"a":1}'),
        ("[]", "[]"),
        ('"\\ud83d\\ude00"', '"\U0001f600"'),
    ],
)
def test_a_payload_becomes_its_canonical_text(text: str, canonical: str) -> None:
    """Members sort, whitespace goes, and every number is a `float64`."""
    assert payload_text(text) == canonical


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ('{"a": 1, "a": 2}', "a"),
        ('{"a": 1, "\\u0061": 2}', "a"),
        ('[{"b": {"c": 1, "c": 1}}]', "c"),
    ],
)
def test_a_payload_key_occurs_once_per_object(text: str, key: str) -> None:
    """Keys are compared after their escapes are decoded, at any depth."""
    message = f"a payload object has the key {key!r} twice"
    with raises_exactly(DuplicateKeyError, message):
        payload_text(text)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_a_payload_has_no_non_finite_token(token: str) -> None:
    """Those tokens are not JSON."""
    message = f"the text is not JSON: {token} is not a JSON value"
    with raises_exactly(TypeMismatchError, message):
        payload_text(f'{{"a": {token}}}')


@pytest.mark.parametrize(
    "text", ["", "{'a': 1}", "[1,]", "[1] [2]", '"a\tb"', "// x\n1", chr(0xFEFF) + "[]"]
)
def test_a_payload_that_is_not_json_is_a_mismatch(text: str) -> None:
    """Text outside RFC 8259 fails, with the reader's error as its cause."""
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        payload_text(text)


def test_a_payload_number_that_overflows_is_rejected() -> None:
    """A token beyond the `float64` range."""
    with raises_exactly(FloatNotFiniteError, "inf is not a finite float64"):
        payload_text('{"a": 1e999}')


def test_a_payload_string_is_a_string_of_scalar_values() -> None:
    """A lone surrogate escape is invalid Unicode."""
    message = "U+D800 is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, message):
        payload_text('["\\ud800"]')
    with raises_exactly(InvalidUnicodeError, message):
        payload_text('{"\\ud800": 1}')


DEEP_TEXT = "the JSON text nests more than 32 deep"


def test_json_text_nests_at_most_32_deep() -> None:
    """The depth is counted before parsing, so no reader exhausts its stack."""
    assert payload_text("[" * 32 + "]" * 32) == "[" * 32 + "]" * 32
    for text in ("[" * 33 + "]" * 33, '{"a":' * 33 + "1" + "}" * 33, "[" * 100_000):
        with raises_exactly(NestingTooDeepError, DEEP_TEXT):
            payload_text(text)


def test_brackets_inside_strings_do_not_count() -> None:
    """Only brackets outside strings open a level, escaped quotes included."""
    inner = '"' + "[" * 40 + '\\" {' * 40 + '"'
    check_text_depth("[" * 32 + inner + "]" * 32)
    assert payload_text("[" + inner + "]") == "[" + inner + "]"


def test_closing_brackets_lower_the_depth() -> None:
    """Siblings never add up: each closes before the next opens."""
    check_text_depth("[" + "[]," * 100 + "[]]")
    check_text_depth("[" * 31 + "{}" * 50 + "]" * 31)


def test_a_close_lowers_the_depth_by_one_level() -> None:
    """After a close, the count resumes one level up, not from the top."""
    check_text_depth("[" * 32 + "]" + "[" + "]" * 32)
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        check_text_depth("[" * 32 + "]" + "[[")
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        check_text_depth("[" * 32 + "]]" + "[[[")


def test_a_string_ends_at_its_first_unescaped_quote() -> None:
    """Brackets after a string count, and an escaped quote ends nothing."""
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        check_text_depth('"a"' + "[" * 33)
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        check_text_depth('["a", "b", ' + "[" * 32)
    backslash = chr(0x5C)
    # An escaped backslash: the quote after it ends the string.
    check_text_depth('"' + backslash * 2 + '"' + "[" * 32)
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        check_text_depth('"' + backslash * 2 + '"' + "[" * 33)
    # An escaped quote, alone or after an escaped backslash: the string goes on.
    check_text_depth('"' + backslash + '"' + "[" * 33 + '"')
    check_text_depth('"' + backslash * 3 + '"' + "{" * 33 + '"')


@pytest.mark.parametrize("text", ['"', '"\\', '"abc\\', '["a\\'])
def test_a_text_that_ends_inside_a_string_is_left_to_the_reader(text: str) -> None:
    """The depth check returns, and the reader refuses the text."""
    check_text_depth(text)
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        payload_text(text)


HOSTILE = {
    "escaped quotes in an unterminated string": '"' + '\\"' * 500_000,
    "brackets in an unterminated string": '"' + "[{" * 500_000,
    "backslashes in a string": '"' + "\\" * 1_000_000 + '"',
    "nesting that closes again": ("[" * 32 + "]" * 32) * 16_384,
}
"""Texts of about one megabyte that a scan from every quote takes quadratic time on."""


def _counted(text: str, tally: list[str]) -> Iterator[str]:
    for character in text:
        tally.append(character)
        yield character


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_the_depth_check_reads_each_character_once(name: str) -> None:
    """The scan's work is the text's length, so hostile text costs no more."""
    text = HOSTILE[name]
    tally: list[str] = []
    json_text._check_depth(_counted(text, tally))  # noqa: SLF001 - the scan itself, to count what it reads
    assert len(tally) == len(text)
    check_text_depth(text)


def test_the_depth_check_stops_at_the_33rd_level() -> None:
    """A megabyte of open brackets is refused after 33 characters."""
    tally: list[str] = []
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        json_text._check_depth(_counted("[" * 1_000_000, tally))  # noqa: SLF001 - the scan itself, to count what it reads
    assert len(tally) == 33


def test_hostile_text_reaches_the_reader() -> None:
    """A payload and a carrier line of hostile text are refused as not JSON."""
    text = HOSTILE["escaped quotes in an unterminated string"]
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        payload_text(text)
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        parse_carrier_line(SCHEMA, text.encode())


def test_check_text_depth_takes_only_text() -> None:
    """Bytes are a defect in the caller."""
    with raises_exactly(InternalError, "expected JSON text, not bytes"):
        check_text_depth(untyped(b"[]"))


def test_a_payload_is_text() -> None:
    """Bytes are decoded first, as a whole body or by the caller."""
    with raises_exactly(InternalError, "expected JSON text, not bytes"):
        payload_text(untyped(b"{}"))


def test_a_payload_body_is_a_whole_text_input() -> None:
    """A body is decoded as UTF-8 and may not start with a byte-order mark."""
    assert payload_from_body(b'{"b": 1, "a": [2.50]}') == '{"a":[2.5],"b":1}'
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        payload_from_body(b'\xef\xbb\xbf{"a": 1}')
    with raises_exactly(
        InvalidUnicodeError, "the bytes are not well-formed UTF-8 at offset 6"
    ):
        payload_from_body(b'{"a": \xff}')


def test_payload_text_that_begins_with_u_feff_is_not_json() -> None:
    """Inside a larger value, a leading `U+FEFF` is not a byte-order mark."""
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        payload_text(chr(0xFEFF) + '{"a": 1}')


def test_a_carrier_line_reads_each_value_by_its_type() -> None:
    """Number tokens are read as integer text or decimal text."""
    record = parse_carrier_line(
        SCHEMA, _line(FULL + ', "_source": 1, "_release": null')
    )
    assert record == {
        "_id": "demo.item:1",
        "_public_on": 18899,
        "_public_precision": "day",
        "count": 2,
        "flag": True,
        "mass": 1.8,
        "masses": [1.0, 2.5],
        "text": "x",
        "_license": "CC0-1.0",
    }
    assert type(record["masses"][0]) is float  # ty: ignore[not-subscriptable]
    assert record_sha256(SCHEMA, record) == record_sha256(
        SCHEMA, parse_carrier_line(SCHEMA, _line(FULL.replace("1.80", "1.8")))
    )


def test_nulls_are_read_as_null() -> None:
    """Any nullable column may hold null."""
    record = parse_carrier_line(
        SCHEMA,
        _line(
            '"count": null, "flag": null, "mass": null, "masses": null, "text": null'
        ),
    )
    assert record["count"] is None
    assert record["masses"] is None


@pytest.mark.parametrize(
    ("members", "message"),
    [
        (
            FULL.replace('"count": 2, ', ""),
            MEMBERS + "['count'] and has []",
        ),
        (
            FULL + ', "surprise": 1',
            MEMBERS + "[] and has ['surprise']",
        ),
        (
            FULL + ', "_record_sha256": "x", "_score": 1',
            MEMBERS + "[] and has ['_score']",
        ),
    ],
)
def test_a_carrier_line_has_exactly_its_members(members: str, message: str) -> None:
    """Every described column and _license; reserved ones may be added."""
    with raises_exactly(ColumnMismatchError, message):
        parse_carrier_line(SCHEMA, _line(members))


def test_a_carrier_line_needs_a_license() -> None:
    """_license is a required member."""
    line = _line(FULL).replace(b', "_license": "CC0-1.0"', b"")
    message = (
        "a carrier line holds every described column and _license, and else only"
        " reserved columns; it lacks ['_license'] and has []"
    )
    with raises_exactly(ColumnMismatchError, message):
        parse_carrier_line(SCHEMA, line)


def test_a_member_occurs_once() -> None:
    """A repeated member is a column mismatch."""
    with raises_exactly(ColumnMismatchError, "the member 'count' occurs twice"):
        parse_carrier_line(SCHEMA, _line(FULL + ', "count": 2'))


@pytest.mark.parametrize("value", ['"CC BY"', "null", "1", '""'])
def test_the_license_is_a_license_id(value: str) -> None:
    """Anything else is an invalid value."""
    line = _line(FULL).replace(b'"CC0-1.0"', value.encode())
    message = f"_license {eval(value.replace('null', 'None'))!r} is not a license ID"  # noqa: S307 - the literal is one of the four above
    with raises_exactly(InvalidRecordValueError, message):
        parse_carrier_line(SCHEMA, line)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            ("1.80", '"1.80"'),
            "expected a number token for a column of type float64, not str",
        ),
        (
            ('"count": 2', '"count": "2"'),
            "expected a number token for a column of type int, not str",
        ),
        (('"text": "x"', '"text": 3'), "a column of type string takes no number token"),
        (('"flag": true', '"flag": 1'), "a column of type bool takes no number token"),
        (
            ('"flag": true', '"flag": "true"'),
            "a source value of type str does not convert to bool",
        ),
        (
            ('"text": "x"', '"text": ["x"]'),
            "a source value of type list does not convert to string",
        ),
        (
            ('"text": "x"', '"text": {"a": 1}'),
            "a source value of type dict does not convert to string",
        ),
        (
            ('"masses": [1, 2.50]', '"masses": 1'),
            "a column of type list<float64> takes no number token",
        ),
        (
            ('"masses": [1, 2.50]', '"masses": "1"'),
            "expected an array for a column of type list<float64>, not str",
        ),
        (
            ('"masses": [1, 2.50]', '"masses": ["1"]'),
            "expected a number token for a column of type float64, not str",
        ),
        (('"count": 2', '"count": 2.0'), "'2.0' is not integer text"),
        (('"count": 2', '"count": -0'), "'-0' is not integer text"),
        (('"count": 2', '"count": 2e0'), "'2e0' is not integer text"),
    ],
)
def test_a_value_has_the_json_form_of_its_type(
    change: tuple[str, str], message: str
) -> None:
    """A string in a number column, or a number in a string column, fails."""
    line = _line(FULL.replace(*change))
    with raises_exactly(TypeMismatchError, message):
        parse_carrier_line(SCHEMA, line)


def test_a_carrier_date_is_a_date_string() -> None:
    """A malformed date and a day count both fail."""
    line = _line(FULL).replace(b'"2021-09-29"', b'"2021-9-29"')
    message = "'2021-9-29' is not a date string of the form YYYY-MM-DD"
    with raises_exactly(InvalidDateError, message):
        parse_carrier_line(SCHEMA, line)
    line = _line(FULL).replace(b'"2021-09-29"', b"18899")
    with raises_exactly(
        TypeMismatchError, "a column of type date32 takes no number token"
    ):
        parse_carrier_line(SCHEMA, line)


def test_carrier_numbers_keep_their_rules() -> None:
    """The integer domain and the `float64` range hold."""
    message = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
    with raises_exactly(IntegerOutOfDomainError, message):
        parse_carrier_line(
            SCHEMA, _line(FULL.replace('"count": 2', '"count": 9007199254740992'))
        )
    with raises_exactly(FloatNotFiniteError, "inf is not a finite float64"):
        parse_carrier_line(SCHEMA, _line(FULL.replace("1.80", "1e999")))


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (b"", "the text is not JSON"),
        (b"{", "the text is not JSON"),
        (b'{"a": NaN}', "the text is not JSON: NaN is not a JSON value"),
    ],
)
def test_a_carrier_line_is_json(line: bytes, message: str) -> None:
    """An empty line, a broken object, and a NaN are not JSON."""
    with raises_exactly(TypeMismatchError, message):
        parse_carrier_line(SCHEMA, line)


@pytest.mark.parametrize(
    ("line", "kind"),
    [(b"[]", "list"), (b'"x"', "str"), (b"1", "_NumberToken"), (b"null", "NoneType")],
)
def test_a_carrier_line_that_is_not_an_object_lacks_its_members(
    line: bytes, kind: str
) -> None:
    """JSON that is not an object holds no member."""
    message = f"a carrier line is a JSON object, not {kind}"
    with raises_exactly(ColumnMismatchError, message):
        parse_carrier_line(SCHEMA, line)


def test_a_carrier_line_nests_at_most_32_deep() -> None:
    """A deep line fails by the depth count, before it is parsed."""
    line = _line(FULL.replace('"text": "x"', '"text": ' + "[" * 40 + "]" * 40))
    with raises_exactly(NestingTooDeepError, DEEP_TEXT):
        parse_carrier_line(SCHEMA, line)


def test_a_carrier_line_is_bytes() -> None:
    """Text is a defect in the caller."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        parse_carrier_line(SCHEMA, untyped("{}"))


def test_a_carrier_line_is_utf8_without_a_byte_order_mark() -> None:
    """The line is a whole text input."""
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        parse_carrier_line(SCHEMA, b"\xef\xbb\xbf" + _line(FULL))
    with raises_exactly(
        InvalidUnicodeError, "the bytes are not well-formed UTF-8 at offset 1"
    ):
        parse_carrier_line(SCHEMA, b"{\xff}")


def test_a_value_may_start_with_u_feff() -> None:
    """Inside a value, `U+FEFF` is an ordinary character and is kept."""
    line = _line(FULL.replace('"text": "x"', '"text": "\\ufeffx"'))
    assert parse_carrier_line(SCHEMA, line)["text"] == chr(0xFEFF) + "x"


def _record_line(number: int) -> bytes:
    return _line(FULL).replace(b"demo.item:1", f"demo.item:{number}".encode())


def test_a_carrier_file_holds_one_record_per_line() -> None:
    """Records come back in the file's order."""
    data = _record_line(2) + b"\n" + _record_line(1) + b"\n"
    records = parse_carrier_file(SCHEMA, data)
    assert [record["_id"] for record in records] == ["demo.item:2", "demo.item:1"]


def test_an_empty_carrier_file_is_an_empty_record_set() -> None:
    """No bytes, no records."""
    assert parse_carrier_file(SCHEMA, b"") == []


def test_json_whitespace_around_an_object_is_allowed() -> None:
    """Spaces, tabs, and a carriage return before the linefeed are harmless."""
    data = b" \t" + _record_line(1) + b" \r\n" + _record_line(2) + b"\r\n"
    assert len(parse_carrier_file(SCHEMA, data)) == 2


def test_a_carrier_file_ends_with_a_line_feed() -> None:
    """The last line needs its linefeed too."""
    data = _record_line(1) + b"\n" + _record_line(2)
    with raises_exactly(TypeMismatchError, "a carrier file ends with a line feed"):
        parse_carrier_file(SCHEMA, data)


@pytest.mark.parametrize("blank", [b"", b" ", b"\t \r"])
def test_a_line_with_no_record_is_rejected(blank: bytes) -> None:
    """A line of nothing but JSON whitespace is not a record."""
    data = _record_line(1) + b"\n" + blank + b"\n" + _record_line(2) + b"\n"
    with raises_exactly(
        TypeMismatchError, "line 2 of the carrier file holds no record"
    ):
        parse_carrier_file(SCHEMA, data)


def test_a_line_with_other_whitespace_is_not_json() -> None:
    """A form feed is not JSON whitespace, so the line is not blank but not JSON."""
    with raises_exactly(TypeMismatchError, "the text is not JSON"):
        parse_carrier_file(SCHEMA, b"\x0c\n")


def test_two_records_of_a_file_may_not_share_an_id() -> None:
    """A repeated _id is a duplicate, wherever it repeats."""
    data = _record_line(1) + b"\n" + _record_line(2) + b"\n" + _record_line(1) + b"\n"
    message = "two records of the carrier file have the _id demo.item:1"
    with raises_exactly(DuplicateRecordIdError, message):
        parse_carrier_file(SCHEMA, data)


def test_a_carrier_file_starts_without_a_byte_order_mark() -> None:
    """The first line is a whole text input like any other."""
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        parse_carrier_file(SCHEMA, b"\xef\xbb\xbf" + _record_line(1) + b"\n")


def test_each_line_of_a_file_is_read_as_a_carrier_line() -> None:
    """A bad line fails with the condition of its own defect."""
    data = _record_line(1) + b"\n[]\n"
    with raises_exactly(
        ColumnMismatchError, "a carrier line is a JSON object, not list"
    ):
        parse_carrier_file(SCHEMA, data)


def test_a_carrier_file_is_bytes() -> None:
    """Text is a defect in the caller."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        parse_carrier_file(SCHEMA, untyped(""))

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for digest strings, text, canonical JSON, and the lock IDs.

Covers "Encodings" and "The `snapshot_id` and `licensing_id` Identifiers" in the
lock specification (`docs/spec/lock-v1.md`), and ADR 0018.
"""

import hashlib
from typing import cast

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core import canonical
from provsnap._core.canonical import (
    MAX_INTEGER,
    JsonValue,
    canonical_json,
    check_float,
    check_integer,
    check_string,
    decode_utf8,
    digest,
    format_digest,
    is_digest_string,
    licensing_id,
    snapshot_id,
    type_mismatch,
)
from provsnap._core.errors import (
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidUnicodeError,
    NestingTooDeepError,
    TypeMismatchError,
)

EMPTY = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class _Text(str):
    __slots__ = ()


class _Number(int):
    __slots__ = ()


def _nested(depth: int) -> JsonValue:
    value: JsonValue = []
    for _ in range(depth):
        value = [value]
    return value


def _unchecked(value: object) -> JsonValue:
    return cast("JsonValue", value)


def test_type_mismatch_names_what_was_expected_and_what_was_given() -> None:
    """The error names the expected kind and the type of the value."""
    error = type_mismatch(1.5, "bytes")
    assert type(error) is TypeMismatchError
    assert str(error) == "expected bytes, not float"


def test_digest_is_sha256_with_its_prefix() -> None:
    """A digest string is `sha256:` and the lowercase hex of SHA-256."""
    assert digest(b"") == EMPTY
    assert digest(b"abc") == "sha256:" + hashlib.sha256(b"abc").hexdigest()


def test_digest_takes_only_bytes() -> None:
    """Text and byte arrays are a defect in the caller, never encoded."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        digest(untyped("abc"))
    with raises_exactly(InternalError, "expected bytes, not bytearray"):
        digest(untyped(bytearray(b"abc")))


def test_format_digest_writes_32_raw_bytes() -> None:
    """Raw bytes become lowercase hex after the prefix."""
    raw = bytes(range(0xE0, 0x100))
    assert format_digest(raw) == "sha256:" + raw.hex()
    assert format_digest(hashlib.sha256(b"").digest()) == EMPTY


@pytest.mark.parametrize("size", [0, 31, 33])
def test_format_digest_takes_exactly_32_bytes(size: int) -> None:
    """Any other length is a defect in the caller."""
    with raises_exactly(InternalError, f"a SHA-256 digest is 32 bytes, not {size}"):
        format_digest(bytes(size))


def test_format_digest_takes_only_bytes() -> None:
    """Hex text is a defect in the caller."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        format_digest(untyped("00" * 32))


def test_a_digest_string_is_recognized() -> None:
    """The prefix and 64 lowercase hex digits make a digest string."""
    assert is_digest_string(EMPTY)
    assert is_digest_string("sha256:" + "0123456789abcdef" * 4)


@pytest.mark.parametrize(
    "value",
    [
        EMPTY.upper(),
        "sha256:" + "E" * 64,
        EMPTY.removeprefix("sha256:"),
        "SHA256:" + "e" * 64,
        " " + EMPTY,
        EMPTY + "\n",
        EMPTY[:-1],
        EMPTY + "5",
        "sha256:" + "g" * 64,
        EMPTY.encode(),
        _Text(EMPTY),
        None,
    ],
)
def test_anything_else_is_not_a_digest_string(value: object) -> None:
    """Uppercase, a missing prefix, whitespace, and other types are not."""
    assert not is_digest_string(value)


@pytest.mark.parametrize(
    "text",
    ["", "a", "\x00", "\ufeffSELECT 1", "e\u0301", "\U0010ffff", "\ud7ff\ue000"],
)
def test_a_string_of_scalar_values_is_unchanged(text: str) -> None:
    """Scalar values pass as they are, `U+0000` and a leading `U+FEFF` included."""
    assert check_string(text) is text


@pytest.mark.parametrize(
    ("text", "point"),
    [("\ud800", "D800"), ("ab\udfff", "DFFF"), (chr(0xDBFF) + chr(0xDC00), "DBFF")],
)
def test_a_surrogate_is_invalid(text: str, point: str) -> None:
    """The first surrogate code point is named."""
    message = f"U+{point} is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, message):
        check_string(text)


def test_check_string_takes_only_str() -> None:
    """Bytes and a `str` subclass are mismatches."""
    with raises_exactly(TypeMismatchError, "expected a string, not bytes"):
        check_string(b"a")
    with raises_exactly(TypeMismatchError, "expected a string, not _Text"):
        check_string(_Text("a"))


def test_well_formed_utf8_decodes() -> None:
    """Valid bytes decode, and `U+FEFF` after the start is a character."""
    assert decode_utf8(b"caf\xc3\xa9") == "caf\u00e9"
    assert decode_utf8(b"") == ""
    assert decode_utf8(b"a\xef\xbb\xbf") == "a" + chr(0xFEFF)
    # Only the three bytes of the mark are refused, not their neighbors.
    assert decode_utf8(b"\xef\xbb\x80") == chr(0xFEC0)
    assert decode_utf8(b"\xef\xbb\xbe") == chr(0xFEFE)


@pytest.mark.parametrize(
    ("data", "offset"),
    [
        (b"\xff", 0),
        (b"ab\xed\xa0\x80", 2),
        (b"\xc0\xaf", 0),
        (b"abc\xe2\x82", 3),
        (b"\xf4\x90\x80\x80", 0),
    ],
)
def test_ill_formed_utf8_is_invalid(data: bytes, offset: int) -> None:
    """Bad bytes, encoded surrogates, overlong forms, and truncation fail."""
    message = f"the bytes are not well-formed UTF-8 at offset {offset}"
    with raises_exactly(InvalidUnicodeError, message):
        decode_utf8(data)


def test_an_error_of_decoding_holds_no_byte_of_the_input() -> None:
    """It is chained to no decoding error, whose arguments hold every byte."""
    with pytest.raises(InvalidUnicodeError) as caught:
        decode_utf8(b"API_KEY=canary-5d1e\xff")
    assert caught.value.args == ("the bytes are not well-formed UTF-8 at offset 19",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("data", [b"\xef\xbb\xbf", b"\xef\xbb\xbf{}"])
def test_a_whole_text_input_may_not_start_with_a_byte_order_mark(data: bytes) -> None:
    """The mark is rejected and never dropped."""
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        decode_utf8(data)


def test_decode_utf8_takes_only_bytes() -> None:
    """Text is a defect in the caller."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        decode_utf8(untyped("a"))


@pytest.mark.parametrize("value", [0, 1, -1, MAX_INTEGER, -MAX_INTEGER])
def test_an_integer_in_the_domain_is_unchanged(value: int) -> None:
    """The domain is closed at both ends."""
    assert check_integer(value) == value


@pytest.mark.parametrize(
    "value",
    [MAX_INTEGER + 1, -MAX_INTEGER - 1, pytest.param(10**5000, id="5001-digits")],
)
def test_an_integer_outside_the_domain_is_rejected(value: int) -> None:
    """Even an integer too long to print fails with a typed error."""
    message = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
    with raises_exactly(IntegerOutOfDomainError, message):
        check_integer(value)


@pytest.mark.parametrize(
    ("value", "kind"), [(True, "bool"), (1.0, "float"), ("1", "str")]
)
def test_check_integer_takes_only_int(value: object, kind: str) -> None:
    """A bool is not an integer, and neither is an integral float."""
    with raises_exactly(TypeMismatchError, f"expected an integer, not {kind}"):
        check_integer(value)


@pytest.mark.parametrize("value", [0.0, -0.0, 1.5, 5e-324, 1.7976931348623157e308])
def test_a_finite_float_is_unchanged(value: float) -> None:
    """Every finite binary64 value passes."""
    assert check_float(value) is value


@pytest.mark.parametrize(
    ("value", "text"),
    [(float("nan"), "nan"), (float("inf"), "inf"), (float("-inf"), "-inf")],
)
def test_a_float_that_is_not_finite_is_rejected(value: float, text: str) -> None:
    """NaN and both infinities fail."""
    with raises_exactly(FloatNotFiniteError, f"{text} is not a finite float64"):
        check_float(value)


def test_check_float_takes_only_float() -> None:
    """An int is a mismatch, even where it equals a float."""
    with raises_exactly(TypeMismatchError, "expected a float, not int"):
        check_float(1)


def test_canonical_json_sorts_keys_and_drops_whitespace() -> None:
    """Members are sorted, arrays keep their order, and floats are short."""
    value: JsonValue = {
        "b": [3, 1.0, None, True, False],
        "a": {"y": "\u00e9", "x": -0.0},
    }
    expected = b'{"a":{"x":0,"y":"\xc3\xa9"},"b":[3,1,null,true,false]}'
    assert canonical_json(value) == expected


def test_an_integer_and_an_equal_float_give_the_same_bytes() -> None:
    """The two kinds of number serialize by one rule."""
    assert canonical_json(10000) == canonical_json(10000.0) == b"10000"


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ((1, 2), "tuple"),
        ({1, 2}, "set"),
        (b"a", "bytes"),
        (_Text("a"), "_Text"),
        (_Number(1), "_Number"),
        ([1, (2,)], "tuple"),
        ({"a": [{"b": {3}}]}, "set"),
    ],
)
def test_a_value_that_is_not_json_is_a_mismatch(value: object, kind: str) -> None:
    """Exact types only: a subclass or a tuple is never converted."""
    with raises_exactly(TypeMismatchError, f"expected a JSON value, not {kind}"):
        canonical_json(_unchecked(value))


@pytest.mark.parametrize(
    ("value", "kind"), [({1: "a"}, "int"), ({"a": {None: 1}}, "NoneType")]
)
def test_a_key_that_is_not_a_string_is_a_mismatch(value: object, kind: str) -> None:
    """Keys are strings at every depth."""
    message = f"expected a string as an object key, not {kind}"
    with raises_exactly(TypeMismatchError, message):
        canonical_json(_unchecked(value))


def test_a_surrogate_in_a_key_or_a_value_is_invalid() -> None:
    """Both places are checked, at any depth."""
    message = "U+DFFF is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, message):
        canonical_json({"a": {"\udfff": 1}})
    with raises_exactly(InvalidUnicodeError, message):
        canonical_json([["\udfff"]])


def test_numbers_are_checked_at_every_depth() -> None:
    """Out-of-domain integers and non-finite floats fail inside containers."""
    message = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
    with raises_exactly(IntegerOutOfDomainError, message):
        canonical_json({"a": [MAX_INTEGER + 1]})
    with raises_exactly(FloatNotFiniteError, "nan is not a finite float64"):
        canonical_json([{"a": float("nan")}])


def test_integers_only_rejects_every_float() -> None:
    """A lock holds integers only, even an integral float is a mismatch."""
    assert canonical_json({"a": [1, 2]}, integers_only=True) == b'{"a":[1,2]}'
    message = "1.0 is a float, and a lock holds integers only"
    with raises_exactly(TypeMismatchError, message):
        canonical_json({"a": [1.0]}, integers_only=True)


DEEP = "arrays and objects nest more than 32 deep"


def test_values_nest_at_most_32_deep() -> None:
    """32 arrays or objects pass, and 33 fail, by an explicit count."""
    assert canonical_json(_nested(31)) == b"[" * 32 + b"]" * 32
    with raises_exactly(NestingTooDeepError, DEEP):
        canonical_json(_nested(32))
    objects: JsonValue = {"a": 1}
    for _ in range(31):
        objects = {"a": objects}
    canonical_json(objects)
    with raises_exactly(NestingTooDeepError, DEEP):
        canonical_json([objects])
    with raises_exactly(NestingTooDeepError, DEEP):
        canonical_json(_nested(100_000))


def test_a_scalar_inside_the_32nd_level_is_allowed() -> None:
    """Only arrays and objects add a level."""
    value: JsonValue = "x"
    for _ in range(32):
        value = [value]
    assert canonical_json(value) == b"[" * 32 + b'"x"' + b"]" * 32


def test_a_value_that_holds_itself_is_too_deep() -> None:
    """A cycle never loops: its depth grows past the limit."""
    cycle: list[JsonValue] = []
    cycle.append(cycle)
    with raises_exactly(NestingTooDeepError, DEEP):
        canonical_json(cycle)
    loop: dict[str, JsonValue] = {}
    loop["self"] = loop
    with raises_exactly(NestingTooDeepError, DEEP):
        canonical_json(loop)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (2**53, "9007199254740992 exceeds safe integer domain for JSON floats"),
        (float("nan"), "nan is not representable in JCS"),
        (chr(0xD800), "input contains non-UTF-8 codepoints"),
        ({1: 2}, "object keys must be strings"),
        ({1}, "unsupported type: <class 'set'>"),
    ],
)
def test_a_library_refusal_is_an_internal_error(value: object, reason: str) -> None:
    """The wrapper meets only checked values, so a refusal is a defect."""
    dumps = canonical._rfc8785_dumps  # noqa: SLF001 - the wrapper's own mapping
    with raises_exactly(InternalError, f"rfc8785 refused a checked value: {reason}"):
        dumps(_unchecked(value))


def test_the_snapshot_id_is_the_digest_of_the_content() -> None:
    """The ID hashes the parsed value, whatever the member order."""
    content: JsonValue = {"version": "1", "name": "empty", "parents": []}
    expected = digest(b'{"name":"empty","parents":[],"version":"1"}')
    assert snapshot_id(content) == expected
    assert snapshot_id({"parents": [], "name": "empty", "version": "1"}) == expected


def test_the_licensing_id_is_the_digest_of_the_licensing() -> None:
    """The licensing ID follows the same rule."""
    assert licensing_id({"b": 2, "a": 1}) == digest(b'{"a":1,"b":2}')


@pytest.mark.parametrize(
    ("function", "name"), [(snapshot_id, "content"), (licensing_id, "licensing")]
)
def test_an_id_takes_a_json_object_of_integers(function: object, name: str) -> None:
    """Only the numbers that a lock may hold are allowed: 0 to 2^53 - 1."""
    assert callable(function)
    with raises_exactly(InternalError, f"expected {name} as a JSON object, not list"):
        function([])
    with raises_exactly(
        TypeMismatchError, "1.5 is a float, and a lock holds integers only"
    ):
        function({"a": 1.5})
    with raises_exactly(IntegerOutOfDomainError, "a lock holds no negative integer"):
        function({"a": [0, -1]})
    with raises_exactly(
        IntegerOutOfDomainError,
        "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1",
    ):
        function({"a": MAX_INTEGER + 1})
    assert function({"a": [0, MAX_INTEGER]}) == digest(b'{"a":[0,9007199254740991]}')


def test_integers_only_allows_zero_and_the_largest_integer() -> None:
    """The lock domain is closed at both ends, and negative numbers are out."""
    expected = b"[0,9007199254740991]"
    assert canonical_json([0, MAX_INTEGER], integers_only=True) == expected
    assert canonical_json([-1], integers_only=False) == b"[-1]"

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Digest strings, text, canonical JSON, and the two lock IDs.

Implements "SHA-256 and Digest Strings", "Text and Unicode",
"ASCII-Only Operations", "Canonical JSON", "Nesting Limit", and
"The `snapshot_id` and `licensing_id` Identifiers" in the lock specification
(`docs/spec/lock-v1.md`). Its nesting limit is the one for
values; `json_text` holds the one for text. ADR 0018, Canonical JSON and the
Number Domain, puts canonical JSON behind this module, and ADR 0019, Unicode
Without Normalization, governs its text. ADR 0017, The Lock in Three Parts:
Content, Licensing, Context, gives the reasons for the two IDs.

Canonical JSON comes from the `rfc8785` library, through `canonical_json` alone.
That function first checks that its argument lies in the value domain of
canonical JSON, with exact Python types, no conversion, and at most 32 levels
of nesting, so that the library never meets a value it would refuse.

A function of the pure core raises a data condition, one of those that
"Error Conditions" in the lock specification lists, when the data it is given
breaks a rule. It raises `InternalError` when it is called with an argument
of the wrong kind, such as text where it hashes bytes: that is a defect in
the caller, not in the data.
"""

import hashlib
import math
import re
import string
from typing import TypeGuard

import rfc8785

from provsnap._core.errors import (
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidUnicodeError,
    NestingTooDeepError,
    TypeMismatchError,
)

type JsonValue = (
    bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
)
"""A JSON value as Python holds it."""

DIGEST_PREFIX = "sha256:"
"""The seven characters that start every digest string."""

MAX_INTEGER = 2**53 - 1
"""The largest integer of the value domain. The smallest is its negation."""

MAX_NESTING = 32
"""The deepest nesting of arrays and objects in a JSON value."""

SHOWN = 40
"""How many characters of a long value a message quotes before it cuts it."""

# Letter case is folded by an explicit ASCII table, never by the Unicode
# database, whose case mappings change between Python versions.
_ASCII_LOWERCASE = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_ASCII_UPPERCASE = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_BYTE_ORDER_MARK = b"\xef\xbb\xbf"
_DIGEST_SIZE = 32
_DIGEST_STRING = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_SURROGATE = re.compile("[\ud800-\udfff]", re.ASCII)


def type_mismatch(value: object, expected: str) -> TypeMismatchError:
    """Build the error for a value of the wrong form.

    Args:
        value: The value that was given.
        expected: What the value should have been, such as `"an integer"`.

    Returns:
        The error, which names both.
    """
    msg = f"expected {expected}, not {type(value).__name__}"
    return TypeMismatchError(msg)


def misuse(value: object, expected: str) -> InternalError:
    """Build the error for an internal function given the wrong argument.

    Args:
        value: The argument that was given.
        expected: What the argument should have been, such as `"bytes"`.

    Returns:
        The error, which names both. It reports a defect in the caller.
    """
    msg = f"expected {expected}, not {type(value).__name__}"
    return InternalError(msg)


def digest(data: bytes) -> str:
    """Return the digest string of a byte string.

    Args:
        data: The bytes to hash.

    Returns:
        `sha256:` followed by the 64 lowercase hexadecimal digits of the
        SHA-256 digest of `data`.

    Raises:
        InternalError: If `data` is not `bytes`.

    Examples:
        >>> digest(b"")
        'sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    return DIGEST_PREFIX + hashlib.sha256(data).hexdigest()


def format_digest(raw: bytes) -> str:
    """Write a raw SHA-256 digest as a digest string.

    Args:
        raw: The 32 bytes of the SHA-256 digest.

    Returns:
        `sha256:` followed by the 64 lowercase hexadecimal digits of `raw`.

    Raises:
        InternalError: If `raw` is not 32 bytes.
    """
    if type(raw) is not bytes:
        raise misuse(raw, "bytes")
    if len(raw) != _DIGEST_SIZE:
        msg = f"a SHA-256 digest is 32 bytes, not {len(raw)}"
        raise InternalError(msg)
    return DIGEST_PREFIX + raw.hex()


def is_digest_string(value: object) -> TypeGuard[str]:
    """Tell whether a value is a digest string.

    Args:
        value: Any value.

    Returns:
        `True` exactly when `value` is a `str` that matches
        `^sha256:[0-9a-f]{64}$`: no uppercase digit, no other prefix, and no
        surrounding whitespace.
    """
    return type(value) is str and _DIGEST_STRING.fullmatch(value) is not None


def check_string(value: object) -> str:
    """Check that a value is a string of Unicode scalar values.

    The string is never normalized, trimmed, or changed in case. A string
    value that starts with `U+FEFF` is valid and stays as it is: only a whole
    text input may not start with a byte-order mark (`decode_utf8`).

    Args:
        value: The value to check.

    Returns:
        `value`, unchanged.

    Raises:
        TypeMismatchError: If `value` is not a `str`.
        InvalidUnicodeError: If it holds a surrogate code point, `U+D800` to
            `U+DFFF`.
    """
    if type(value) is not str:
        raise type_mismatch(value, "a string")
    surrogate = _SURROGATE.search(value)
    if surrogate is not None:
        msg = (
            f"U+{ord(surrogate.group()):04X} is a surrogate code point,"
            " not a Unicode scalar value"
        )
        raise InvalidUnicodeError(msg)
    return value


def ascii_lowercase(text: str) -> str:
    r"""Map the ASCII letters `A` to `Z` onto `a` to `z`.

    No other character changes, so no Unicode table is read. The Kelvin sign,
    `\u212a`, which the Unicode tables lowercase to `k`, stays as it is.

    Args:
        text: Any string.

    Returns:
        The string in ASCII lowercase.

    Examples:
        >>> ascii_lowercase("CC-BY-4.0")
        'cc-by-4.0'
        >>> ascii_lowercase("\u212a") == "\u212a"
        True
    """
    return text.translate(_ASCII_LOWERCASE)


def ascii_uppercase(text: str) -> str:
    """Map the ASCII letters `a` to `z` onto `A` to `Z`.

    No other character changes, so no Unicode table is read.

    Args:
        text: Any string.

    Returns:
        The string in ASCII uppercase.

    Examples:
        >>> ascii_uppercase("af_afp00533f1")
        'AF_AFP00533F1'
    """
    return text.translate(_ASCII_UPPERCASE)


def decode_utf8(data: bytes) -> str:
    """Decode a whole text input, at the boundary where it enters provsnap.

    A whole text input is a file that a recipe names, a line of the record
    carrier, or a response body, never one string value inside it. It must be
    well-formed UTF-8 and must not start with a byte-order mark, which is
    rejected and never dropped. The error gives the offset of the first byte
    that is not, and holds no part of the input: an ID file that a recipe
    names may hold a secret.

    Args:
        data: The bytes of the input.

    Returns:
        The text.

    Raises:
        InternalError: If `data` is not `bytes`.
        InvalidUnicodeError: If the bytes are not well-formed UTF-8 (RFC
            3629), or start with the byte-order mark `EF BB BF`.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    if data.startswith(_BYTE_ORDER_MARK):
        msg = "the text starts with a byte-order mark"
        raise InvalidUnicodeError(msg)
    try:
        # bytes.decode() is strict UTF-8 whatever the locale, and it rejects
        # encoded surrogates and overlong forms.
        return data.decode()
    except UnicodeDecodeError as error:
        offset = error.start
    # Raised outside the handler, so that the error is not chained to the
    # decoding error, whose arguments hold every byte of the input.
    msg = f"the bytes are not well-formed UTF-8 at offset {offset}"
    raise InvalidUnicodeError(msg)


def check_integer(value: object) -> int:
    """Check that a value is an integer of the value domain.

    Args:
        value: The value to check. A `bool` is not an integer.

    Returns:
        `value`, unchanged.

    Raises:
        TypeMismatchError: If `value` is not an `int`.
        IntegerOutOfDomainError: If it lies outside -(2^53 - 1) to 2^53 - 1.
    """
    if type(value) is not int:
        raise type_mismatch(value, "an integer")
    if not -MAX_INTEGER <= value <= MAX_INTEGER:
        # The message leaves the value out: `str()` refuses an int of more than
        # 4300 digits.
        msg = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
        raise IntegerOutOfDomainError(msg)
    return value


def check_float(value: object) -> float:
    """Check that a value is a finite `float64`.

    Args:
        value: The value to check.

    Returns:
        `value`, unchanged. Its canonical form writes -0.0 as `0`.

    Raises:
        TypeMismatchError: If `value` is not a `float`.
        FloatNotFiniteError: If it is NaN or an infinity.
    """
    if type(value) is not float:
        raise type_mismatch(value, "a float")
    if not math.isfinite(value):
        msg = f"{value} is not a finite float64"
        raise FloatNotFiniteError(msg)
    return value


def canonical_json(value: JsonValue, *, integers_only: bool = False) -> bytes:
    """Return `JCS(value)`, the canonical JSON of a JSON value.

    The value must use exact Python types: `None`, `bool`, `int`,
    `float`, `str`, `list`, and `dict` with `str` keys. A subclass, a
    tuple, or any other type is a mismatch and is never converted. An `int`
    is an integer and a `float` is a float; both are written by the same
    rule, so `1` and `1.0` give the same bytes. Arrays and objects nest at
    most 32 deep, so a value that holds itself fails too.

    Args:
        value: The JSON value.
        integers_only: Allow only the numbers that a lock may hold:
            integers from 0 to 2^53 - 1.

    Returns:
        The RFC 8785 serialization of `value`, as UTF-8 bytes.

    Raises:
        TypeMismatchError: If a value is not a JSON value, or is a float when
            `integers_only` is set, or an object key is not a string.
        IntegerOutOfDomainError: If an integer lies outside the domain, or is
            negative when `integers_only` is set.
        FloatNotFiniteError: If a float is NaN or an infinity.
        InvalidUnicodeError: If a string or a key holds a surrogate.
        NestingTooDeepError: If arrays and objects nest more than 32 deep.

    Examples:
        >>> canonical_json({"b": [1.0, None], "a": "x"})
        b'{"a":"x","b":[1,null]}'
    """
    _check_json_value(value, integers_only=integers_only)
    return _rfc8785_dumps(value)


def _check_json_value(value: object, *, integers_only: bool) -> None:
    # The top-level value is at depth 1, and an array or an object puts its
    # members one level deeper.
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if type(item) is list:
            _check_depth(depth)
            pending.extend((member, depth + 1) for member in item)
        elif type(item) is dict:
            _check_depth(depth)
            for key in item:
                _check_key(key)
            pending.extend((member, depth + 1) for member in item.values())
        else:
            _check_json_scalar(item, integers_only=integers_only)


def _check_depth(depth: int) -> None:
    # Only arrays and objects count, and depth 33 is too deep.
    if depth > MAX_NESTING:
        msg = f"arrays and objects nest more than {MAX_NESTING} deep"
        raise NestingTooDeepError(msg)


def _check_key(key: object) -> None:
    if type(key) is not str:
        raise type_mismatch(key, "a string as an object key")
    check_string(key)


def _check_json_scalar(item: object, *, integers_only: bool) -> None:
    if item is None or type(item) is bool:
        return
    if type(item) is int:
        check_integer(item)
        if integers_only and item < 0:
            msg = "a lock holds no negative integer"
            raise IntegerOutOfDomainError(msg)
    elif type(item) is float:
        if integers_only:
            msg = f"{item!r} is a float, and a lock holds integers only"
            raise TypeMismatchError(msg)
        check_float(item)
    elif type(item) is str:
        check_string(item)
    else:
        raise type_mismatch(item, "a JSON value")


def _rfc8785_dumps(value: JsonValue) -> bytes:
    # The one call into `rfc8785`. The checks above leave it nothing to refuse:
    # its integer and float domains, surrogates, recursion depth, and the types
    # of its keys and values are all covered. If a later release refuses a checked
    # value anyway, the disagreement is a defect here, not in the data.
    try:
        return rfc8785.dumps(value)
    except ValueError as error:
        msg = f"rfc8785 refused a checked value: {error}"
        raise InternalError(msg) from error


def snapshot_id(content: JsonValue) -> str:
    """Return the snapshot ID of a lock's `content`.

    The ID is `digest(JCS(content))`, computed over the parsed JSON value:
    never over the text of the file, and never over a model of it that could
    add, drop, or default a member.

    Args:
        content: The parsed `content` member of a lock.

    Returns:
        The snapshot ID, as a digest string.

    Raises:
        InternalError: If `content` is not a JSON object.
        TypeMismatchError: If it holds a float or a value that is not JSON.
        IntegerOutOfDomainError: If an integer is negative or above 2^53 - 1.
        InvalidUnicodeError: If a string or a key holds a surrogate.
        NestingTooDeepError: If it nests more than 32 deep.
    """
    return _section_id("content", content)


def licensing_id(licensing: JsonValue) -> str:
    """Return the licensing ID of a lock's `licensing`.

    The ID is `digest(JCS(licensing))`, by the rules of `snapshot_id`.

    Args:
        licensing: The parsed `licensing` member of a lock.

    Returns:
        The licensing ID, as a digest string.

    Raises:
        InternalError: If `licensing` is not a JSON object.
        TypeMismatchError: If it holds a float or a value that is not JSON.
        IntegerOutOfDomainError: If an integer is negative or above 2^53 - 1.
        InvalidUnicodeError: If a string or a key holds a surrogate.
        NestingTooDeepError: If it nests more than 32 deep.
    """
    return _section_id("licensing", licensing)


def _section_id(name: str, section: JsonValue) -> str:
    if type(section) is not dict:
        raise misuse(section, f"{name} as a JSON object")
    return digest(canonical_json(section, integers_only=True))

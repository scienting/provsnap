# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Digest strings, canonical JSON, and dates.

This module implements "Notation" and "Encodings" in the lock specification
(`docs/spec/lock-v1.md`). ADR 0018 records the reasons for canonical JSON and
the number domain, and ADR 0019 those for never normalizing a string. Canonical
JSON is written here from RFC 8785 and its restatement in the specification,
including the shortest-digits rule of ECMAScript's `Number::toString`. No JSON
serializer is used, and no Unicode table is read.
"""

import datetime as dt
import hashlib
import math
import re
from fractions import Fraction

from .errors import fail

MAX_INTEGER = 2**53 - 1
"""The largest integer that lock version 1 allows; its negation is the smallest."""

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
"""The pattern of a digest string."""

FIRST_DAY = -719162
"""The `date32` value of 0001-01-01, the first day of the calendar."""

LAST_DAY = 2932896
"""The `date32` value of 9999-12-31, the last day of the calendar."""

_EPOCH_ORDINAL = dt.date(1970, 1, 1).toordinal()
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z"
)
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
SURROGATE = re.compile("[\\ud800-\\udfff]")
"""A surrogate code point, which no string may hold."""
_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def digest(data: bytes) -> str:
    """Write the digest string of a byte string.

    Args:
        data: The bytes to hash.

    Returns:
        `sha256:` and the 64 lowercase hex digits of SHA-256.
    """
    return "sha256:" + hashlib.sha256(data).hexdigest()


def in_domain(digits: str) -> bool:
    """Tell whether integer text names a value within ±(2^53 - 1).

    The length is checked first, so that no long text is converted.

    Args:
        digits: Text that matches `-?[0-9]+`.

    Returns:
        Whether its value lies in the integer domain.
    """
    return (
        len(digits.lstrip("-")) <= len(str(MAX_INTEGER))
        and abs(int(digits)) <= MAX_INTEGER
    )


MAX_DEPTH = 32
"""The nesting limit of every JSON text."""


def json_depth(value: object) -> int:
    """Count how deep a parsed JSON value nests.

    The top-level value is at depth 1, and only arrays and objects add a level,
    so a scalar has depth 0 and `[]` has depth 1.

    Args:
        value: The parsed value.

    Returns:
        The depth of its deepest array or object.
    """
    deepest, pending = 0, [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, dict | list):
            deepest = max(deepest, level)
            members = item.values() if isinstance(item, dict) else item
            pending.extend((member, level + 1) for member in members)
    return deepest


_DEPTH_TOKEN = re.compile(
    r'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)|([\[{])|([\]}])', re.DOTALL
)
"""A string with its escapes, up to its closing quote or the end of the text; an
opening bracket or brace (group 1); or a closing one (group 2).

Every quantifier of a string is possessive. The engine then keeps no state to
return to for each escape, so a string of millions of escapes takes no more
memory than one of letters, and a string never needs to be read twice."""


def text_nests_too_deep(text: str) -> bool:
    """Tell, from the text alone, whether JSON text nests deeper than 32.

    The text is scanned once, without recursion, before any parser reads it, so
    that no parser is ever given text deeper than the cap and the outcome never
    depends on the stack or on the recursion limit. A bracket or brace inside a
    string does not count. A string that is never closed runs to the end of the
    text; such a text is not JSON whatever else it holds.

    For JSON text the scan gives the depth of `json_depth`. Text that is not
    JSON may count deeper than any value that a parser would read from it. Such
    a text may be rejected for either fault, as "Error Conditions" in the lock
    specification allows.

    Args:
        text: The text.

    Returns:
        Whether arrays and objects nest more than 32 deep outside strings.
    """
    depth = 0
    for token in _DEPTH_TOKEN.finditer(text):
        if token.lastindex == 1:
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif token.lastindex == 2:  # A closing bracket or brace.
            depth -= 1
    return False


def show_integer(value: int) -> str:
    """Write an integer for an error's detail, at any size.

    Python refuses to write an integer of more than 4,300 digits as text, and
    no rejection may fail that way, so a large one is described by its size.

    Args:
        value: The integer.

    Returns:
        Its digits, or its size in bits when it is large.
    """
    if value.bit_length() > 256:
        return f"an integer of {value.bit_length()} bits"
    return str(value)


def ascii_lower(text: str) -> str:
    """Map `A` to `Z` onto `a` to `z`, and nothing else.

    Args:
        text: The string.

    Returns:
        The string in ASCII lowercase; every other character is unchanged.
    """
    return text.translate(_ASCII_LOWER)


def ascii_upper(text: str) -> str:
    """Map `a` to `z` onto `A` to `Z`, and nothing else.

    Args:
        text: The string.

    Returns:
        The string in ASCII uppercase; every other character is unchanged.
    """
    return text.translate(_ASCII_UPPER)


def check_text(text: str) -> str:
    """Reject a string that holds a surrogate code point.

    Args:
        text: The string.

    Returns:
        The string, unchanged: strings are never normalized.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for a surrogate code point.
    """
    found = SURROGATE.search(text)
    if found is not None:
        fail("canonical.invalid_unicode", f"U+{ord(found.group()):04X}")
    return text


def text_from_file(data: bytes) -> str:
    """Decode a whole text input, such as a query file.

    Args:
        data: The file's bytes.

    Returns:
        The text, with nothing trimmed and no line ending changed.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for bytes that are not UTF-8, or that
            start with a byte-order mark.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        fail("canonical.invalid_unicode", "byte-order mark")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        fail("canonical.invalid_unicode", f"not UTF-8: {error}")


def jcs(value: object) -> bytes:
    """Serialize a JSON value as RFC 8785 canonical JSON.

    Python `int` values are integers and `float` values are floats, as
    "Value Domain" in the lock specification distinguishes them; `bool` and
    `None` are the literals.

    Args:
        value: The JSON value.

    Returns:
        The canonical text as UTF-8 bytes, with no byte-order mark.

    Raises:
        LockV1Error: `canonical.integer_out_of_domain` for an integer beyond 2^53 - 1
            either way, `canonical.float_not_finite` for NaN or an infinity,
            `canonical.invalid_unicode` for a surrogate code point, and
            `canonical.type_mismatch` for a value or key that is not JSON.
    """
    return _serialize(value).encode("utf-8")


def _serialize(value: object) -> str:
    """Write one JSON value as canonical JSON text."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if abs(value) > MAX_INTEGER:
            fail("canonical.integer_out_of_domain", show_integer(value))
        return str(value)
    if isinstance(value, float):
        return format_float(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list | tuple):
        return "[" + ",".join(_serialize(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                fail("canonical.type_mismatch", f"object key {key!r}")
            check_text(key)
        keys = sorted(value, key=lambda name: name.encode("utf-16-be"))
        members = (_string(key) + ":" + _serialize(value[key]) for key in keys)
        return "{" + ",".join(members) + "}"
    fail("canonical.type_mismatch", f"not a JSON value: {type(value).__name__}")


def _string(text: str) -> str:
    """Write a string as "Strings" in the lock specification writes it."""
    check_text(text)
    out = []
    for char in text:
        if char in _SHORT_ESCAPES:
            out.append(_SHORT_ESCAPES[char])
        elif char < " ":
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def format_float(number: float) -> str:
    """Write a float as ECMAScript `Number::toString` does.

    Args:
        number: A binary64 value.

    Returns:
        The RFC 8785 text of the value.

    Raises:
        LockV1Error: `canonical.float_not_finite` for NaN or an infinity.
    """
    if not math.isfinite(number):
        fail("canonical.float_not_finite", repr(number))
    if number == 0:
        return "0"
    digits, n = shortest_digits(abs(number))
    k = len(digits)
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * -n + digits
    else:
        fraction = "." + digits[1:] if k > 1 else ""
        body = f"{digits[0]}{fraction}e{'+' if n - 1 >= 0 else '-'}{abs(n - 1)}"
    return ("-" if number < 0 else "") + body


def shortest_digits(m: float) -> tuple[str, int]:
    """Find the digits `d` and exponent `n` of a float.

    The names `d`, `n`, `k`, and `s` are those of "Numbers" in the lock
    specification. For each length `k` from 1 upward, the two `k`-digit
    decimals on either side of `m` are the only candidates; the nearest one
    that rounds back to `m` wins, an even `s` breaking a tie. Exact rational
    arithmetic keeps every comparison exact, and `float(Fraction)` rounds half
    to even.

    Args:
        m: A finite, positive binary64 value.

    Returns:
        The `k` digits of `s`, and `n`.
    """
    exact = Fraction(m)
    e = math.floor(math.log10(m)) + 1
    while Fraction(10) ** e <= exact:
        e += 1
    while Fraction(10) ** (e - 1) > exact:
        e -= 1
    for k in range(1, 18):
        scale = Fraction(10) ** (e - k)
        quotient = exact / scale
        found = [
            (abs(s * scale - exact), s % 2 == 1, s)
            for s in {math.floor(quotient), math.ceil(quotient)}
            if _rounds_to(s * scale, m)
        ]
        if found:
            s = min(found)[2]
            return (str(s // 10), e + 1) if s == 10**k else (str(s), e)
    message = f"no shortest digits for {m!r}"
    raise AssertionError(message)


def _rounds_to(exact: Fraction, m: float) -> bool:
    """Tell whether `m` is the binary64 value nearest `exact`."""
    try:
        return float(exact) == m
    except OverflowError:  # The value is nearer to infinity than to the largest float.
        return False


def parse_date(text: object) -> int:
    """Read a date string as a `date32` day count.

    Args:
        text: The date string.

    Returns:
        Days since 1970-01-01.

    Raises:
        LockV1Error: `date.invalid` for a malformed or impossible date.
    """
    if not isinstance(text, str) or not _DATE.fullmatch(text):
        fail("date.invalid", repr(text))
    try:
        day = dt.date(int(text[:4]), int(text[5:7]), int(text[8:]))
    except ValueError:
        fail("date.invalid", text)
    return day.toordinal() - _EPOCH_ORDINAL


def format_date(days: int) -> str:
    """Write a `date32` value as its date string.

    Args:
        days: Days since 1970-01-01.

    Returns:
        The proleptic Gregorian date as `YYYY-MM-DD`.

    Raises:
        LockV1Error: `canonical.date_out_of_range` for a day outside 0001-01-01 to
            9999-12-31.
    """
    if not FIRST_DAY <= days <= LAST_DAY:
        fail("canonical.date_out_of_range", str(days))
    return dt.date.fromordinal(days + _EPOCH_ORDINAL).isoformat()


def is_timestamp(text: object) -> bool:
    """Tell whether a value is a timestamp string.

    Args:
        text: The value.

    Returns:
        Whether it is `YYYY-MM-DDTHH:MM:SSZ` with a real date and time.
    """
    match = _TIMESTAMP.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return False
    hour, minute, second = (int(part) for part in match.groups()[1:])
    try:
        parse_date(match.group(1))
    except ValueError:
        return False
    return hour <= 23 and minute <= 59 and second <= 59

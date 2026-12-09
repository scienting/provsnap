# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Reading a recipe's text as TOML 1.0.0 on every interpreter.

"General Rules" in the lock specification (`docs/spec/lock-v1.md`) reads a
recipe file in two steps, and this module implements the first, which reads the
text as TOML 1.0.0; a license registry in TOML takes the same step. ADR 0015
records the reasons.

The standard library's `tomllib` reads TOML 1.0.0 up to Python 3.14 and
TOML 1.1.0 from Python 3.15, and the integers it accepts depend on the
interpreter's limit on the digits of an `int`. So `toml_1_0_fault` first
reads the text for what TOML 1.0.0 does not allow but some library may
accept: the four additions of TOML 1.1.0, and the four limits on integers,
floats, nesting, and keys. Only then does `tomllib` parse. The outcome is the
same under every interpreter and every setting of one: `tomllib` caps the
parts of a key at the recursion limit when it is imported, and the cap of 32
parts comes first.
"""

import datetime as dt
import math
import re
import tomllib
from typing import cast

from .canonical import MAX_DEPTH, MAX_INTEGER, check_text
from .errors import fail

_TIME_WITHOUT_SECONDS = re.compile(r"(?<![0-9:+.\-])[0-9]{2}:[0-9]{2}(?!:)")
"""An hour and a minute that no second follows.

In TOML 1.0.0 a colon outside a string or a comment occurs only in a time,
which always has its seconds, and in the offset of a date-time, which follows
a sign. So an hour and minute that do not follow a digit, a colon, a sign, or
a point, and that no colon follows, are a time or a date-time without seconds.
"""

_DECIMAL = re.compile(r"[+-]?(?:0|[1-9](?:_?[0-9])*)")
_PREFIXED = re.compile(
    r"0x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*"
)
_FLOAT = re.compile(
    r"[+-]?(?:0|[1-9](?:_?[0-9])*)"
    r"(?:\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[eE][+-]?[0-9](?:_?[0-9])*)"
)
_BASES = {"x": (16, 16), "o": (8, 21), "b": (2, 63)}
"""Each prefix's base, and the most digits that 2^63 - 1 has in it."""

MAX_INT64 = 2**63 - 1
"""The largest TOML 1.0.0 integer; the smallest is its negation less one."""

MAX_KEY_PARTS = 32
"""The most parts that a key may have."""

_INT64_DIGITS = 19
_BLANK = " \t"
_TOKEN_END = frozenset(" \t\r\n,[]{}=#\"'")

ADDITION = "not TOML 1.0.0: "
LIMIT = "outside the TOML limits of the lock specification: "


class _Scan:
    """One reading of a TOML text, character by character.

    It keeps the brackets that are open, which of them are arrays and inline
    tables, whether the next bare token is a key or a value, the dots of the
    key being read, and the text outside strings and comments.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.code: list[str] = []
        self.token: list[str] = []
        # "h" for a table header's bracket, "[" for an array, "{" for an inline
        # table; each inline table also keeps whether a key comes next.
        self.brackets: list[str] = []
        self.inline_key: list[bool] = []
        self.top_key = True
        self.depth = 0
        self.key_dots = 0

    def key_next(self) -> bool:
        """Tell whether the bare token being read is a key rather than a value."""
        if not self.brackets:
            return self.top_key
        innermost = self.brackets[-1]
        return innermost == "h" or (innermost == "{" and self.inline_key[-1])

    def flush(self) -> str | None:
        """End the bare token being read, and check it if it is a number value."""
        if not self.token:
            return None
        token = "".join(self.token)
        self.token.clear()
        return None if self.key_next() else _number_fault(token)

    def run(self) -> str | None:
        """Read the whole text; return the first fault found, or `None`."""
        text, i, end = self.text, 0, len(self.text)
        while i < end:
            char = text[i]
            if char not in _TOKEN_END:
                if char == "." and self.key_next():
                    # A dot outside quotation marks joins two parts of a key.
                    self.key_dots += 1
                    if self.key_dots >= MAX_KEY_PARTS:
                        return LIMIT + "a key of more than 32 parts"
                self.token.append(char)
                self.code.append(char)
                i += 1
                continue
            found = self.flush()
            if found is not None:
                return found
            if char == "#":
                newline = text.find("\n", i)
                i = end if newline < 0 else newline
                continue
            if char in "\"'":
                found, i = _skip_string(text, i)
                if found is not None:
                    return found
                self.code.append(" ")
                continue
            found = self.delimiter(char, i)
            if found is not None:
                return found
            self.code.append(char)
            i += 1
        found = self.flush()
        if found is None and _TIME_WITHOUT_SECONDS.search("".join(self.code)):
            found = ADDITION + "a time without seconds"
        return found

    def delimiter(self, char: str, i: int) -> str | None:
        """Follow one delimiter outside strings and comments; return any fault."""
        if char not in " \t\r":
            # Each of the others ends a key, or starts one: each key is counted
            # alone.
            self.key_dots = 0
        inline = bool(self.brackets) and self.brackets[-1] == "{"
        if char == "\n":
            if inline:
                return ADDITION + "a newline in an inline table"
            if not self.brackets:
                self.top_key = True
        elif char == ",":
            if inline:
                following = i + 1
                while following < len(self.text) and self.text[following] in _BLANK:
                    following += 1
                if self.text[following : following + 1] == "}":
                    return ADDITION + "a trailing comma in an inline table"
                self.inline_key[-1] = True
        elif char == "=":
            if inline:
                self.inline_key[-1] = False
            elif not self.brackets:
                self.top_key = False
        elif char in "[{":
            return self.open(char)
        elif char in "]}" and self.brackets:
            closed = self.brackets.pop()
            if closed != "h":
                self.depth -= 1
            if closed == "{":
                self.inline_key.pop()
        return None

    def open(self, char: str) -> str | None:
        """Open a table header's bracket, an array, or an inline table."""
        header = char == "[" and (
            (not self.brackets and self.top_key)
            or (bool(self.brackets) and self.brackets[-1] == "h")
        )
        if header:
            # A table header's brackets do not count toward the nesting limit.
            self.brackets.append("h")
            return None
        self.brackets.append(char)
        if char == "{":
            self.inline_key.append(True)
        self.depth += 1
        if self.depth > MAX_DEPTH:
            return LIMIT + "arrays and inline tables nested deeper than 32"
        return None


def _number_fault(token: str) -> str | None:
    """Check a bare value against the limits on TOML 1.0.0 integers and floats.

    The text decides. A decimal integer of more than 19 digits, or a prefixed
    one of more digits than 2^63 - 1 has in its base, is outside the range
    before any conversion; `int` sees at most 63 digits, so no limit of the
    interpreter applies. A float is read as its nearest binary64 value.

    A value that starts with more than 19 decimal digits and is not a float is
    no TOML 1.0.0 value at all: no date, time, or integer in range starts so.
    The parser would reject it too, but only after converting those digits,
    which takes more than linear time when the interpreter has no limit on
    them. So the scan rejects it first, and reading stays linear.
    """
    if _PREFIXED.fullmatch(token):
        base, most = _BASES[token[1]]
        digits = token[2:].replace("_", "").lstrip("0") or "0"
        if len(digits) > most or int(digits, base) > MAX_INT64:
            return LIMIT + "an integer outside the 64-bit range"
        return None
    if _FLOAT.fullmatch(token):
        if math.isinf(float(token.replace("_", ""))):
            return LIMIT + "a float that rounds to an infinity"
        return None
    leading = _DECIMAL.match(token)
    if leading is None:
        return None
    digits = leading.group().lstrip("+-").replace("_", "")
    if len(digits) > _INT64_DIGITS:
        if leading.end() == len(token):
            return LIMIT + "an integer outside the 64-bit range"
        return (
            ADDITION + "a value that starts with more than 19 digits and is no number"
        )
    largest = MAX_INT64 + 1 if token.startswith("-") else MAX_INT64
    if leading.end() == len(token) and int(digits) > largest:
        return LIMIT + "an integer outside the 64-bit range"
    return None


def toml_1_0_fault(text: str) -> str | None:
    r"""Find the first thing in a text that TOML 1.0.0 rejects but a library may not.

    These are the four additions of TOML 1.1.0: a newline, or a comma after
    the last pair, between the braces of an inline table; the escapes `\e` and
    `\xHH` in a basic string; and a time or a date-time without seconds. And
    they are the four limits that the lock specification sets on TOML text. The
    first two are an integer value outside -2^63 to 2^63 - 1, in any base,
    and a float written with digits that rounds to an infinity. The other two
    are arrays and inline tables nested more than 32 deep within one value,
    and a key of more than 32 parts, in any of its four places, each key
    counted alone. Inside a comment or a string each is ordinary text, a
    quoted key is one part, and a bare key of digits is not an integer.

    The scan makes two linear passes. The first reads each character once and
    finds all but the time without seconds, keeping the text outside strings
    and comments; the second searches that kept text once for such a time.
    The scan also rejects a value that starts with more than 19 digits and is
    no number, which the parser would reject only after a slow conversion
    (see `_number_fault`). It looks for nothing else: the parser still
    rejects every other fault.

    Args:
        text: The TOML text.

    Returns:
        What the fault is, or `None` for text with none of them.
    """
    return _Scan(text).run()


def _skip_string(text: str, start: int) -> tuple[str | None, int]:
    """Skip the string at `start`, or find a TOML 1.1.0 escape in it.

    Returns the escape found, if any, and the index after the string. A
    string that a newline or the end of the text cuts short ends there; the
    parser rejects it.
    """
    quote, end = text[start], len(text)
    multi_line = text.startswith(quote * 3, start)
    basic = quote == '"'
    i = start + (3 if multi_line else 1)
    while i < end:
        char = text[i]
        if basic and char == "\\":
            escaped = text[i + 1 : i + 2]
            if escaped == "e":
                return ADDITION + "the escape \\e in a basic string", i
            if escaped == "x":
                return ADDITION + "the escape \\xHH in a basic string", i
            i += 2
        elif char == quote:
            if not multi_line:
                return None, i + 1
            run = i
            while run < end and text[run] == quote:
                run += 1
            # Up to two quotes before the closing three belong to the string.
            if run - i >= 3:
                return None, run
            i = run
        elif char == "\n" and not multi_line:
            return None, i
        else:
            i += 1
    return None, end


def read_toml_1_0(text: str) -> dict[str, object]:
    """Parse TOML text as TOML 1.0.0 under every interpreter.

    Args:
        text: The TOML text.

    Returns:
        The parsed document.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for text with a surrogate code
            point, and `recipe.invalid_structure` for text that TOML 1.0.0 does
            not allow, or that is outside the four limits of `toml_1_0_fault`.
            Any other error, such as a `RecursionError` from a run whose stack
            is too short, is the run's and propagates.
    """
    found = toml_1_0_fault(check_text(text))
    if found is not None:
        fail("recipe.invalid_structure", found)
    # After the scan no key has more than 32 parts, no value nests deeper than
    # 32, and no integer reaches `int()` with more than 19 digits, so the library
    # needs a bounded stack and meets none of its own limits. A `RecursionError`
    # or a `ValueError` would be a fault of the run, never of the text, so
    # neither is caught.
    try:
        return cast("dict[str, object]", tomllib.loads(text))
    except tomllib.TOMLDecodeError as error:
        fail("recipe.invalid_structure", f"{ADDITION}{error}")


def toml_as_json(value: object) -> object:
    """Write a parsed TOML value as JSON, in the vectors' result shape.

    A date or a time is shown by its kind only, as `{"toml_type": ...}`:
    `offset-date-time`, `local-date-time`, `local-date`, or
    `local-time`. An integer beyond 2^53 - 1 is shown by its decimal text, as
    `{"toml_type": "integer", "decimal": ...}`, and a float that is not finite
    by its name: `{"toml_type": "inf"}`, `"-inf"`, or `"nan"`.

    Args:
        value: A value that `read_toml_1_0` returned, or a part of one.

    Returns:
        The same value with each table as an object and each array as an array.

    Raises:
        TypeError: For a value that a TOML parser does not return.
    """
    if isinstance(value, dict):
        return {str(key): toml_as_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [toml_as_json(item) for item in value]
    if isinstance(value, str | bool):
        return value
    if isinstance(value, int):
        if abs(value) <= MAX_INTEGER:
            return value
        return {"toml_type": "integer", "decimal": str(value)}
    if isinstance(value, float):
        if math.isnan(value):
            return {"toml_type": "nan"}
        if math.isinf(value):
            return {"toml_type": "inf" if value > 0 else "-inf"}
        return value
    if isinstance(value, dt.datetime):
        kind = "local-date-time" if value.tzinfo is None else "offset-date-time"
    elif isinstance(value, dt.date):
        kind = "local-date"
    elif isinstance(value, dt.time):
        kind = "local-time"
    else:
        message = f"not a TOML value: {type(value).__name__}"
        raise TypeError(message)
    return {"toml_type": kind}

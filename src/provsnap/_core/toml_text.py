# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""TOML 1.0.0 text, read alike on every interpreter.

A recipe, and a license registry in TOML, is TOML 1.0.0, read by the first
step of the rule on recipe files in "General Rules" in the lock specification
(`docs/spec/lock-v1.md`). "`licensing`" in the lock specification reads a
registry by the same step, and ADR 0015, TOML 1.0 on Every Interpreter, with
Fixed Limits, gives the reasons. `tomllib` reads TOML 1.0.0 on Python 3.12 to
3.14, and TOML 1.1.0 from Python 3.15 on, and it reads numbers and nesting as
the interpreter lets it. So `read_toml` first scans the text, and only then
hands it to `tomllib`. The scan finds the four additions of TOML 1.1.0:

- A newline between the braces of an inline table, outside a value.
- A comma after the last pair of an inline table.
- The escape `\e` or `\xHH` in a basic string.
- A time, or a date-time, without seconds.

Inside a comment or a literal string each is ordinary text. The scan also
holds the text to four limits, which the text alone decides:

- An integer value is from -2^63 to 2^63 - 1, in every base.
- A float written with digits does not round to an infinity.
- Arrays and inline tables nest at most 32 deep within one value.
- A key has at most 32 parts.

Within them `tomllib` needs a bounded depth of calls, so no recursion limit
decides an outcome. The scan reads each character of the text once and
keeps a stack of the open brackets, so it takes time in proportion to the
length of the text and memory in proportion to its nesting. It compares
ASCII characters only.
"""

import math
import re
import tomllib
from typing import Any, Final

from provsnap._core.canonical import MAX_NESTING, check_string, misuse
from provsnap._core.errors import InternalError, InvalidRecipeError, ProvsnapError

NEWLINE_IN_INLINE_TABLE: Final = "a newline in an inline table"
"""TOML 1.1.0 allows newlines between the braces of an inline table."""

TRAILING_COMMA_IN_INLINE_TABLE: Final = "a trailing comma in an inline table"
"""TOML 1.1.0 allows a comma after the last pair of an inline table."""

ESCAPE_E: Final = "the escape \\e in a basic string"
"""TOML 1.1.0 added the escape `\\e`, for U+001B."""

ESCAPE_X: Final = "the escape \\xHH in a basic string"
"""TOML 1.1.0 added the escape `\\xHH`, two hexadecimal digits."""

TIME_WITHOUT_SECONDS: Final = "a time without seconds"
"""TOML 1.1.0 made the seconds of a time and of a date-time optional."""

INTEGER_OUTSIDE_64_BITS: Final = "an integer outside the 64-bit range"
"""An integer value below -2^63 or above 2^63 - 1, in any base."""

FLOAT_ROUNDS_TO_INFINITY: Final = "a float that rounds to an infinity"
"""A float written with digits whose nearest binary64 value is infinite."""

NESTED_DEEPER_THAN_32: Final = "arrays and inline tables nested deeper than 32"
"""A value holds arrays and inline tables more than 32 deep."""

KEY_OF_MORE_THAN_32_PARTS: Final = "a key of more than 32 parts"
"""A key whose dots, outside quotation marks, join more than 32 parts."""

MAX_KEY_PARTS: Final = 32
"""The most parts that one key may have."""

_LIMITS = frozenset(
    {
        INTEGER_OUTSIDE_64_BITS,
        FLOAT_ROUNDS_TO_INFINITY,
        NESTED_DEEPER_THAN_32,
        KEY_OF_MORE_THAN_32_PARTS,
    }
)

# A bare key, a number, a boolean, a date, or a time: what is neither a
# string, a comment, nor punctuation.
_BARE = re.compile(r"[0-9A-Za-z_+.:-]+", re.ASCII)

# What makes a comma in an inline table its last token: TOML's whitespace
# (a space or a tab) and the closing brace.
_CLOSING_BRACE = re.compile(r"[ \t]*\}", re.ASCII)

# What ends a run of ordinary characters in a basic string, or in a literal
# one, which ends at the end of its line.
_BASIC_STOP = re.compile(r'[\\"\n]', re.ASCII)
_MULTI_LINE_BASIC_STOP = re.compile(r'[\\"]', re.ASCII)
_LITERAL_STOP = re.compile(r"['\n]", re.ASCII)

_EXTRA_QUOTES = 2

# An integer: its sign or the letter of its base, and its digits after any
# leading zeros. A decimal one is matched where a token begins, and the
# others whole. The quantifiers are possessive, so that a long token that is
# no integer fails in one pass.
_DECIMAL_INTEGER = re.compile(r"([+-]?)[0_]*+([0-9_]++)", re.ASCII)
_PREFIXED_INTEGER = re.compile(r"0([xob])[0_]*+([0-9A-Fa-f_]*+)", re.ASCII)

# A float written with digits, as TOML 1.0.0 spells one: with a fraction, an
# exponent, or both.
_FLOAT = re.compile(
    r"[+-]?[0-9](?:_?[0-9])*+"
    r"(?:\.[0-9](?:_?[0-9])*+(?:[eE][+-]?[0-9](?:_?[0-9])*+)?+"
    r"|[eE][+-]?[0-9](?:_?[0-9])*+)",
    re.ASCII,
)

# The digits of the largest magnitude of an integer, by its sign or the
# letter of its base: 2^63 - 1, and 2^63 for a negative one.
_LARGEST = {
    "": "9223372036854775807",
    "+": "9223372036854775807",
    "-": "9223372036854775808",
    "x": "7fffffffffffffff",
    "o": "777777777777777777777",
    "b": "1" * 63,
}


def read_toml(
    text: str,
    *,
    error: type[ProvsnapError] = InvalidRecipeError,
    document: str = "the recipe",
) -> dict[str, Any]:
    """Read TOML 1.0.0 text, by the first step of reading a recipe file.

    Text that TOML 1.0.0 does not allow is refused, whatever version of TOML
    the interpreter's `tomllib` reads, and so is text that breaks one of the
    four limits of the step. No conversion, recursion limit, or setting of
    the interpreter decides the outcome: the scan of `toml_1_0_fault` does,
    before `tomllib` reads anything.

    Args:
        text: The text.
        error: The error to raise for text that fails the step, which is
            `InvalidRecipeError` for a recipe and `InvalidRegistryError` for
            a registry.
        document: What the text is, for a message, such as `the recipe`.

    Returns:
        The document, as `tomllib` gives it.

    Raises:
        InternalError: If `text` is not a `str`; or if the call stack runs
            out while the text is read, which within the limits needs about
            150 frames: the run is at fault then, and not the text.
        InvalidUnicodeError: If the text holds a surrogate code point, which
            no UTF-8 text can.
        ProvsnapError: `error`, if the text is not TOML 1.0.0, or breaks a
            limit of the step.
    """
    if type(text) is not str:
        raise misuse(text, "TOML text")
    check_string(text)
    try:
        found = toml_1_0_fault(text)
        if found is None:
            return tomllib.loads(text)
    except tomllib.TOMLDecodeError as decode_error:
        failure: ProvsnapError = error(f"{document} is not TOML: {decode_error}")
    except RecursionError:
        failure = InternalError(
            f"the call stack ran out while {document} was read as TOML, though"
            " the step needs a bounded depth of calls: call it with more room"
        )
    else:
        fault, at = found
        # The newlines before the fault, counted in place: a start of None is
        # the start of the text.
        line = text.count("\n", None, at) + 1
        what = "is not TOML 1.0.0"
        if fault in _LIMITS:
            what = "is outside the TOML limits of the lock specification"
        failure = error(f"{document} {what}: {fault}, at line {line}")
    # Raised outside the handlers, so that the error is not chained to the
    # error of `tomllib`, which holds the whole text.
    raise failure


def toml_1_0_fault(text: str) -> tuple[str, int] | None:
    """Find the first fault of TOML text that the scan decides.

    A fault is an addition of TOML 1.1.0, such as `ESCAPE_E`, or a break of
    one of the four limits: `INTEGER_OUTSIDE_64_BITS`,
    `FLOAT_ROUNDS_TO_INFINITY`, `NESTED_DEEPER_THAN_32`, and
    `KEY_OF_MORE_THAN_32_PARTS`. Comments and literal strings are skipped,
    and so is the text of basic strings, apart from their escapes. In text
    that TOML 1.1.0 allows, the additions found are exactly what TOML 1.0.0
    does not allow; text that neither allows may give anything, and
    `tomllib` refuses it.

    A number is a value: a bare key of digits is not an integer, whatever its
    length. Each key is counted alone: the key of a pair, a table header, and
    a key in an inline table. A quoted key is one part, whatever it holds.
    The brackets of a table header do not nest.

    Args:
        text: The text.

    Returns:
        `None`, or what the fault is and the index of the character where
        it is.
    """
    return _Scan(text).first_fault()


class _FaultError(Exception):
    def __init__(self, fault: str, at: int) -> None:
        super().__init__()
        self.fault = fault
        self.at = at


class _Scan:
    def __init__(self, text: str) -> None:
        self._text = text
        # Each open bracket: "[" for an array, "{" for an inline table, and
        # "h" for a bracket of a table header, which holds keys; and "=" while
        # the value after an equals sign is due.
        self._stack: list[str] = []
        self._depth = 0  # The arrays and inline tables that are open.
        self._key_dots = 0  # The dots of the key being read, outside quotes.

    def first_fault(self) -> tuple[str, int] | None:
        index = 0
        try:
            while index < len(self._text):
                index = self._token(index)
        except _FaultError as found:
            return found.fault, found.at
        return None

    def _token(self, index: int) -> int:
        text = self._text
        char = text[index]
        if char == "#":
            end = text.find("\n", index)
            return len(text) if end == -1 else end
        if char == '"':
            self._start_value()
            return _basic_string(text, index)
        if char == "'":
            self._start_value()
            return _literal_string(text, index)
        bare = _BARE.match(text, index)
        if bare is not None:
            self._bare(bare.group(), index)
            return bare.end()
        self._punctuation(char, index)
        return index + 1

    def _top_is(self, mark: str) -> bool:
        return self._stack[-1:] == [mark]

    def _value_due(self) -> bool:
        return self._top_is("=") or self._top_is("[")

    def _start_value(self) -> None:
        if self._top_is("="):
            self._stack.pop()

    def _bare(self, token: str, index: int) -> None:
        # Outside strings and comments, only a time has a colon, so a key
        # never lacks seconds.
        if _lacks_seconds(token):
            raise _FaultError(TIME_WITHOUT_SECONDS, index)
        if self._value_due():
            self._start_value()
            fault = _number_fault(token)
            if fault is not None:
                raise _FaultError(fault, index)
            return
        # A part of a key, or several that dots join. The time of a date-time
        # written with a space stands here too, after its date: its dot, in a
        # fraction of a second, is gone with the punctuation that follows.
        self._key_dots += token.count(".")
        if self._key_dots + 1 > MAX_KEY_PARTS:
            raise _FaultError(KEY_OF_MORE_THAN_32_PARTS, index)

    def _punctuation(self, char: str, index: int) -> None:
        # Whitespace, "=", ",", or a bracket. Any of them but a space or a
        # tab ends a key, so that each key is counted alone.
        if char not in {" ", "\t"}:
            self._key_dots = 0
        inline = self._top_is("{")
        if inline and char == "\n":
            raise _FaultError(NEWLINE_IN_INLINE_TABLE, index)
        if inline and char == "," and _CLOSING_BRACE.match(self._text, index + 1):
            raise _FaultError(TRAILING_COMMA_IN_INLINE_TABLE, index)
        if char == "=" and not self._top_is("="):
            self._stack.append("=")
        elif char in {"[", "{"}:
            self._open(char, index)
        elif char in {"]", "}"}:
            self._close()

    def _open(self, char: str, index: int) -> None:
        # An array or an inline table, which is a value; or a bracket of a
        # table header, which is not, and does not nest.
        if char == "[" and not self._value_due():
            self._stack.append("h")
            return
        self._start_value()
        self._stack.append(char)
        self._depth += 1
        if self._depth > MAX_NESTING:
            raise _FaultError(NESTED_DEEPER_THAN_32, index)

    def _close(self) -> None:
        # A closing bracket ends the innermost frame. In text that TOML
        # allows, a value has taken any equals sign by then, so the frame is
        # a header's bracket, or an array or an inline table, which closes a
        # level of nesting.
        if self._stack and self._stack.pop() != "h":
            self._depth -= 1


def _lacks_seconds(token: str) -> bool:
    # Outside strings and comments, only a time has a colon: its first colon
    # follows the hour, and a second colon, before the seconds, follows the
    # two digits of the minute. A UTC offset comes after the seconds.
    colon = token.find(":")
    return colon >= 0 and token[colon + 3 : colon + 4] != ":"


def _number_fault(token: str) -> str | None:
    # A value that is a number written with digits. A float is an infinity
    # when `float()`, which rounds correctly, gives one. TOML 1.0.0 requires an
    # error for an integer that 64 bits cannot hold, and its digits decide,
    # in every base: `int()` would follow the interpreter's limit on the digits
    # of a decimal integer, and accept any shorter one. `tomllib` reads such an
    # integer from the digits that begin a token, before it finds what
    # follows them, so those digits are held to the limit even in a token
    # that is no number.
    if _FLOAT.fullmatch(token) is not None:
        return FLOAT_ROUNDS_TO_INFINITY if math.isinf(float(token)) else None
    integer = _PREFIXED_INTEGER.fullmatch(token) or _DECIMAL_INTEGER.match(token)
    if integer is None:
        return None
    sign_or_base, digits = integer.groups()
    if _beyond(digits.replace("_", ""), _LARGEST[sign_or_base]):
        return INTEGER_OUTSIDE_64_BITS
    return None


def _beyond(digits: str, largest: str) -> bool:
    # Whether digits with no leading zero name a number above the largest:
    # by their count, and for an equal count by their text. Digits of one
    # base sort as their values, and a hexadecimal letter in either case
    # sorts after the 7 that leads the largest such integer, and no letter
    # after its `f`.
    return len(digits) > len(largest) or (
        len(digits) == len(largest) and digits > largest
    )


def _basic_string(text: str, start: int) -> int:
    multi_line = text.startswith('"""', start)
    stop = _MULTI_LINE_BASIC_STOP if multi_line else _BASIC_STOP
    index = start + 3 if multi_line else start + 1
    while True:
        found = stop.search(text, index)
        if found is None:
            return len(text)
        at = found.start()
        char = text[at]
        if char == "\\":
            escaped = text[at + 1 : at + 2]
            if escaped == "e":
                raise _FaultError(ESCAPE_E, at)
            if escaped == "x":
                raise _FaultError(ESCAPE_X, at)
            index = at + 2
        elif char == "\n":
            return at
        elif not multi_line:
            return at + 1
        elif text.startswith('"""', at):
            return _after_extra_quotes(text, at + 3, '"')
        else:
            index = at + 1


def _literal_string(text: str, start: int) -> int:
    if text.startswith("'''", start):
        end = text.find("'''", start + 3)
        if end == -1:
            return len(text)
        return _after_extra_quotes(text, end + 3, "'")
    found = _LITERAL_STOP.search(text, start + 1)
    if found is None:
        return len(text)
    return found.end() if found.group() == "'" else found.start()


def _after_extra_quotes(text: str, index: int, quote: str) -> int:
    # The end of a multiline string, from the index after the three quotes
    # that first close it. TOML lets the string end with one or two quotes of
    # its own, just before the closing delimiter: `"""a""""` holds `a"`, and
    # `'''a'''''` holds `a''`. So the delimiter is the last three quotes of a
    # run of up to five, and up to two more quotes belong to the string.
    for _ in range(_EXTRA_QUOTES):
        if text.startswith(quote, index):
            index += 1
    return index

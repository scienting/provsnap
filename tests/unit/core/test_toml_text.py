# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for TOML 1.0.0 text, the first step of reading a recipe.

Covers the TOML 1.0.0 step of "General Rules" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0015. `tomllib` reads TOML 1.1.0 from Python
3.15 on, so each test of an addition holds on every interpreter only because the
scan finds it first. The same goes for the three limits, which hold whatever the
interpreter's limit on the digits of an integer and its recursion limit.
"""

import datetime as dt
import inspect
import math
import sys
import tomllib

import pytest
from exact_errors import raises_exactly

from provsnap._core.errors import (
    InternalError,
    InvalidRecipeError,
    InvalidRegistryError,
    InvalidUnicodeError,
)
from provsnap._core.toml_text import (
    ESCAPE_E,
    ESCAPE_X,
    FLOAT_ROUNDS_TO_INFINITY,
    INTEGER_OUTSIDE_64_BITS,
    KEY_OF_MORE_THAN_32_PARTS,
    NESTED_DEEPER_THAN_32,
    NEWLINE_IN_INLINE_TABLE,
    TIME_WITHOUT_SECONDS,
    TRAILING_COMMA_IN_INLINE_TABLE,
    read_toml,
    toml_1_0_fault,
)


def _refused(text: str, message: str) -> None:
    with raises_exactly(InvalidRecipeError, message):
        read_toml(text)


def _refused_by_tomllib(text: str) -> None:
    # The message is that of `tomllib`, which shows that the scan let the text
    # through and `tomllib` refused it.
    with pytest.raises(tomllib.TOMLDecodeError) as caught:
        tomllib.loads(text)
    _refused(text, f"the recipe is not TOML: {caught.value}")


@pytest.mark.parametrize(
    ("text", "addition", "line"),
    [
        ("point = { x = 1, y = 2, }\n", TRAILING_COMMA_IN_INLINE_TABLE, 1),
        ("point = { x = 1,\t }\n", TRAILING_COMMA_IN_INLINE_TABLE, 1),
        ("point = {x = 1,}\n", TRAILING_COMMA_IN_INLINE_TABLE, 1),
        ("\n\npoint = {x = 1,}\n", TRAILING_COMMA_IN_INLINE_TABLE, 3),
        ('a = """"x"""\nb = { c = 1, }\n', TRAILING_COMMA_IN_INLINE_TABLE, 2),
        ("p = { x = { y = 1, } }\n", TRAILING_COMMA_IN_INLINE_TABLE, 1),
        ("p = { x = [1,], }\n", TRAILING_COMMA_IN_INLINE_TABLE, 1),
        ("a = 1\npoint = {\n  x = 1,\n  y = 2\n}\n", NEWLINE_IN_INLINE_TABLE, 2),
        ("point = { x = 1 # a comment\n}\n", NEWLINE_IN_INLINE_TABLE, 1),
        ("point = { x = 1\r\n}\n", NEWLINE_IN_INLINE_TABLE, 1),
        ("a = [{ x = 1\n}]\n", NEWLINE_IN_INLINE_TABLE, 1),
        ('color = "\\e[31m"\n', ESCAPE_E, 1),
        ('letter = "\\x41"\n', ESCAPE_X, 1),
        ('letter = """\n\\x41\n"""\n', ESCAPE_X, 2),
        ('letter = """\n\\e"""\n', ESCAPE_E, 2),
        ('letter = """\\e"""\n', ESCAPE_E, 1),
        ('letter = """ "\\e"""\n', ESCAPE_E, 1),
        ("a = '''''' \"\\e\"\n", ESCAPE_E, 1),
        ("a = '' \"\\e\"\n", ESCAPE_E, 1),
        ('a = "\\\\\\e"\n', ESCAPE_E, 1),
        ('a = "\\"\\e"\n', ESCAPE_E, 1),
        ("at = 1979-05-27T07:32Z\n", TIME_WITHOUT_SECONDS, 1),
        ("at = 1979-05-27T07:32\n", TIME_WITHOUT_SECONDS, 1),
        ("at = 1979-05-27 07:32\n", TIME_WITHOUT_SECONDS, 1),
        ("at = 1979-05-27T00:32-07:00\n", TIME_WITHOUT_SECONDS, 1),
        ("at = 07:32\n", TIME_WITHOUT_SECONDS, 1),
        ("a = [07:32:00, 07:32]\n", TIME_WITHOUT_SECONDS, 1),
    ],
)
def test_each_addition_of_toml_1_1_is_refused(
    text: str, addition: str, line: int
) -> None:
    """A newline or trailing comma in an inline table, two escapes, a short time."""
    _refused(text, f"the recipe is not TOML 1.0.0: {addition}, at line {line}")


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("a = '\\e and \\x41'\n", {"a": "\\e and \\x41"}),
        ("a = '''\n\\e\n\\x41\n'''\n", {"a": "\\e\n\\x41\n"}),
        ("# point = { x = 1, y = 2, }\nn = 1 # { x = 1, }\n", {"n": 1}),
        ('# "\\e" "\\x41"\ns = "text" # "\\e"\n', {"s": "text"}),
        ('a = "\\\\e"\nb = "\\\\x41"\n', {"a": "\\e", "b": "\\x41"}),
        ('a = "\\u0041\\U0001F600\\t"\n', {"a": "A\U0001f600\t"}),
        ('ids = [\n  "10",\n  "2",\n]\n', {"ids": ["10", "2"]}),
        ("t = { ids = [\n  1, # one\n  2,\n] }\n", {"t": {"ids": [1, 2]}}),
        ('t = { q = """one\ntwo""" }\n', {"t": {"q": "one\ntwo"}}),
        ("t = { q = '''one\ntwo''' }\n", {"t": {"q": "one\ntwo"}}),
        ('q = """\nSELECT 1 \\\n    FROM t\n"""\n', {"q": "SELECT 1 FROM t\n"}),
        ('a = "07:32"\nb = \'1979-05-27T07:32Z\'\n"07:32" = 1\n', None),
        ("a = { b = 1, c = 'x' }\n", {"a": {"b": 1, "c": "x"}}),
        ('a = { b = 1, c = "x" }\n', {"a": {"b": 1, "c": "x"}}),
        ("a = { b = 1, c = 2 }\n", {"a": {"b": 1, "c": 2}}),
        ("a = {}\n[t]\nb = [{ c = 1 }, { c = 2 }]\n", None),
        ('a = { b = "x"}\nc = 1\n', {"a": {"b": "x"}, "c": 1}),
        ("a = { b = 'x'}\nc = 1\n", {"a": {"b": "x"}, "c": 1}),
        ('a = """q""""\nb = 1\n', {"a": 'q"', "b": 1}),
        ('a = """q"""""\nb = 1\n', {"a": 'q""', "b": 1}),
        ("a = '''q''''\nb = 1\n", {"a": "q'", "b": 1}),
        ('a = """a""b"""\n', {"a": 'a""b'}),
        ("a = 1979-05-27\n", {"a": dt.date(1979, 5, 27)}),
        ("a = 1979-05-27T00:32:00.5-07:00\n", None),
        ("a = 07:32:00\n", {"a": dt.time(7, 32)}),
        ("a = +inf\nb = 0x1F\nc = 1_000\nd = -3.5e2\n", None),
    ],
)
def test_text_that_toml_1_0_allows_is_read(text: str, value: object) -> None:
    """Comments, literal strings, escaped backslashes, arrays, and times."""
    assert toml_1_0_fault(text) is None
    document = read_toml(text)
    if value is not None:
        assert document == value


def _at(text: str, marker: str) -> int:
    return text.index(marker)


@pytest.mark.parametrize(
    "text",
    [
        'a = """q""""  "\\e"',
        'a = """q"""""  "\\e"',
        "a = '''q''''  \"\\e\"",
        "a = '''q'''''  \"\\e\"",
        'a = "x" "\\e"',
        "a = 'x' \"\\e\"",
        'a = """ "" " """ "\\e"',
    ],
)
def test_the_scan_resumes_after_each_string_in_its_place(text: str) -> None:
    """A closing delimiter with one or two extra quotes ends its string there."""
    assert toml_1_0_fault(text) == (ESCAPE_E, _at(text, "\\"))


@pytest.mark.parametrize("text", ['a = """q""""""  "\\e"', "a = '''q''''''  \"\\e\""])
def test_a_third_extra_quote_opens_a_string(text: str) -> None:
    """Only two quotes may stand before a closing delimiter."""
    assert toml_1_0_fault(text) is None


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_one_line_string_ends_at_its_line(quote: str) -> None:
    """A string left open ends with its line, and the next line is scanned."""
    text = f"a = {quote}x\nb = {{ c = 1, }}"
    assert toml_1_0_fault(text) == (TRAILING_COMMA_IN_INLINE_TABLE, _at(text, ","))
    text = f"a = {{ b = {quote}x\n"
    assert toml_1_0_fault(text) == (NEWLINE_IN_INLINE_TABLE, _at(text, "\n"))


@pytest.mark.parametrize(
    "text",
    [
        'a = "x',
        'a = "x\\',
        'a = """x',
        'a = """x\\',
        "a = 'x",
        "a = '''x",
        "a = { b = 1, # c",
        "# c",
        "]",
        "}",
        "a = ]]",
        "",
    ],
)
def test_text_that_neither_version_allows_is_left_to_tomllib(text: str) -> None:
    """The scan finds no addition, and tomllib refuses the text."""
    assert toml_1_0_fault(text) is None
    if text not in {"# c", ""}:
        _refused_by_tomllib(text)


def test_an_empty_inline_table_and_one_with_a_comma_first() -> None:
    """`{}` is TOML 1.0.0; `{,}` breaks both versions, and is found."""
    assert toml_1_0_fault("a = {}") is None
    assert toml_1_0_fault("a = { }") is None
    assert toml_1_0_fault("a = {,}") == (TRAILING_COMMA_IN_INLINE_TABLE, 5)


def test_a_colon_outside_a_string_is_part_of_a_time() -> None:
    """So a lone colon, which neither version allows, is a short time."""
    assert toml_1_0_fault("a = :") == (TIME_WITHOUT_SECONDS, 4)


def test_a_newline_ends_a_comma_outside_an_inline_table() -> None:
    """A comma in an array, or at the top, never makes a trailing comma."""
    assert toml_1_0_fault("a = [1,\n]\nb = { c = 1 }") is None
    assert toml_1_0_fault("a = [{ b = 1 },]") is None
    assert toml_1_0_fault(",\n}") is None


def test_toml_that_does_not_parse_is_a_recipe_error() -> None:
    """The message of tomllib, and a recipe error."""
    _refused(
        "a = 1\nb =\n",
        "the recipe is not TOML: Invalid value (at line 2, column 4)",
    )


def test_only_text_is_read() -> None:
    """Bytes are decoded first, by the caller."""
    with raises_exactly(InternalError, "expected TOML text, not bytes"):
        read_toml(b"a = 1")  # ty: ignore[invalid-argument-type]


def test_a_long_text_is_scanned_in_one_pass() -> None:
    """A megabyte of open brackets, quotes, and commas, each once."""
    assert toml_1_0_fault("a = " + "[" * 10**6) == (NESTED_DEEPER_THAN_32, 36)
    assert toml_1_0_fault('"' * 10**6) is None
    assert toml_1_0_fault("a = {" + "," * 10**6) is None
    assert toml_1_0_fault("a = [" + "{b=1}," * 10**5 + "]") is None


def test_only_a_space_or_a_tab_stands_between_a_trailing_comma_and_the_brace() -> None:
    """TOML's whitespace; a lone carriage return breaks both versions."""
    assert toml_1_0_fault("p = {x = 1,\r}\n") is None
    _refused_by_tomllib("p = {x = 1,\r}\n")


@pytest.mark.parametrize(
    ("text", "code_point"),
    [
        ('a = "\ud800"\n', "D800"),
        ("# \udfff\na = 1\n", "DFFF"),
        ("a = '\udbff'", "DBFF"),
    ],
)
def test_a_surrogate_is_never_text(text: str, code_point: str) -> None:
    """No UTF-8 text holds one, in a string, a comment, or anywhere."""
    with raises_exactly(
        InvalidUnicodeError,
        f"U+{code_point} is a surrogate code point, not a Unicode scalar value",
    ):
        read_toml(text)


def test_a_surrogate_is_found_before_an_addition_of_toml_1_1() -> None:
    """The text is checked as text first, and only then as TOML."""
    with raises_exactly(
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ):
        read_toml('a = "\\e"\nb = "\ud800"\n')


@pytest.mark.parametrize("text", ['a = 1 # "\\e"', "a = '''\"\\e\""])
def test_a_comment_or_a_literal_string_left_open_runs_to_the_end(text: str) -> None:
    """Nothing in it is scanned, though the text ends before it does."""
    assert toml_1_0_fault(text) is None


_OUTSIDE = "the recipe is outside the TOML limits of the lock specification"


def _beyond(value: str) -> str:
    return f"n = {value}\n"


@pytest.mark.parametrize(
    "value",
    [
        "9223372036854775808",
        "+9223372036854775808",
        "-9223372036854775809",
        "9_223_372_036_854_775_808",
        "10000000000000000000",
        "99999999999999999999",
        "1" + "0" * 5000,
        "0x8000000000000000",
        "0xFFFFFFFFFFFFFFFF",
        "0x1_0000_0000_0000_0000",
        "0o1000000000000000000000",
        "0b1" + "0" * 63,
    ],
)
def test_an_integer_beyond_64_bits_is_refused(value: str) -> None:
    """Decided by its digits, in every base, however long its text."""
    text = _beyond(value)
    assert toml_1_0_fault(text) == (INTEGER_OUTSIDE_64_BITS, 4)
    _refused(text, f"{_OUTSIDE}: {INTEGER_OUTSIDE_64_BITS}, at line 1")


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("9223372036854775807", 2**63 - 1),
        ("+9223372036854775807", 2**63 - 1),
        ("-9223372036854775808", -(2**63)),
        ("9_223_372_036_854_775_807", 2**63 - 1),
        ("99", 99),
        ("0", 0),
        ("-0", 0),
        ("0x7FFF_FFFF_FFFF_FFFF", 2**63 - 1),
        ("0x7fffffffffffffff", 2**63 - 1),
        ("0x0000_0000_7fff_ffff_ffff_ffff", 2**63 - 1),
        ("0x0", 0),
        ("0o777777777777777777777", 2**63 - 1),
        ("0o0777777777777777777777", 2**63 - 1),
        ("0b" + "1" * 63, 2**63 - 1),
        ("0b00" + "1" * 63, 2**63 - 1),
    ],
)
def test_an_integer_within_64_bits_is_read(value: str, number: int) -> None:
    """The bounds themselves, leading zeros, underscores, and either case."""
    assert toml_1_0_fault(_beyond(value)) is None
    assert read_toml(_beyond(value)) == {"n": number}


@pytest.mark.parametrize(
    "text",
    [
        "99999999999999999999 = 1\n",
        "t = { 99999999999999999999 = 2 }\n",
        "a.99999999999999999999.b = 1\n",
        "[99999999999999999999]\nx = 1\n",
        "[[99999999999999999999]]\nx = 1\n",
        "[t.99999999999999999999]\n",
        "a = [{ 99999999999999999999 = 1 }]\n",
        "1e400 = 1\n",
        'a = "x"\n99999999999999999999 = 1\n',
        "a = 'x'\n99999999999999999999 = 1\n",
        "a = {}\n99999999999999999999 = 1\n",
        "a = []\n99999999999999999999 = 1\n",
        "a = 1\n99999999999999999999 = 1\n",
        'a = { b = "x", 99999999999999999999 = 1 }\n',
    ],
)
def test_a_key_of_digits_is_no_number(text: str) -> None:
    """A bare key, a dotted key's part, and a header's are keys, of any length."""
    assert toml_1_0_fault(text) is None
    read_toml(text)


@pytest.mark.parametrize(
    "text",
    [
        "a = [1, 99999999999999999999]\n",
        "a = [[1], [99999999999999999999]]\n",
        "a = [{ b = 99999999999999999999 }]\n",
        "a = { b = 1, c = 99999999999999999999 }\n",
        "a = [\n  1,\n  99999999999999999999,\n]\n",
    ],
)
def test_a_number_in_an_array_or_an_inline_table_is_a_value(text: str) -> None:
    """Every element of an array, and every value after an equals sign."""
    fault, at = toml_1_0_fault(text) or ("", 0)
    assert (fault, at) == (INTEGER_OUTSIDE_64_BITS, text.index("9999"))


@pytest.mark.parametrize(
    "value",
    ["1e400", "-1e400", "+1e400", "1.7976931348623159e308", "1_0e3_08", "1e1_000"],
)
def test_a_float_that_rounds_to_an_infinity_is_refused(value: str) -> None:
    """`1e400` is not `inf`."""
    text = f"x = {value}\n"
    assert toml_1_0_fault(text) == (FLOAT_ROUNDS_TO_INFINITY, 4)
    _refused(text, f"{_OUTSIDE}: {FLOAT_ROUNDS_TO_INFINITY}, at line 1")


def test_a_finite_float_and_inf_and_nan_written_so_are_read() -> None:
    """The largest finite value, one that rounds to zero, and the two names."""
    text = (
        "a = 1.7976931348623157e308\nb = 1e-400\nc = inf\nd = -inf\ne = nan\nf = 1.5\n"
    )
    document = read_toml(text)
    assert document["a"] == 1.7976931348623157e308
    assert document["b"] == 0
    assert document["c"] == math.inf
    assert document["d"] == -math.inf
    assert math.isnan(document["e"])
    assert document["f"] == 1.5


def _nested(depth: int, opening: str = "[", closing: str = "]") -> str:
    return "x = " + opening * depth + "1" * (opening != "[") + closing * depth + "\n"


def _opening(text: str, count: int) -> int:
    opened = 0
    for index, char in enumerate(text):
        opened += char in "[{"
        if opened == count:
            return index
    raise AssertionError(count)


@pytest.mark.parametrize(
    ("opening", "closing", "per"),
    [("[", "]", 1), ("{a = ", "}", 1), ("[{a = ", "}]", 2)],
)
def test_values_nest_at_most_32_deep(opening: str, closing: str, per: int) -> None:
    """Arrays and inline tables, alone or mixed, counted on the scan's stack."""
    deepest = _nested(32 // per, opening, closing)
    assert toml_1_0_fault(deepest) is None
    read_toml(deepest)
    text = _nested(32 // per + 1, opening, closing)
    assert toml_1_0_fault(text) == (NESTED_DEEPER_THAN_32, _opening(text, 33))
    _refused(text, f"{_OUTSIDE}: {NESTED_DEEPER_THAN_32}, at line 1")


def test_a_thousand_arrays_are_refused_before_tomllib_could_recurse() -> None:
    """No recursion limit decides: the 33rd bracket does."""
    text = "x = " + "[" * 1000 + "]" * 1000
    assert toml_1_0_fault(text) == (NESTED_DEEPER_THAN_32, 36)


@pytest.mark.parametrize(
    "text",
    [
        "x = [" + "[], " * 40 + "]\n",
        "x = [" + "{}, " * 40 + "]\n",
        "[t]\n[u]\n[[v]]\n[[v]]\nx = " + "[" * 32 + "]" * 32 + "\n",
        "a" + ".a" * 31 + " = 1\n",
        "[a" + ".a" * 31 + "]\nb = 1\n",
        's = "' + "[" * 40 + '"\n# ' + "{" * 40 + "\nx = [[], [], [[]]]\n",
        "s = '" + "[" * 40 + "'\nx = 1\n",
    ],
)
def test_brackets_that_do_not_nest_are_not_counted(text: str) -> None:
    """Arrays side by side, table headers, dotted keys, strings, and comments."""
    assert toml_1_0_fault(text) is None
    read_toml(text)


@pytest.mark.parametrize(
    "text",
    [
        "[t]\nx = " + "[" * 33 + "]" * 33 + "\n",
        "[[t]]\nx = " + "[" * 33 + "]" * 33 + "\n",
        "a = [[]]\nx = " + "[" * 33 + "]" * 33 + "\n",
    ],
)
def test_the_depth_counts_from_each_value(text: str) -> None:
    """A table header, or a closed value before, leaves no depth behind."""
    assert toml_1_0_fault(text) == (NESTED_DEEPER_THAN_32, text.index("x = ") + 36)


def test_the_first_fault_in_the_text_is_found() -> None:
    """An addition and a limit, whichever comes first."""
    assert toml_1_0_fault('x = 1e400 # "\\e"\n') == (FLOAT_ROUNDS_TO_INFINITY, 4)
    assert toml_1_0_fault('n = 1\nx = "\\e"\ny = 1e400\n') == (ESCAPE_E, 11)


def test_another_document_names_itself_and_its_error() -> None:
    """A registry fails the step with its own error and its own name."""
    for text, message in [
        (
            "a = {b = 1,}\n",
            (
                "the registry file is not TOML 1.0.0: a trailing comma in an inline"
                " table, at line 1"
            ),
        ),
        (
            "\na = 1e400\n",
            (
                "the registry file is outside the TOML limits of the lock"
                " specification: a float that rounds to an infinity, at line 2"
            ),
        ),
        (
            "a =\n",
            "the registry file is not TOML: Invalid value (at line 1, column 4)",
        ),
    ]:
        with raises_exactly(InvalidRegistryError, message):
            read_toml(text, error=InvalidRegistryError, document="the registry file")


@pytest.mark.parametrize(
    "text",
    [
        "x = " + "0" * 10**6 + "a",
        "x = " + "1_" * 10**6,
        "x = " + "1" * 10**6 + ".5",
        "x = 1e" + "9" * 10**6,
        "x = 0x" + "0" * 10**6 + "g",
        "x = [" + "1, " * 10**5 + "]",
        "99999999999999999999 = 1\n" * 10**4,
    ],
)
def test_the_limits_take_one_pass_over_a_long_text(text: str) -> None:
    """Long numbers, and many of them, each read once."""
    toml_1_0_fault(text)


def test_equals_signs_in_a_row_wait_for_one_value() -> None:
    """Text that no version allows, held in memory by its nesting alone."""
    assert toml_1_0_fault("a = = 1\n99999999999999999999 = 1\n") is None
    assert toml_1_0_fault("=" * 10**5 + " 99999999999999999999") == (
        INTEGER_OUTSIDE_64_BITS,
        10**5 + 1,
    )


def _key(parts: int, part: str = "a", dot: str = ".") -> str:
    return dot.join([part] * parts)


@pytest.mark.parametrize(
    ("place", "text"),
    [
        ("pair", "{key} = 1\n"),
        ("header", "[{key}]\n"),
        ("array header", "[[{key}]]\n"),
        ("inline key", "t = {{{key} = 1}}\n"),
    ],
)
def test_a_key_has_at_most_32_parts(place: str, text: str) -> None:
    """In each of the four places a key stands, decided before tomllib reads."""
    assert place
    assert toml_1_0_fault(text.format(key=_key(32))) is None
    read_toml(text.format(key=_key(32)))
    for parts in (33, 1001, 5001):
        beyond = text.format(key=_key(parts))
        assert toml_1_0_fault(beyond) == (KEY_OF_MORE_THAN_32_PARTS, beyond.index("a"))
        _refused(beyond, f"{_OUTSIDE}: {KEY_OF_MORE_THAN_32_PARTS}, at line 1")


@pytest.mark.parametrize(
    ("key", "parts"),
    [
        (_key(16, '"a.b"') + "." + _key(16, "'c.d'"), 32),
        (_key(32, "a", " . "), 32),
        (_key(32, "a", "\t.\t"), 32),
        (_key(32, "1"), 32),
        ('a."b.c".d', 3),
        ('"' + "." * 100 + '"', 1),
    ],
)
def test_a_quoted_key_is_one_part_and_spaces_change_nothing(
    key: str, parts: int
) -> None:
    """A part is a bare key or one quoted key; dots join them."""
    assert parts <= 32
    assert toml_1_0_fault(f"{key} = 1\n") is None
    read_toml(f"{key} = 1\n")


@pytest.mark.parametrize(
    "key",
    [
        _key(17, '"a.b"') + "." + _key(16, "'c.d'"),
        _key(33, "a", " . "),
        _key(33, "a", "\t.\t"),
        _key(33, "1"),
    ],
)
def test_the_33rd_part_is_refused_however_it_is_written(key: str) -> None:
    """At the token that brings the dots to 32."""
    fault, _ = toml_1_0_fault(f"{key} = 1\n") or ("", 0)
    assert fault == KEY_OF_MORE_THAN_32_PARTS


@pytest.mark.parametrize(
    "text",
    [
        "[{k}]\n{k} = 1\n",
        "[[{k}]]\n{k} = 1\n",
        "t = {{{k} = 1, {j} = 2}}\n",
        "{k} = {{{k} = {{{k} = 1}}}}\n",
        "d = 1979-05-27 07:32:00.5\n{k} = 1\n",
        "t = {{d = 1979-05-27 07:32:00.5, {k} = 1}}\n",
        "d = [1979-05-27 07:32:00.5]\n{k} = 1\n",
        "{k} = 1\n{k}.b = 2\n".replace("{k}.b", "b"),
    ],
)
def test_each_key_is_counted_alone(text: str) -> None:
    """A header and the key under it, and the keys of nested inline tables."""
    filled = text.format(k=_key(32), j=_key(32, "b"))
    assert toml_1_0_fault(filled) is None
    read_toml(filled)


def test_the_value_after_a_key_is_no_part_of_it() -> None:
    """Dots in a value, such as in a float or a string, join no key."""
    text = _key(32) + " = 1.5\n" + _key(32) + ' = "a.b.c"\n'
    assert toml_1_0_fault(text) is None


def test_a_stack_that_runs_out_is_the_run_at_fault() -> None:
    """Text within the limits, read with too little room: an internal error."""
    text = "x = " + "[" * 32 + "]" * 32 + "\n"
    read_toml(text)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack(0)) + 25)
    try:
        with raises_exactly(
            InternalError,
            "the call stack ran out while the recipe was read as TOML, though the"
            " step needs a bounded depth of calls: call it with more room",
        ):
            read_toml(text)
    finally:
        sys.setrecursionlimit(limit)

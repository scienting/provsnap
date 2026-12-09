# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier read TOML 1.0.0 alike, as `tomllib` 1.0 does.

Covers the TOML 1.0.0 step of "General Rules" in the lock specification
(`docs/spec/lock-v1.md`), the first of the two steps that read a recipe: a recipe
is TOML 1.0.0, read alike on every interpreter. Python's `tomllib` reads TOML
1.0.0 up to Python 3.14 and TOML 1.1.0 from 3.15, so both implementations scan
the text for the four additions of TOML 1.1.0 before they parse it. This test
draws TOML 1.0.0 documents in many spellings, plants one TOML 1.1.0 addition
where it counts (in code) or where it is ordinary text (in a comment or a
literal string), or plants an error that no TOML allows, and compares the two
readers. Where the interpreter's `tomllib` reads TOML 1.0.0, it is a third
reader that both must match.

The step has four limits, each decided by the text: integers from -2^63 to
2^63 - 1 in every base, floats that do not round to an infinity, values that
nest at most 32 deep, and keys of at most 32 parts. The test draws text on
both sides of each edge, digit strings of thousands of digits among it, whose
outcome no setting of `PYTHONINTMAXSTRDIGITS` may change. `tomllib` is a
reference for text within the limits only: beyond them it reads what lock-v1
rejects by rule. ADR 0015 holds the reasons for these rules.
"""

import string
import tomllib
from collections.abc import Callable

import pytest
from hypothesis import event, given
from hypothesis import strategies as st
from property.differential import ACCEPTED, Outcome, agree, exact

from oracle.lockv1 import read_toml_1_0
from provsnap._core.toml_text import read_toml

INVALID_STRUCTURE = "recipe.invalid_structure"


def _tomllib_reads_1_0() -> bool:
    # A trailing comma in an inline table is TOML 1.1.0 only.
    try:
        tomllib.loads("t = {a = 1,}")
    except tomllib.TOMLDecodeError:
        return True
    return False


TOMLLIB_READS_1_0 = _tomllib_reads_1_0()
"""Whether this interpreter's `tomllib` reads TOML 1.0.0, not 1.1.0."""

_ESCAPES = {
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\x0c": "\\f",
    "\r": "\\r",
    '"': '\\"',
    "\\": "\\\\",
}
_SAFE = st.characters(codec="utf-8", exclude_categories=("Cc", "Cs"))
_TEXT = st.text(
    _SAFE | st.sampled_from('\t\n"\\\x00\x7f\x1b\u00e9\U0001f600'), max_size=8
)


def basic_string(draw: st.DrawFn, text: str) -> str:
    """Write a TOML basic string, escaping characters at random.

    Args:
        draw: Hypothesis's draw function.
        text: The string.

    Returns:
        The quoted string, in TOML 1.0.0.
    """
    out = []
    for char in text:
        code = ord(char)
        if char in _ESCAPES and draw(st.booleans()):
            out.append(_ESCAPES[char])
        elif (
            char in _ESCAPES
            or code < 0x20
            or code == 0x7F
            or draw(st.integers(0, 5)) == 0
        ):
            out.append(f"\\u{code:04X}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


@st.composite
def strings(draw: st.DrawFn) -> str:
    """Draw a TOML string: basic, literal, or multiline.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The string as TOML text.
    """
    text = draw(_TEXT)
    kind = draw(st.integers(0, 3))
    plain = "".join(char for char in text if char not in "'\n\x00\x7f\x1b")
    if kind == 1:
        return "'" + plain + "'"
    if kind == 2:
        return "'''\n" + plain.replace("'", "") + "\n'''"
    if kind == 3:
        inner = basic_string(draw, text)[1:-1]
        return '"""\n' + inner.replace('"', '\\"') + ' \\\n   end"""'
    return basic_string(draw, text)


INTEGERS = st.one_of(
    st.integers(-(2**63), 2**63 - 1).map(str),
    st.integers(0, 2**31).map(
        lambda value: f"{value:_}" if value > 999 else str(value)
    ),
    st.sampled_from(
        (
            "+99",
            "-17",
            "0",
            "+0",
            "-0",
            "1_000",
            "0xDEADBEEF",
            "0xdead_beef",
            "0o755",
            "0b1101_0110",
        )
    ),
)
"""TOML 1.0.0 integers, in decimal and in the other bases, with underscores."""

FLOATS = st.one_of(
    st.floats(allow_nan=False, allow_infinity=False)
    .map(repr)
    .filter(lambda text: "e" in text or "." in text),
    st.sampled_from(
        (
            "+1.0",
            "3.1415",
            "-0.01",
            "5e+22",
            "1e06",
            "-2E-2",
            "6.626e-34",
            "224_617.445_991",
            "inf",
            "+inf",
            "-inf",
            "nan",
            "+nan",
            "-nan",
            "-0.0",
        )
    ),
)
"""TOML 1.0.0 floats, special values included."""

DATES = st.sampled_from(
    (
        "1979-05-27T07:32:00Z",
        "1979-05-27T00:32:00-07:00",
        "1979-05-27T00:32:00.999999-07:00",
        "1979-05-27 07:32:00Z",
        "1979-05-27t07:32:00z",
        "1979-05-27T07:32:00",
        "1979-05-27T00:32:00.999999",
        "1979-05-27",
        "07:32:00",
        "00:32:00.999999",
        "2024-02-29",
    )
)
"""Every kind of TOML 1.0.0 date and time, each with its seconds."""

SCALARS = st.one_of(
    strings(), INTEGERS, FLOATS, st.sampled_from(("true", "false")), DATES
)

_BARE_KEYS = st.text(
    string.ascii_letters + string.digits + "_-", min_size=1, max_size=6
)


@st.composite
def keys(draw: st.DrawFn) -> str:
    """Draw a TOML key: bare, quoted, or dotted.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The key as TOML text.
    """
    parts = [
        draw(
            _BARE_KEYS
            | _BARE_KEYS.map(lambda key: f'"{key} q"')
            | _BARE_KEYS.map(lambda key: f"'{key}.l'")
        )
        for _ in range(draw(st.integers(1, 2)))
    ]
    return draw(st.sampled_from((".", " . "))).join(parts)


@st.composite
def values(draw: st.DrawFn, depth: int = 0) -> str:
    """Draw a TOML value: a scalar, an array, or an inline table.

    Args:
        draw: Hypothesis's draw function.
        depth: How deep the value is nested.

    Returns:
        The value as TOML text.
    """
    kind = draw(st.integers(0, 5)) if depth < 2 else 0
    if kind == 4:
        items = [draw(values(depth + 1)) for _ in range(draw(st.integers(0, 3)))]
        space = draw(st.sampled_from((" ", "\n  ", " # a comment, [x = {}]\n  ")))
        trailing = draw(st.sampled_from(("", ",", ",\n"))) if items else ""
        return "[" + space + ("," + space).join(items) + trailing + "]"
    if kind == 5:
        pairs = {
            draw(_BARE_KEYS): draw(values(depth + 1))
            for _ in range(draw(st.integers(0, 3)))
        }
        return "{" + ", ".join(f"{key} = {value}" for key, value in pairs.items()) + "}"
    return draw(SCALARS)


@st.composite
def documents(draw: st.DrawFn) -> str:
    """Draw a TOML 1.0.0 document: pairs, tables, arrays of tables, and comments.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The text.
    """
    lines = []
    for table in range(draw(st.integers(0, 3))):
        if table:
            # Longer than any drawn bare key, so no key of the document is it.
            headers = (
                "[table_{n}]",
                "[table_{n}.sub]",
                "[[array_{n}]]",
                "[ 'quoted table {n}' ]",
            )
            header = draw(st.sampled_from(headers))
            lines.append(header.format(n=table))
        names = draw(st.lists(_BARE_KEYS, max_size=3, unique=True))
        for name in names:
            comment = draw(st.sampled_from(("", "  # note", "\t#\t{a = 1,} \\e")))
            lines.append(f"{name} = {draw(values())}{comment}")
    return "\n".join(lines) + draw(st.sampled_from(("", "\n", "\r\n")))


ADDITIONS = (
    "planted_t = {a = 1,\n b = 2}",
    "planted_t = {\n}",
    "planted_t = {a = 1,}",
    "planted_t = {a = {b = 1,}}",
    'planted_e = "\\e"',
    'planted_x = "\\x41"',
    'planted_x = """\\x41"""',
    "planted_t = 07:32",
    "planted_d = 1979-05-27T07:32Z",
    "planted_d = 1979-05-27 07:32",
    "planted_d = 1979-05-27T07:32-07:00",
    "planted_a = [07:32]",
)
"""Text that TOML 1.1.0 allows and TOML 1.0.0 does not: a newline or a
trailing comma in an inline table, the escapes `\\e` and `\\xHH`, and a
time without seconds."""

HIDDEN = (
    "# t = {a = 1,}",
    '# e = "\\e" and 07:32',
    "planted_l = '\\e and \\x41 and {a = 1,}'",
    "planted_l = '''07:32\n{a = 1,\n}'''",
    'planted_b = "{a = 1,} 07:32"',
    "planted_a = [\n  1,\n  2,\n]",
    "planted_t = {a = [\n 1,\n]}",
    "planted_t = 07:32:00",
)
"""The same characters where TOML 1.0.0 allows them: in a comment, in a
string, or in an array, which may span lines and end with a comma."""

ERRORS = (
    "planted_x = 1\nplanted_x = 2",
    "planted_x = ",
    "= 1",
    'planted_x = "\\q"',
    'planted_x = "unterminated',
    "planted_x = 01",
    "planted_x = 1979-13-27",
    "planted_x = 1__0",
    "planted_x = 0x",
    "[planted_t]\n[planted_t]",
    'planted_x = "a\x01"',
    "planted_x = [1 2]",
    "planted_x = 1e",
)
"""Text that no version of TOML allows."""


BASES = {
    "decimal": (10, "", "d"),
    "hexadecimal": (16, "0x", "x"),
    "octal": (8, "0o", "o"),
    "binary": (2, "0b", "b"),
}
"""The four bases of a TOML integer: the radix, the prefix, and the format."""

LONG_BEYOND = 5000
"""The count of digits of an integer far beyond 64 bits, more than
`PYTHONINTMAXSTRDIGITS` allows by default."""


@st.composite
def integers_at_edge(draw: st.DrawFn, base: str, *, within: bool) -> str:
    """Draw an integer at an edge of the 64-bit range, written in a base.

    Only a decimal integer has a sign in TOML 1.0.0, so only it reaches
    -2^63. Hexadecimal, octal, and binary integers may have leading zeros,
    which do not change the value, as many as thousands of them. Beyond the
    range, some integers have thousands of digits, whose outcome no setting
    of `PYTHONINTMAXSTRDIGITS` may change.

    Args:
        draw: Hypothesis's draw function.
        base: One of `BASES`.
        within: Whether the integer is within the range.

    Returns:
        The integer's text.
    """
    radix, prefix, spelling = BASES[base]
    negative = radix == 10 and draw(st.booleans())
    sign = "-" if negative else draw(st.sampled_from(("", "+"))) if radix == 10 else ""
    if not within and draw(st.integers(0, 4)) == 0:
        # Text, not `str()`, writes it: `str()` follows `PYTHONINTMAXSTRDIGITS`.
        first = draw(st.sampled_from(string.hexdigits[1:radix]))
        rest = draw(st.sampled_from(string.hexdigits[:radix]))
        return f"{sign}{prefix}{first}{rest * LONG_BEYOND}"
    largest = 2**63 if negative else 2**63 - 1
    step = draw(st.integers(0, 3) | st.integers(0, 2**63 - 1))
    magnitude = largest - step if within else largest + 1 + step
    digits = format(magnitude, spelling)
    if radix == 16 and draw(st.booleans()):
        digits = digits.upper()
    if radix != 10:
        digits = "0" * draw(st.sampled_from((0, 0, 1, 3, LONG_BEYOND))) + digits
    group = draw(st.integers(0, 4))
    if group:
        # An underscore between each group of digits, counted from the right.
        reverse = digits[::-1]
        digits = "_".join(
            reverse[i : i + group] for i in range(0, len(reverse), group)
        )[::-1]
    return f"{sign}{prefix}{digits}"


HALFWAY = 2**1024 - 2**970
"""The number halfway between the largest finite binary64 value and 2^1024.

Its 309 digits are within every setting of `PYTHONINTMAXSTRDIGITS`. A tie
goes to the even significand, the one of 2^1024, so it rounds to infinity.
"""

FLOATS_WITHIN = st.sampled_from(
    (
        f"{HALFWAY - 1}.0",
        f"{HALFWAY - 1}e0",
        "inf",
        "+inf",
        "-inf",
        "nan",
        "+nan",
        "-nan",
        "1e-400",
        "-1e-400",
        "1.7976931348623157e308",
        "5e-324",
        "-0.0",
        "1" * 400 + "e-100",
    )
)
"""Floats that pass: the infinities and NaN written so, the largest finite
values, a long one, and values that round to zero."""

FLOATS_BEYOND = st.sampled_from(
    (
        f"{HALFWAY}.0",
        f"-{HALFWAY}e0",
        "1e400",
        "-1e309",
        "1.7976931348623159e308",
        "9" * 400 + ".0",
        "1E+999",
        "1_000e400",
    )
)
"""Floats written with digits whose nearest binary64 value is an infinity,
the halfway tie among them."""


def nested(draw: st.DrawFn, depth: int) -> str:
    """Write a value of arrays and inline tables nested to a depth.

    Args:
        draw: Hypothesis's draw function.
        depth: How many arrays and inline tables enclose the innermost value.

    Returns:
        The value's text.
    """
    text = draw(st.sampled_from(("1", '"]]"', "'}'")))
    for level in range(depth):
        space = draw(st.sampled_from(("", " ")))
        if draw(st.booleans()):
            text = f"[{space}{text}{space}]"
        else:
            text = f"{{{space}n{level} = {text}{space}}}"
    return text


def dotted(draw: st.DrawFn, parts: int, first: str) -> str:
    """Write a key of some parts, bare and quoted, joined by dots.

    Args:
        draw: Hypothesis's draw function.
        parts: How many parts the key has.
        first: Its first part.

    Returns:
        The key's text.
    """
    # Two draws spell the whole key, so that a value under 1,088 keys costs few
    # draws. The parts step through the four forms, from a drawn one by a drawn
    # step, which gives a key of one form, of two, or of all four.
    start, step = draw(st.integers(0, 3)), draw(st.integers(0, 3))
    forms = [
        (f"k{index}", f'"q.{index}"', f"'l.{index}'", str(index))
        for index in range(parts)
    ]
    names = [first] + [
        forms[index][(start + index * step) % 4] for index in range(1, parts)
    ]
    return draw(st.sampled_from((".", " . ", "\t."))).join(names)


EDGE = 32
"""The limit on nesting and on the parts of a key."""


RUNAWAY = 100_000
"""A depth and a count of key parts far beyond the limits, at which a reader
that recursed once for each would exhaust Python's stack."""

LIMITS = (
    *(f"{base} integer" for base in BASES),
    "float",
    "nesting",
    "pair key",
    "header",
    "array header",
    "inline key",
    "deepest value",
)
"""The four limits of the TOML 1.0.0 step: integers in each of their four bases,
floats, nesting, the parts of a key in each of its four places, and all at once."""


def deepest(draw: st.DrawFn, *, within: bool) -> str:
    """Write the deepest value within the limits, or one just beyond them.

    A header of 32 parts holds a key of 32 parts, whose value is 32 inline
    tables, each under a key of 32 parts: 1,088 tables in all. The limits
    allow that, because they hold for each key and each value and not for the
    document as a whole. Beyond the limits, one of those has a part or a level
    more.

    Args:
        draw: Hypothesis's draw function.
        within: Whether the value lies within the limits.

    Returns:
        Two lines: the header, and the pair.
    """
    over = draw(
        st.sampled_from(
            ("none",) if within else ("header", "key", "inline key", "nesting")
        )
    )
    depth = EDGE + (over == "nesting")
    deep_level = draw(st.integers(0, depth - 1))
    # The innermost value is not an array or a table, which would be a level.
    value = draw(st.sampled_from(("1", '"]"', "'}'")))
    for level in range(depth):
        parts = EDGE + (over == "inline key" and level == deep_level)
        value = f"{{ {dotted(draw, parts, f'n{level}')} = {value} }}"
    header = dotted(draw, EDGE + (over == "header"), "planted_h")
    key = dotted(draw, EDGE + (over == "key"), "planted_k")
    return f"[{header}]\n{key} = {value}"


KEY_PLACES: dict[str, tuple[str, Callable[[str, str], str]]] = {
    "pair key": ("planted_k", lambda key, value: f"{key} = {value}"),
    "header": ("planted_h", lambda key, _: f"[{key}]"),
    "array header": ("planted_a", lambda key, _: f"[[{key}]]"),
    "inline key": ("k0", lambda key, value: f"planted_t = {{ {key} = {value} }}"),
}
"""The four places of a key: its first part, and how a line holds it and a
value."""

KEY_VALUES = st.sampled_from(
    (
        "1",
        "3.14",
        "6.626e-34",
        "1979-05-27 07:32:00.5",
        "1979-05-27 00:32:00.999-07:00",
        "07:32:00.123",
        '"a.b.c"',
        "'x . y'",
        "[1.5, 1979-05-27 07:32:00.5]",
        "{ x = 1.5, y.z = 2.5 }",
    )
)
"""Values after a key at its limit whose dots are not parts of a key."""


@st.composite
def limits(draw: st.DrawFn, *, within: bool, kind: str | None = None) -> str:
    """Draw text that lies just within one of the four limits, or beyond it.

    Args:
        draw: Hypothesis's draw function.
        within: Whether the text lies within the limit.
        kind: One of `LIMITS`, or None to draw one.

    Returns:
        The text, one line or two, whose keys start with `planted_`.
    """
    if kind is None:
        kind = draw(st.sampled_from(LIMITS))
    if kind.endswith(" integer"):
        base = kind.removesuffix(" integer")
        return f"planted_i = {draw(integers_at_edge(base, within=within))}"
    if kind == "float":
        return f"planted_f = {draw(FLOATS_WITHIN if within else FLOATS_BEYOND)}"
    if kind == "deepest value":
        return deepest(draw, within=within)
    sizes = st.integers(EDGE - 3, EDGE) | st.integers(1, EDGE)
    size = draw(sizes if within else st.integers(EDGE + 1, EDGE + 8) | st.just(RUNAWAY))
    # At RUNAWAY, the text is written without a draw for each level or part.
    if kind == "nesting":
        value = f"{'[' * size}1{']' * size}" if size == RUNAWAY else nested(draw, size)
        return f"planted_n = {value}"
    first, place = KEY_PLACES[kind]
    if size == RUNAWAY:
        return place(first + ".k" * (size - 1), "1")
    return place(dotted(draw, size, first), draw(KEY_VALUES))


DIGITS_KEY = (
    "12345678901234567890123 = 1",
    "1" * 5000 + " = 9223372036854775807",
    "planted_d = { 3.14 = 1 }",
    "planted_d = { 99999999999999999999 = 1 }",
    "planted_d.99999999999999999999.1 = 2",
    "1e400 = 1",
    "inf.nan = 1",
    "1979-05-27 = 1",
    "[planted_d.99999999999999999999]",
    "[[planted_d." + "9" * 5000 + "]]",
)
"""Bare keys of digits, of any length and in every place, and digits with a
dot or an exponent before an equals sign, which are keys and not numbers."""


PLANTED: dict[str, tuple[str, ...]] = {
    "addition": ADDITIONS,
    "hidden": HIDDEN,
    "error": ERRORS,
    "digits key": DIGITS_KEY,
}
"""The lines that `toml_texts` plants, by kind."""


@st.composite
def toml_texts(draw: st.DrawFn) -> tuple[str, str, bool, bool]:
    """Draw TOML text, perhaps with one planted line.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The text; `ACCEPTED` or `recipe.invalid_structure`; whether the
        text is TOML 1.1.0 but not TOML 1.0.0; and whether `tomllib` is a
        reference for it, which it is not beyond a limit of the TOML 1.0.0
        step.
    """
    document: str = draw(documents())
    kinds = (
        "none",
        "addition",
        "hidden",
        "error",
        "within a limit",
        "beyond a limit",
        "digits key",
    )
    kind = draw(st.sampled_from(kinds))
    if kind == "none":
        return document, ACCEPTED, False, True
    if kind in {"within a limit", "beyond a limit"}:
        line = draw(limits(within=kind == "within a limit"))
    else:
        line = draw(st.sampled_from(PLANTED[kind]))
    # The planted line goes first, so that no table of the document holds it.
    text = line + "\n" + document
    accepted = kind in {"hidden", "within a limit", "digits key"}
    return (
        text,
        ACCEPTED if accepted else INVALID_STRUCTURE,
        kind == "addition",
        kind != "beyond a limit",
    )


def check_tomllib(text: str, code: str, found: Outcome, *, only_1_1: bool) -> None:
    """Check that `tomllib` reads text within the limits as both readers do.

    Where `tomllib` reads TOML 1.0.0, it must agree. A TOML 1.1.0 reader
    accepts exactly the text that is TOML 1.1.0 and not 1.0.0, with the same
    value.

    Args:
        text: The text, which lies within the four limits of the TOML 1.0.0
            step.
        code: Its outcome under lock-v1.
        found: What both readers gave.
        only_1_1: Whether the text is TOML 1.1.0 but not TOML 1.0.0.
    """
    try:
        parsed: object = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        assert code != ACCEPTED, "tomllib refuses text that both readers accept"
        assert not only_1_1 or TOMLLIB_READS_1_0
    else:
        assert code == ACCEPTED or (only_1_1 and not TOMLLIB_READS_1_0), (
            "tomllib reads it"
        )
        if code == ACCEPTED:
            assert found.value == exact(parsed)
    event(f"tomllib reads TOML {'1.0.0' if TOMLLIB_READS_1_0 else '1.1.0'}")


@given(toml_texts())
def test_toml_readers_agree(case: tuple[str, str, bool, bool]) -> None:
    """Both read TOML 1.0.0 text alike, and refuse TOML 1.1.0 alike."""
    text, code, only_1_1, referenced = case
    found = agree(lambda: read_toml(text), lambda: read_toml_1_0(text), code)
    if referenced:
        # Beyond a limit, lock-v1 decides by rule what tomllib reads.
        check_tomllib(text, code, found, only_1_1=only_1_1)


@pytest.mark.parametrize("side", ["within", "beyond"])
@pytest.mark.parametrize("kind", LIMITS)
@given(st.data(), documents())
def test_toml_limits_agree(
    kind: str, side: str, data: st.DataObject, document: str
) -> None:
    """Both accept text at each limit, and reject text beyond it."""
    within = side == "within"
    line = data.draw(limits(within=within, kind=kind))
    # The planted line goes first, so that no table of the document holds it.
    text = line + "\n" + document
    code = ACCEPTED if within else INVALID_STRUCTURE
    found = agree(lambda: read_toml(text), lambda: read_toml_1_0(text), code)
    if within:
        check_tomllib(text, code, found, only_1_1=False)

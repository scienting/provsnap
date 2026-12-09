# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Shared parts of the differential tests: provsnap against the independent verifier.

The verifier in `tests/oracle/lockv1` was written from the lock-v1
specification alone, uses the standard library only, and never imports provsnap,
as ADR 0016 sets out. A differential test computes one result through each
implementation and asserts that the two agree: on the result of an accepted
input, compared exactly, and on the error condition of a rejected one.
"Error Conditions" in the lock specification (`docs/spec/lock-v1.md`) lists the
conditions. A differential test never edits either side.

When an input breaks more than one rule, "Error Conditions" in the lock
specification lets an implementation report any condition that applies, outside
a lockfile, whose strict reading fixes the order. So every rejected input that
these tests build breaks exactly one rule: a fault planted in a valid input.
Each test also checks the condition that its fault should give, so agreement can
never come from both sides rejecting everything alike.

This module holds the two runners, the exact comparison of results, and the
strategies that more than one differential test draws from.
"""

import datetime as dt
import decimal
import math
import string
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import cast

from hypothesis import event
from hypothesis import strategies as st

from oracle.lockv1 import LockV1Error
from provsnap._core.canonical import MAX_INTEGER, JsonValue
from provsnap._core.dates import Outcome as WindowOutcome
from provsnap._core.dates import parse_window, public_interval, window_outcome
from provsnap._core.errors import ProvsnapError
from provsnap._core.values import FIRST_DAY, LAST_DAY

ACCEPTED = "accepted"
"""The code of an `Outcome` whose input was accepted."""

_EPOCH = dt.date(1970, 1, 1).toordinal()


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one implementation made of one input.

    Attributes:
        code: `ACCEPTED`, or the error condition of the rejection.
        value: The result of an accepted input in `exact` form, or `None`.
        result: The result as it was returned, which comparisons ignore.
    """

    code: str
    value: object = None
    result: object = field(default=None, compare=False, repr=False)


def product(call: Callable[[], object]) -> Outcome:
    """Run provsnap's side of a comparison.

    Args:
        call: A function of no arguments that calls provsnap.

    Returns:
        The result in `exact` form, or the `code` of the `ProvsnapError` it
        raised. An `InternalError` has the code `internal`, which no
        error condition of the lock specification shares, so a misuse never
        agrees.
    """
    try:
        result = call()
    except ProvsnapError as error:
        return Outcome(error.code)
    return Outcome(ACCEPTED, exact(result), result)


def oracle(call: Callable[[], object]) -> Outcome:
    """Run the independent verifier's side of a comparison.

    Args:
        call: A function of no arguments that calls the verifier.

    Returns:
        The result in `exact` form, or the `code` of the `LockV1Error` it
        raised.
    """
    try:
        result = call()
    except LockV1Error as error:
        return Outcome(error.code)
    return Outcome(ACCEPTED, exact(result), result)


def agree(
    product_call: Callable[[], object],
    oracle_call: Callable[[], object],
    expected: str | frozenset[str],
) -> Outcome:
    """Assert that both implementations give one outcome, the expected one.

    The outcome's code is recorded as a Hypothesis event, so that
    `--hypothesis-show-statistics` shows how often each was reached.

    Args:
        product_call: provsnap's side, as `product` takes it.
        oracle_call: the verifier's side, as `oracle` takes it.
        expected: `ACCEPTED`, or the condition that the input's one fault
            gives under lock-v1. A set allows each of its codes, for an input
            whose outcome only a decoder can tell, such as a gzip file with a
            byte flipped at random.

    Returns:
        The common outcome.
    """
    ours, theirs = product(product_call), oracle(oracle_call)
    assert ours == theirs, f"provsnap gives {ours}, the verifier {theirs}"
    allowed = {expected} if isinstance(expected, str) else expected
    assert ours.code in allowed, f"both give {ours}, and lock-v1 gives {expected}"
    event(ours.code)
    return ours


@dataclass(frozen=True, slots=True)
class _Key:
    """A member name of a dict, waiting on the stack of `exact`."""

    name: object


def exact(value: object) -> tuple[object, ...]:
    """Return a form of a value that `==` compares exactly.

    Python's `==` holds `1`, `1.0`, and `True` equal, and `0.0` and
    `-0.0`. In this form each number keeps its type, and a float is the pattern
    of its bits, so two results are equal only when they are the same value.

    The form is flat: a list or a dict is a token of its type and length,
    followed by its items, those of a dict in the order of their names.
    Neither building it nor comparing it recurses, so a value nested as deep
    as lock-v1 allows, such as a TOML value under 1,088 keys within the limits
    of "General Rules" in the lock specification, is compared within Python's
    recursion limit.

    Args:
        value: `None`, a `bool`, an `int`, a `float`, a `str`,
            `bytes`, or a `list`, `tuple`, or `dict` of those.

    Returns:
        The exact form.
    """
    tokens: list[object] = []
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, _Key):
            tokens.append(("key", type(item.name).__name__, item.name))
        elif isinstance(item, bool | int | str | bytes) or item is None:
            tokens.append((type(item).__name__, item))
        elif isinstance(item, float):
            tokens.append(("float", item.hex()))
        elif isinstance(item, list | tuple):
            tokens.append((type(item).__name__, len(item)))
            pending.extend(reversed(item))
        elif isinstance(item, dict):
            tokens.append(("dict", len(item)))
            members = sorted(item.items(), key=lambda member: repr(member[0]))
            for name, member in reversed(members):
                pending.extend((member, _Key(name)))
        else:
            tokens.append(("other", item))
    return tuple(tokens)


SPECIAL_CHARACTERS = (
    "\x00\x01\x08\t\n\x0b\x0c\r\x1f \"'/\\\x7f\x80\xa0\xe9"
    "\u00ad\u0301\u2028\u2029\ufeff\uffff\U0001f600\U0010ffff"
)
"""Characters that canonical JSON escapes, or writes as itself where a
careless writer would escape it, and characters outside the Basic
Multilingual Plane, whose keys sort in UTF-16 order ("Strings" and
"Arrays and Objects" in the lock specification)."""

SURROGATES = st.integers(0xD800, 0xDFFF).map(chr)
"""A lone surrogate, which no string may hold."""

TEXT = st.text(
    st.one_of(st.characters(codec="utf-8"), st.sampled_from(SPECIAL_CHARACTERS)),
    max_size=12,
)
"""Strings of Unicode scalar values, rich in characters that need care."""

INTEGERS = st.one_of(
    st.integers(-MAX_INTEGER, MAX_INTEGER),
    st.sampled_from((0, 1, -1, MAX_INTEGER, -MAX_INTEGER, 2**31, 2**32, 10**15)),
)
"""Integers from -(2^53 - 1) to 2^53 - 1, the domain of "Numbers" in the lock
specification, its bounds included."""

OUT_OF_DOMAIN = st.one_of(
    st.integers(MAX_INTEGER + 1, 2**64),
    st.integers(-(2**64), -MAX_INTEGER - 1),
    st.sampled_from((2**53, -(2**53), 2**64 - 1, 10**5000)),
)
"""Integers outside that domain, the first ones past each bound included."""


def float_from_bits(bits: int) -> float:
    """Read a `float64` from its 64-bit pattern.

    Args:
        bits: The IEEE 754 bit pattern, as an integer.

    Returns:
        The `float64`, which may be NaN or an infinity.
    """
    return struct.unpack(">d", bits.to_bytes(8, "big"))[0]


FLOATS = st.one_of(
    st.floats(allow_nan=False, allow_infinity=False),
    st.integers(0, 2**64 - 1).map(float_from_bits).filter(math.isfinite),
    st.sampled_from(
        (0.0, -0.0, 5e-324, 1e21, 1e-7, 1e-6, 0.1, 2.0**53, 1.7976931348623157e308)
    ),
)
"""Finite `float64` values: Hypothesis's edge cases, every bit pattern, and the
numbers at which ECMAScript's `Number::toString` changes its form."""

NOT_FINITE = st.one_of(
    st.sampled_from((math.inf, -math.inf, math.nan, -math.nan)),
    st.integers(0, 2**52 - 1).map(lambda m: float_from_bits(0x7FF0000000000001 | m)),
)
"""NaN of any payload, and both infinities, none of which is a valid float."""

DAYS = st.one_of(
    st.integers(FIRST_DAY, LAST_DAY),
    st.sampled_from((FIRST_DAY, LAST_DAY, 0, -1, 11016, 18899, 19417)),
)
"""`date32` day counts from 0001-01-01 to 9999-12-31."""


def date_string(day: int) -> str:
    """Write a day count as its date string.

    Args:
        day: Days since 1970-01-01, inside the calendar.

    Returns:
        The date as `YYYY-MM-DD`.
    """
    return dt.date.fromordinal(day + _EPOCH).isoformat()


def date_of(day: int) -> dt.date:
    """Find the date of a day count.

    Args:
        day: Days since 1970-01-01, inside the calendar.

    Returns:
        The date.
    """
    return dt.date.fromordinal(day + _EPOCH)


def day_of(date: dt.date) -> int:
    """Count the days from 1970-01-01 to a date.

    Args:
        date: The date.

    Returns:
        The day count.
    """
    return date.toordinal() - _EPOCH


PRECISIONS = ("day", "month", "year", "unknown")
"""The precisions of a public date."""


def _first_day(day: int, precision: str) -> int:
    date = date_of(day)
    if precision == "month":
        date = date.replace(day=1)
    elif precision == "year":
        date = date.replace(month=1, day=1)
    return day_of(date)


@st.composite
def public_dates(draw: st.DrawFn) -> tuple[str | None, str]:
    """Draw a valid public date and its precision.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        `_public_on`, or `None` for `unknown`, and `_public_precision`.
    """
    precision = draw(st.sampled_from(PRECISIONS))
    if precision == "unknown":
        return None, precision
    return date_string(_first_day(draw(DAYS), precision)), precision


type Answers = dict[str, dict[str, object]]
"""What upstream answered for each requested or discovered ID."""


def window_outcomes(
    answers: Answers, window: Mapping[str, str | None] | None
) -> dict[str, WindowOutcome] | None:
    """Judge each returned unit against a window, by provsnap's date functions.

    Args:
        answers: What upstream answered for each unit, with the public date
            of a returned one.
        window: The window's `since` and `before`, or `None`.

    Returns:
        The outcome of each returned unit, or `None` without a window.
    """
    if window is None:
        return None
    parsed = parse_window(window["since"], window["before"])
    return {
        unit: window_outcome(
            public_interval(answer["_public_on"], answer["_public_precision"]), parsed
        )
        for unit, answer in answers.items()
        if answer["status"] == "returned"
    }


_ID_PREFIX = st.text(string.ascii_lowercase + string.digits + "._-", max_size=6).map(
    lambda rest: "x" + rest
)
_ID_LOCAL = st.text("".join(map(chr, range(0x21, 0x7F))), min_size=1, max_size=10)

RECORD_IDS = st.builds(lambda prefix, local: f"{prefix}:{local}", _ID_PREFIX, _ID_LOCAL)
"""`_id` values of the grammar of "The `_id`" in the lock specification."""

BAD_RECORD_IDS = st.sampled_from(
    (
        "",
        "no-colon",
        ":local",
        "Upper:case",
        "a:with space",
        "a:tab\t",
        "a:new\n",
        "a:\u00e9",
        "\u00e9:a",
        "-a:b",
        "a b:c",
        "a:" + "x" * 254,
        "a:\x7f",
    )
)
"""Strings that break the `_id` grammar, by its prefix, its local part, its
characters, or its length."""

LICENSE_IDS = st.one_of(
    st.sampled_from(
        (
            "CC0-1.0",
            "CC-BY-4.0",
            "CC-BY-SA-3.0",
            "LicenseRef-NCBI-public-domain",
            "LicenseRef-provsnap-unverified",
            "LicenseRef-provsnap-conflict",
            "MIT",
            "0BSD",
            "GPL-2.0+",
        )
    ),
    st.builds(
        lambda first, rest: first + rest,
        st.sampled_from(string.ascii_letters + string.digits),
        st.text(string.ascii_letters + string.digits + ".+-", max_size=8),
    ),
)
"""License IDs of the grammar of "`licensing`" in the lock specification."""

BAD_LICENSE_IDS = st.sampled_from(
    (
        "",
        "-MIT",
        ".x",
        "CC BY",
        "CC0-1.0\n",
        "Lizenz-\u00e4",
        "a" * 129,
        "MIT;GPL",
        "(MIT)",
    )
)
"""Strings that break the license-ID grammar."""

DIGESTS = st.binary(min_size=32, max_size=32).map(lambda raw: "sha256:" + raw.hex())
"""Digest strings: `sha256:` and 64 lowercase hexadecimal digits."""

RECORD_SET_NAMES = st.from_regex(
    r"[a-z][a-z0-9_]{0,8}\.[a-z][a-z0-9_]{0,10}", fullmatch=True
)
"""Record-set names: a source ID, a dot, and a short name."""

BAD_DIGESTS = st.sampled_from(
    (
        "",
        "sha256:",
        "SHA256:" + "0" * 64,
        "sha256:" + "A" * 64,
        "sha256:" + "0" * 63,
        "sha256:" + "0" * 65,
        "0" * 64,
        " sha256:" + "0" * 64,
        "sha256:" + "0" * 64 + "\n",
        "sha512:" + "0" * 64,
    )
)
"""Strings that break the digest-string pattern."""


def spell_float(draw: st.DrawFn, value: float) -> str:
    """Spell a finite float as decimal text that converts back to it exactly.

    Args:
        draw: Hypothesis's draw function.
        value: The float.

    Returns:
        One of four spellings, each in the decimal grammar of
        "Schema-Declared Typing" in the lock specification:
        the shortest, 17 significant digits, the exact decimal expansion, or
        the exact value with an exponent.
    """
    exact = decimal.Decimal(value)
    return draw(
        st.sampled_from(
            (repr(value), f"{value:.17e}", f"{exact:f}", f"{exact:e}".upper())
        )
    )


PUBCHEM_HEADINGS = (
    "Toxicity",
    "Toxicity (Complete)",
    "toxicity",
    "Toxicity(Complete)",
    "Solubility",
    "LogP (Complete)",
    "Use ",
    "\u00e9tude",
    "\U0001f600 Hazards",
    "\uff21 Hazards",
)
"""Headings of a `pubchem` selection, as "Options of the Built-in Sources" in the
lock specification compares them. A plain heading stands beside its complete
variant, and a variant beside no plain heading. Near misses of both, a trailing
space, and characters whose UTF-8 and UTF-16 orders differ come too."""

HEADING_TYPES = ("Compound", "Substance")
"""Heading types in PubChem's list of headings. A selection knows `Compound`
alone, so `Substance` stands for a heading of another type."""


def utf8_sorted(items: object) -> list[str]:
    """Deduplicate strings and sort them in the byte order of their UTF-8 form.

    Args:
        items: An iterable of strings.

    Returns:
        The sorted strings, each once.
    """
    return sorted(set(cast("list[str]", items)), key=str.encode)


SOURCE_TABLE = (
    {"dsn": "DrugBank", "name": "DrugBank"},
    {"dsn": "HSDB", "name": "Hazardous Substances Data Bank (HSDB)"},
    {"dsn": "drugbank", "name": "drugbank lab"},
    {"dsn": "\u00e9-lab", "name": "\u00e9 Lab"},
    {"dsn": "emoji", "name": "\U0001f600 Source"},
    {"dsn": "fullwidth", "name": "\uff21 Source"},
    {"dsn": "ChEMBL", "name": "ChEMBL"},
    {"dsn": "NCGC", "name": "NIH Chemical Genomics Center"},
    {"dsn": "shared-a", "name": "Shared Name"},
    {"dsn": "shared-b", "name": "Shared Name"},
    {"dsn": "Crossed", "name": "Crossed Display"},
    {"dsn": "other", "name": "Crossed"},
    {"dsn": "anonymous", "name": ""},
    {"dsn": "unnamed", "name": ""},
)
"""A synthetic PubChem source table: each source's DSN and display name.

Some sources have one name twice, and two have an empty display name, which
names no source. Two share a
display name, and the DSN of one is the display name of a third, so those names
names no single source ("Options of the Built-in Sources" in the lock
specification)."""

DSNS = tuple(utf8_sorted(row["dsn"] for row in SOURCE_TABLE))
"""The DSNs of the source table, which a `pubchem` source filter holds."""

SOURCE_NAMES = (
    *(row["name"] for row in SOURCE_TABLE),
    *DSNS,
    "Nobody",
    "drugbank lab ",
)
"""Names of sources: display names, DSNs, names that the table lacks, and near
misses. A recipe may write a source by any of them, and an annotation carries
one as its `SourceName`."""

ANNOTATION_LABELS = ("CC-BY-4.0", "CC0-1.0", "LicenseRef-NCBI-public-domain")
"""The license IDs that the run's registry assigns to `pubchem.annotations`."""

OTHER_LICENSES = ("MIT", "CC-BY-SA-3.0")
"""License IDs that no rule of the run's registry assigns to an annotation."""

NO_DSN = (None, "")
"""What upstream serves for an assay whose description gives no DSN."""

PINS = (1, 2, 3, MAX_INTEGER)
"""Versions and revisions of an assay that a lock can hold."""

BAD_PINS = (0, -1, MAX_INTEGER + 1, None)
"""Versions and revisions that a lock cannot hold, and none at all."""

CID_POOL = ("1000", "10", "2244", "3672", "150000000", "9007199254740991")
"""Compound IDs in canonical form, in an order that is not byte order."""

AID_POOL = ("1000", "52", "485290", "66438", "2222", "9007199254740991")
"""Assay IDs in canonical form. `1000` is an assay and a compound: two IDs of
two kinds that no rule compares."""

LINKED_POOL = (*CID_POOL[:3], "7", "8000000")
"""Compounds that annotations link: some are also named, and some are not."""

ANNOTATION_SETS = ("annotation_compound_links", "annotations")
"""The two record sets that the annotation parts of a `pubchem` selection feed."""

BIOACTIVITY_SETS = (
    "bioactivities",
    "bioactivity_compound_links",
    "bioactivity_summaries",
    "bioactivity_target_links",
)
"""The four record sets that the bioactivity part of a `pubchem` selection feeds."""


@st.composite
def source_filters(
    draw: st.DrawFn, values: tuple[str, ...] = DSNS
) -> dict[str, list[str] | None]:
    """Draw a source filter, as a lock holds it.

    Args:
        draw: Hypothesis's draw function.
        values: The values that its list draws from.

    Returns:
        `exclude` and `include`, at most one of them a sorted list of values.
    """
    kind = draw(st.sampled_from((None, "exclude", "include")))
    chosen = draw(st.lists(st.sampled_from(values), min_size=1, max_size=3))
    return {
        member: utf8_sorted(chosen) if member == kind else None
        for member in ("exclude", "include")
    }


@st.composite
def heading_entries(
    draw: st.DrawFn, *, min_size: int = 0, max_size: int = 3
) -> list[dict[str, object]]:
    """Draw a list of heading entries, as a lock holds them.

    Args:
        draw: Hypothesis's draw function.
        min_size: The fewest entries.
        max_size: The most entries.

    Returns:
        Entries of distinct headings, each of the heading type `Compound`, with
        a source filter of DSNs or none, and with labels or none. They are
        sorted by heading as bytes.
    """
    headings = draw(
        st.lists(
            st.sampled_from(PUBCHEM_HEADINGS),
            min_size=min_size,
            max_size=max_size,
            unique=True,
        )
    )
    entries: list[dict[str, object]] = []
    for heading in headings:
        labels = draw(
            st.none()
            | st.lists(st.sampled_from(ANNOTATION_LABELS), min_size=1, max_size=2)
        )
        entries.append(
            {
                "heading": heading,
                "heading_type": "Compound",
                "sources": draw(source_filters()),
                "labels": None if labels is None else utf8_sorted(labels),
            }
        )
    return sorted(entries, key=lambda entry: str(entry["heading"]).encode())


PUBCHEM_STATUSES = ("returned", "returned", "removed", "not_found", "omitted")
"""What upstream can answer for a compound or an assay of a `pubchem` selection.
PubChem has no releases, so no ID entered it after a pin."""


@st.composite
def compound_answers(draw: st.DrawFn) -> Answers:
    """Draw what upstream answered for every compound that a selection may ask about.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        Each compound's status, with the public date of a returned one.
    """
    answers: Answers = {}
    for unit in utf8_sorted([*CID_POOL, *LINKED_POOL]):
        status = draw(st.sampled_from(PUBCHEM_STATUSES))
        answer: dict[str, object] = {"status": status}
        if status == "returned":
            public_on, precision = draw(public_dates())
            answer |= {"_public_on": public_on, "_public_precision": precision}
        answers[unit] = answer
    return answers


@st.composite
def assay_answers(draw: st.DrawFn, *, pinnable: bool = True) -> Answers:
    """Draw what upstream answered for every assay that a selection may request.

    Args:
        draw: Hypothesis's draw function.
        pinnable: Whether every returned assay has a version and a revision
            that a lock can hold. If not, some are out of range, or absent.

    Returns:
        Each assay's status. A returned assay has a version, a revision, and
        a DSN, or none: null or the empty string.
    """
    pins = st.sampled_from(PINS)
    if not pinnable:
        pins = st.sampled_from((*PINS, *PINS, *BAD_PINS))
    answers: Answers = {}
    for aid in AID_POOL:
        status = draw(st.sampled_from(PUBCHEM_STATUSES))
        answer: dict[str, object] = {"status": status}
        if status == "returned":
            answer |= {
                "dsn": draw(st.sampled_from((*DSNS, *NO_DSN))),
                "version": draw(pins),
                "revision": draw(pins),
            }
        answers[aid] = answer
    return answers


JSON_SPACE = st.text(" \t\n\r", max_size=2)
"""JSON whitespace (RFC 8259 section 2)."""

LINE_SPACE = st.text(" \t\r", max_size=2)
"""JSON whitespace other than a newline, for a line of the record carrier."""

_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "/": "\\/",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def write_json(  # noqa: PLR0911 - one return for each kind of JSON value
    draw: st.DrawFn, value: JsonValue, space: st.SearchStrategy[str] = JSON_SPACE
) -> str:
    """Write a JSON value as JSON text in a random layout.

    Whitespace, member order, string escapes, and the spelling of each
    number vary; every number reads back as the same `float64`.

    Args:
        draw: Hypothesis's draw function.
        value: The value. A string may hold a lone surrogate, which is
            written as an escape.
        space: The whitespace to put around values and members.

    Returns:
        The JSON text.
    """
    before = draw(space)
    if value is None:
        return before + "null"
    if isinstance(value, bool):
        return before + ("true" if value else "false")
    if isinstance(value, int):
        spellings = (str(value), f"{value}.0", f"{value}e0", f"{value}E+00")
        return before + draw(st.sampled_from(spellings))
    if isinstance(value, float):
        return before + spell_float(draw, value)
    if isinstance(value, str):
        return before + write_string(draw, value)
    if isinstance(value, list):
        items = [write_json(draw, item, space) for item in value]
        return before + "[" + ",".join(items) + draw(space) + "]"
    members = [
        draw(space)
        + write_string(draw, key)
        + ":"
        + write_json(draw, value[key], space)
        for key in draw(st.permutations(list(value)))
    ]
    return before + "{" + ",".join(members) + draw(space) + "}"


def write_string(draw: st.DrawFn, text: str) -> str:
    """Write a string as a JSON string, escaping characters at random.

    Args:
        draw: Hypothesis's draw function.
        text: The string.

    Returns:
        The JSON string, quotes included.
    """
    out = []
    for char in text:
        code = ord(char)
        must = char in '"\\' or code < 0x20 or 0xD800 <= code <= 0xDFFF
        if not must and draw(st.integers(0, 3)):
            out.append(char)
        elif code > 0xFFFF:
            high, low = divmod(code - 0x10000, 0x400)
            out.append(f"\\u{0xD800 + high:04x}\\u{0xDC00 + low:04X}")
        elif char in _SHORT_ESCAPES and draw(st.booleans()):
            out.append(_SHORT_ESCAPES[char])
        else:
            out.append(draw(st.sampled_from((f"\\u{code:04x}", f"\\u{code:04X}"))))
    return '"' + "".join(out) + '"'

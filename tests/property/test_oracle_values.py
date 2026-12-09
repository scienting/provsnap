# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on canonical JSON and the value mapping.

Covers "Text and Unicode", "Canonical JSON", "The Mapping",
"Schema-Declared Typing", and "Source-Text Columns and Computed Values" in the
lock specification (`docs/spec/lock-v1.md`). They cover canonical JSON of any
JSON value, the mapping of a typed value, the conversion of a source value to its
declared type, and the canonical text of a nested payload. Each test draws a
valid input, or a valid input with one fault planted in it, and asserts that
both implementations accept it with the same result, or reject it with the
condition that the fault gives.
"""

from typing import cast

import pytest
from exact_errors import untyped
from hypothesis import given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    DAYS,
    FLOATS,
    INTEGERS,
    NOT_FINITE,
    OUT_OF_DOMAIN,
    SURROGATES,
    TEXT,
    agree,
    date_string,
    spell_float,
    write_json,
)

from oracle.lockv1 import Number, convert, jcs, map_value
from oracle.lockv1 import payload_from_body as oracle_payload_from_body
from oracle.lockv1 import payload_text as oracle_payload_text
from provsnap._core.canonical import MAX_INTEGER, JsonValue, canonical_json
from provsnap._core.json_text import payload_from_body, payload_text
from provsnap._core.values import (
    FIRST_DAY,
    LAST_DAY,
    LIST_ITEM_TYPES,
    SCALAR_TYPES,
    canonical_value,
    convert_source_value,
)

TYPE_MISMATCH = "canonical.type_mismatch"
NULL_NOT_ALLOWED = "canonical.null_not_allowed"
INTEGER_OUT_OF_DOMAIN = "canonical.integer_out_of_domain"
FLOAT_NOT_FINITE = "canonical.float_not_finite"
INVALID_UNICODE = "canonical.invalid_unicode"
DATE_OUT_OF_RANGE = "canonical.date_out_of_range"
NESTING_TOO_DEEP = "canonical.nesting_too_deep"
DUPLICATE_KEY = "canonical.duplicate_key"
DATE_INVALID = "date.invalid"

TYPE_NAMES = (*SCALAR_TYPES, *LIST_ITEM_TYPES)

type Fault = tuple[st.SearchStrategy[object], str]
"""A strategy for a bad value, and the condition that it gives."""


@st.composite
def _surrogate_text(draw: st.DrawFn) -> str:
    text = draw(TEXT)
    at = draw(st.integers(0, len(text)))
    return text[:at] + draw(SURROGATES) + text[at:]


SURROGATE_TEXT = _surrogate_text()
"""A string that holds one lone surrogate."""


def _in_list(items: list[object], bad: object) -> list[object]:
    return [*items, bad]


JSON_VALUES = cast(
    "st.SearchStrategy[JsonValue]",
    st.recursive(
        st.none() | st.booleans() | INTEGERS | FLOATS | TEXT,
        lambda children: (
            st.lists(children, max_size=4) | st.dictionaries(TEXT, children, max_size=4)
        ),
        max_leaves=24,
    ),
)
"""JSON values of every kind, each number in its domain, nested well inside 32."""

JSON_FAULTS: tuple[Fault, ...] = (
    (NOT_FINITE, FLOAT_NOT_FINITE),
    (OUT_OF_DOMAIN, INTEGER_OUT_OF_DOMAIN),
    (SURROGATE_TEXT, INVALID_UNICODE),
    (SURROGATE_TEXT.map(lambda key: {key: None}), INVALID_UNICODE),
    (st.sampled_from(({1: None}, {None: 1}, {(): 1})), TYPE_MISMATCH),
    (st.sampled_from((b"bytes", {1, 2}, 1j, frozenset())), TYPE_MISMATCH),
)
"""A bad leaf for a JSON value, and its condition."""


def _plant(draw: st.DrawFn, value: JsonValue, leaf: object) -> object:
    # The value with the leaf put in at a random depth: inside an array or an
    # object of the value, or in an array around it.
    if isinstance(value, list) and value and draw(st.booleans()):
        at = draw(st.integers(0, len(value) - 1))
        return [*value[:at], _plant(draw, value[at], leaf), *value[at + 1 :]]
    if isinstance(value, dict) and value and draw(st.booleans()):
        key = draw(st.sampled_from(sorted(value)))
        return {**value, key: _plant(draw, value[key], leaf)}
    if isinstance(value, list):
        at = draw(st.integers(0, len(value)))
        return [*value[:at], leaf, *value[at:]]
    if isinstance(value, dict):
        return {**value, "\U0001f600planted": leaf}
    return [value, leaf] if draw(st.booleans()) else [leaf, value]


@given(JSON_VALUES)
def test_canonical_json_agrees(value: JsonValue) -> None:
    """Both write every JSON value as the same canonical bytes."""
    agree(lambda: canonical_json(value), lambda: jcs(value), ACCEPTED)


@st.composite
def faulty_json(draw: st.DrawFn) -> tuple[object, str]:
    """Draw a JSON value with one bad leaf planted in it.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The value, and the condition that its bad leaf gives.
    """
    leaves, code = draw(st.sampled_from(JSON_FAULTS))
    return _plant(draw, draw(JSON_VALUES), draw(leaves)), code


@given(faulty_json())
def test_canonical_json_rejects_alike(case: tuple[object, str]) -> None:
    """A value with one bad leaf has one condition, in both."""
    planted, code = case
    agree(lambda: canonical_json(untyped(planted)), lambda: jcs(planted), code)


TYPED_SCALARS: dict[str, st.SearchStrategy[object]] = {
    "bool": st.booleans(),
    "int": INTEGERS,
    "float64": FLOATS,
    "string": TEXT,
    "date32": DAYS,
}
"""A valid typed value of each scalar type. A `date32` is its day count."""

TYPED_FAULTS: dict[str, tuple[Fault, ...]] = {
    "bool": ((st.sampled_from((0, 1, 1.0, "true", [True])), TYPE_MISMATCH),),
    "int": (
        (st.sampled_from((5.0, 1.5, "5", True, False, [1])), TYPE_MISMATCH),
        (OUT_OF_DOMAIN, INTEGER_OUT_OF_DOMAIN),
    ),
    "float64": (
        (st.sampled_from((5, 0, "1.5", True, [1.0])), TYPE_MISMATCH),
        (NOT_FINITE, FLOAT_NOT_FINITE),
    ),
    "string": (
        (st.sampled_from((5, 1.5, True, b"x", ["a"])), TYPE_MISMATCH),
        (SURROGATE_TEXT, INVALID_UNICODE),
    ),
    "date32": (
        (st.sampled_from(("2021-01-01", 18899.0, True, [1])), TYPE_MISMATCH),
        (
            st.integers(max_value=FIRST_DAY - 1) | st.integers(min_value=LAST_DAY + 1),
            DATE_OUT_OF_RANGE,
        ),
    ),
}
"""A bad typed value of each scalar type, and its condition."""


def _list_faults(
    scalar: st.SearchStrategy[object], faults: tuple[Fault, ...]
) -> tuple[Fault, ...]:
    # The faults of a list type are a value that is not a list and a list with
    # one bad element, which may be null.
    return (
        (scalar, TYPE_MISMATCH),
        (st.tuples(scalar), TYPE_MISMATCH),
        *(
            (st.builds(_in_list, st.lists(scalar, max_size=3), bad), code)
            for bad, code in (*faults, (st.none(), NULL_NOT_ALLOWED))
        ),
    )


@st.composite
def typed_values(draw: st.DrawFn, type_name: str) -> tuple[bool, object, str]:
    """Draw a typed value of a declared type, perhaps with one fault.

    Args:
        draw: Hypothesis's draw function.
        type_name: The declared type.

    Returns:
        Whether the column is nullable, the value, and the condition that its
        fault gives, or `ACCEPTED`.
    """
    nullable = draw(st.booleans())
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is None:
        valid = TYPED_SCALARS[type_name]
        faults = TYPED_FAULTS[type_name]
    else:
        valid = st.lists(TYPED_SCALARS[item_type], max_size=5)
        faults = _list_faults(TYPED_SCALARS[item_type], TYPED_FAULTS[item_type])
    if nullable:
        valid = st.none() | valid
    else:
        faults = (*faults, (st.none(), NULL_NOT_ALLOWED))
    if draw(st.booleans()):
        return nullable, draw(valid), ACCEPTED
    bad, code = draw(st.sampled_from(faults))
    return nullable, draw(bad), code


# Each type gets examples of its own, so that the gate reaches every fault of
# every type.
@pytest.mark.parametrize("type_name", TYPE_NAMES)
@given(data=st.data())
def test_the_value_mapping_agrees(type_name: str, data: st.DataObject) -> None:
    """Both map a typed value to one JSON value, or reject it alike."""
    nullable, value, code = data.draw(typed_values(type_name))
    agree(
        lambda: canonical_value(type_name, value, nullable=nullable),
        lambda: map_value(type_name, value, nullable=nullable),
        code,
    )


@st.composite
def decimal_texts(draw: st.DrawFn) -> str:
    """Draw decimal text: a spelling of a float, or text built from the grammar.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        Text that matches the decimal grammar of "Schema-Declared Typing" in
        the lock specification and names a finite value.
    """
    if draw(st.booleans()):
        return spell_float(draw, draw(FLOATS))
    sign = draw(st.sampled_from(("", "-")))
    whole = draw(st.from_regex(r"0|[1-9][0-9]{0,30}", fullmatch=True))
    fraction = draw(st.from_regex(r"(\.[0-9]{1,30})?", fullmatch=True))
    exponent = draw(st.from_regex(r"([eE][+-]?[0-9]{1,2})?", fullmatch=True))
    return sign + whole + fraction + exponent


SOURCE_SCALARS: dict[str, st.SearchStrategy[object]] = {
    "bool": st.booleans(),
    "int": INTEGERS | INTEGERS.map(lambda value: Number(str(value))),
    "float64": (
        FLOATS
        | INTEGERS
        | st.integers(-(10**300), 10**300)
        | decimal_texts().map(Number)
    ),
    "string": TEXT,
    "date32": DAYS.map(date_string),
}
"""A valid source value of each scalar type, in the verifier's form, where
number text is a `Number`; provsnap takes it as a `str`. A `date32` is a
date string. A binary day count is not a source form of a `date32`, though
the verifier's `convert` takes one as a typed value, so it is left out."""

NOT_INTEGER_TEXT = (
    "0042",
    "-0",
    "5.0",
    "1e3",
    "+5",
    " 5",
    "5 ",
    "",
    "\u0663",
    "0x10",
    "1_000",
)
NOT_DECIMAL_TEXT = (
    "NaN",
    "Infinity",
    ".5",
    "+1.5",
    "1.",
    "0x1p3",
    "1e",
    "\u0661",
    "1_000",
    " 1",
    "01",
)
BAD_DATES = (
    "2021-02-30",
    "2021-9-29",
    "2021-09-29T00:00:00Z",
    "0000-01-01",
    "10000-01-01",
    " 2021-01-01",
    "\uff12\uff10\uff12\uff11-01-01",
    "2021-13-01",
    "",
)

SOURCE_FAULTS: dict[str, tuple[Fault, ...]] = {
    "bool": ((st.sampled_from((0, 1, 1.0, "true", Number("1"))), TYPE_MISMATCH),),
    "int": (
        (st.sampled_from(NOT_INTEGER_TEXT).map(Number), TYPE_MISMATCH),
        (st.sampled_from((5.0, 1.5, True)), TYPE_MISMATCH),
        (OUT_OF_DOMAIN, INTEGER_OUT_OF_DOMAIN),
        (
            st.integers(MAX_INTEGER + 1, 10**30).map(lambda value: Number(str(value))),
            INTEGER_OUT_OF_DOMAIN,
        ),
        (
            st.integers(MAX_INTEGER + 1, 10**30).map(lambda value: Number(f"-{value}")),
            INTEGER_OUT_OF_DOMAIN,
        ),
        (
            st.sampled_from(("9" * 5000, "-" + "1" * 4400)).map(Number),
            INTEGER_OUT_OF_DOMAIN,
        ),
    ),
    "float64": (
        (st.sampled_from(NOT_DECIMAL_TEXT).map(Number), TYPE_MISMATCH),
        (st.booleans(), TYPE_MISMATCH),
        (st.sampled_from(("1e400", "-1e309", "9" * 400)).map(Number), FLOAT_NOT_FINITE),
        (st.sampled_from((10**400, -(10**309))), FLOAT_NOT_FINITE),
        (NOT_FINITE, FLOAT_NOT_FINITE),
    ),
    "string": (
        (st.sampled_from((5, 1.5, True)), TYPE_MISMATCH),
        (SURROGATE_TEXT, INVALID_UNICODE),
    ),
    "date32": (
        (st.sampled_from(BAD_DATES), DATE_INVALID),
        (st.sampled_from((18899.0, True)), TYPE_MISMATCH),
    ),
}
"""A bad source value of each scalar type, and its condition.

Provsnap's conversion takes number text as a `str`, so it cannot tell it
from a string that the source wrote; its record carrier makes that
distinction (`test_oracle_records`). Every fault here is one that both
readings reject alike."""


@st.composite
def source_values(draw: st.DrawFn, type_name: str) -> tuple[object, str]:
    """Draw a source value for a declared type, perhaps with one fault.

    Args:
        draw: Hypothesis's draw function.
        type_name: The declared type.

    Returns:
        The value in the verifier's form, and the condition that its fault
        gives, or `ACCEPTED`.
    """
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is None:
        valid = st.none() | SOURCE_SCALARS[type_name]
        faults = SOURCE_FAULTS[type_name]
    else:
        valid = st.none() | st.lists(SOURCE_SCALARS[item_type], max_size=5)
        faults = _list_faults(SOURCE_SCALARS[item_type], SOURCE_FAULTS[item_type])
    if draw(st.booleans()):
        return draw(valid), ACCEPTED
    bad, code = draw(st.sampled_from(faults))
    return draw(bad), code


def as_product_source(value: object) -> object:
    """Write a source value in provsnap's form: number text as a `str`.

    Args:
        value: The value in the verifier's form.

    Returns:
        The same value, with each `Number` as its text.
    """
    if isinstance(value, Number):
        return value.text
    if isinstance(value, list):
        return [as_product_source(item) for item in value]
    return value


@pytest.mark.parametrize("type_name", TYPE_NAMES)
@given(data=st.data())
def test_source_conversion_agrees(type_name: str, data: st.DataObject) -> None:
    """Both convert a source value to one typed value, or reject it alike."""
    value, code = data.draw(source_values(type_name))
    source = as_product_source(value)
    agree(
        lambda: canonical_value(
            type_name, convert_source_value(type_name, source), nullable=True
        ),
        lambda: map_value(type_name, convert(type_name, value), nullable=True),
        code,
    )


@st.composite
def payloads(draw: st.DrawFn) -> tuple[str, str]:  # noqa: PLR0911 - a return per fault
    """Draw the JSON text of a nested payload, perhaps with one fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The text, and the condition that its fault gives, or `ACCEPTED`.
    """
    value = draw(JSON_VALUES)
    text = write_json(draw, value)
    fault = draw(st.integers(0, 11))
    if fault == 0:
        # An object with a key twice, the second time with an escaped letter.
        key = draw(st.from_regex(r"[a-z]{1,4}", fullmatch=True))
        twice = (
            f'{{"{key}":{text},"\\u{ord(key[0]):04x}{key[1:]}":'
            f"{write_json(draw, draw(JSON_VALUES))}}}"
        )
        return f"[{twice},{write_json(draw, value)}]", DUPLICATE_KEY
    if fault == 1:
        token = draw(st.sampled_from(("NaN", "Infinity", "-Infinity")))
        return f"[{text},{token}]", TYPE_MISMATCH
    if fault == 2:
        token = draw(st.sampled_from(("1e400", "-1e309", "9" * 400, "1" * 5000)))
        return f"[{token},{text}]", FLOAT_NOT_FINITE
    if fault == 3:
        broken = (text + " x", text + ",", "", "\ufeff" + text, "[" + text, "'a'")
        return draw(st.sampled_from(broken)), TYPE_MISMATCH
    if fault == 4:
        return f"[{write_json(draw, draw(SURROGATE_TEXT))},{text}]", INVALID_UNICODE
    if fault == 5:
        depth = draw(st.integers(33, 40))
        inner = write_json(draw, draw(st.none() | INTEGERS | TEXT))
        return "[" * depth + inner + "]" * depth, NESTING_TOO_DEEP
    if fault == 6:
        depth = draw(st.integers(1, 32))
        inner = write_json(draw, draw(st.none() | INTEGERS | TEXT))
        return "[" * depth + inner + "]" * depth, ACCEPTED
    return text, ACCEPTED


@given(payloads())
def test_payload_text_agrees(case: tuple[str, str]) -> None:
    """Both give a nested payload one canonical text, or reject it alike."""
    text, code = case
    agree(lambda: payload_text(text), lambda: oracle_payload_text(text), code)


@given(st.data(), payloads())
def test_payload_from_a_body_agrees(data: st.DataObject, case: tuple[str, str]) -> None:
    """A body is a whole text input: no byte-order mark, and only UTF-8."""
    text, code = case
    body = text.encode()
    if body.startswith(b"\xef\xbb\xbf"):
        # `U+FEFF` at the start of a whole body is a byte-order mark.
        code = INVALID_UNICODE
    elif code == ACCEPTED and data.draw(st.booleans()):
        if data.draw(st.booleans()):
            body = b"\xef\xbb\xbf" + body
        else:
            at = data.draw(st.integers(0, len(body)))
            bad = data.draw(
                st.sampled_from((b"\xff", b"\xc0\xaf", b"\xed\xa0\x80", b"\xe2\x82"))
            )
            body = body[:at] + bad + body[at:]
        code = INVALID_UNICODE
    agree(
        lambda: payload_from_body(body),
        lambda: oracle_payload_from_body(body),
        code,
    )

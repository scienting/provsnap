# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of canonical JSON, the value mapping, and source conversion.

Covers "Canonical JSON", "The Mapping", and "Schema-Declared Typing" in the lock
specification (`docs/spec/lock-v1.md`), and ADR 0018.
"""

import json
import math

from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.canonical import MAX_INTEGER, JsonValue, canonical_json
from provsnap._core.errors import FloatNotFiniteError, TypeMismatchError
from provsnap._core.json_text import payload_text
from provsnap._core.values import (
    canonical_value,
    float64_from_decimal_text,
    float64_from_integer,
)

INTEGERS = st.integers(-MAX_INTEGER, MAX_INTEGER)
FLOATS = st.floats(allow_nan=False, allow_infinity=False)
SCALARS = st.none() | st.booleans() | INTEGERS | FLOATS | st.text()
JSON_VALUES = st.recursive(
    SCALARS,
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=20,
)
NOT_JSON = st.one_of(
    st.tuples(INTEGERS),
    st.sets(INTEGERS, max_size=3),
    st.frozensets(INTEGERS, max_size=3),
    st.binary(),
    st.complex_numbers(),
    st.builds(bytearray, st.binary()),
    st.builds(object),
)


def _reordered(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {key: _reordered(value[key]) for key in reversed(list(value))}
    if isinstance(value, list):
        return [_reordered(item) for item in value]
    return value


@given(JSON_VALUES)
def test_member_order_never_changes_the_bytes(value: JsonValue) -> None:
    """Canonical JSON sorts members, so insertion order does not matter."""
    assert canonical_json(_reordered(value)) == canonical_json(value)


@given(JSON_VALUES)
def test_canonical_json_is_json_that_reads_back_as_the_value(value: JsonValue) -> None:
    """The bytes are JSON whose numbers, read as `float64`, give the value."""
    text = canonical_json(value).decode()
    assert json.loads(text, parse_int=float) == value
    assert payload_text(text) == text


@given(INTEGERS)
def test_an_integer_and_the_equal_float_give_one_form(value: int) -> None:
    """Inside the domain, every integer is a `float64` too, with the same bytes."""
    assert canonical_json(value) == canonical_json(float(value))
    as_int = canonical_value("int", value, nullable=False)
    as_float = canonical_value("float64", float(value), nullable=False)
    assert canonical_json(as_int) == canonical_json(as_float)


@given(st.integers(-(10**320), 10**320))
def test_an_integer_and_its_decimal_text_convert_alike(value: int) -> None:
    """An integer and its decimal text give one nearest `float64`, or both fail."""
    try:
        expected = float64_from_integer(value)
    except FloatNotFiniteError:
        expected = None
    try:
        from_text = float64_from_decimal_text(str(value))
    except FloatNotFiniteError:
        from_text = None
    assert from_text == expected


@given(FLOATS)
def test_a_float_reads_back_from_its_canonical_text(value: float) -> None:
    """The shortest form names the same `float64`."""
    text = canonical_json(value).decode()
    assert float64_from_decimal_text(text) == value
    assert math.copysign(1.0, float(text)) == math.copysign(1.0, value) or value == 0


@given(NOT_JSON)
def test_a_value_outside_json_is_always_a_mismatch(value: object) -> None:
    """No other Python type is converted, alone or inside a container."""
    for wrapped in (value, [value], {"a": value}):
        try:
            canonical_json(wrapped)  # ty: ignore[invalid-argument-type]
        except TypeMismatchError:
            continue
        raise AssertionError(wrapped)


@given(
    st.sampled_from(["bool", "int", "float64", "string", "date32"]),
    st.one_of(st.binary(), st.tuples(INTEGERS), st.complex_numbers()),
)
def test_a_typed_value_of_another_form_is_a_mismatch(
    type_name: str, value: object
) -> None:
    """The declared type rejects every Python type that does not carry it."""
    try:
        canonical_value(type_name, value, nullable=True)
    except TypeMismatchError:
        return
    raise AssertionError(value)

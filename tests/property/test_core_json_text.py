# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of the nesting check of JSON text.

Covers "Nesting Limit" in the lock specification (`docs/spec/lock-v1.md`).
"""

import json

from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.canonical import MAX_NESTING, JsonValue
from provsnap._core.errors import NestingTooDeepError
from provsnap._core.json_text import check_text_depth

# Strings rich in the characters that a scan for brackets can mistake.
TEXT = st.text(
    st.sampled_from('"\\[]{}/a') | st.characters(exclude_categories=["Cs"]),
    max_size=8,
)
SCALARS = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | TEXT
VALUES = st.recursive(
    SCALARS,
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(TEXT, children, max_size=3)
    ),
    max_leaves=12,
)
INDENTS = st.sampled_from([None, 0, 2])
# How far past the limit the wrapped text nests: mostly at the limit itself,
# and sometimes anywhere from no wrapping to well past it.
OFFSETS = st.integers(-2, 2) | st.integers(-MAX_NESTING, 8)
# Whether each extra level is an array (True) or an object (False).
KINDS = st.lists(st.booleans(), min_size=MAX_NESTING + 8, max_size=MAX_NESTING + 8)


def _depth(value: JsonValue) -> int:
    # The reference: arrays and objects nested, as the parsed value holds them.
    if isinstance(value, list):
        return 1 + max(map(_depth, value), default=0)
    if isinstance(value, dict):
        return 1 + max(map(_depth, value.values()), default=0)
    return 0


def _wrapped(text: str, wrappers: list[bool]) -> str:
    for array in wrappers:
        text = f"[{text}]" if array else f'{{"k": {text}}}'
    return text


@given(VALUES, st.booleans(), INDENTS, OFFSETS, KINDS)
def test_the_scan_agrees_with_the_parsed_depth(
    value: JsonValue,
    ensure_ascii: bool,  # noqa: FBT001 - a drawn layout option
    indent: int | None,
    offset: int,
    kinds: list[bool],
) -> None:
    """The text is refused exactly when the value it reads as nests past 32."""
    levels = max(0, MAX_NESTING + offset - _depth(value))
    layout = json.dumps(value, ensure_ascii=ensure_ascii, indent=indent)
    text = _wrapped(layout, kinds[:levels])
    depth = _depth(json.loads(text))
    try:
        check_text_depth(text)
    except NestingTooDeepError:
        refused = True
    else:
        refused = False
    assert refused is (depth > MAX_NESTING)

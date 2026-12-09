# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Read the lock-v1 known-answer vectors, for the tests of the pure core.

The vectors live in `docs/spec/lock-v1-vectors.json`. Their inputs are
language-neutral: a `float64` as the hex of its bits, an integer as decimal
text, a string as its code points, and a record in the JSON carrier of
"The Record Carrier" in the lock specification (`docs/spec/lock-v1.md`). This
module turns those inputs into the typed values that provsnap's functions take,
and wraps each vector so that a test can show it examined every member the
vector has.
"""

import copy
import json
import struct
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from provsnap._core.canonical import JsonValue, licensing_id, snapshot_id
from provsnap._core.errors import TypeMismatchError
from provsnap._core.values import LIST_ITEM_TYPES, convert_source_value

VECTORS_FILE = (
    Path(__file__).resolve().parents[1] / "docs" / "spec" / "lock-v1-vectors.json"
)
"""The vector file, in the repository."""

INFORMATIVE = frozenset(
    {"id", "section", "description", "detail", "hand_check", "canonical_bytes_are"}
)
"""The members of a vector that state nothing a test can check."""


def load_vectors() -> list[dict[str, Any]]:
    """Load every vector of the file.

    Returns:
        The vectors, in the file's order.
    """
    document = json.loads(VECTORS_FILE.read_text(encoding="ascii"))
    return document["vectors"]


class Vector:
    """One vector, which records the members a test reads.

    A test reads each member through this wrapper, then checks `unread`, so
    that a vector with a member that no test looked at fails.
    """

    def __init__(self, data: Mapping[str, Any]) -> None:
        """Wrap a vector.

        Args:
            data: The vector, as the file holds it.
        """
        self._data = data
        self._input: Mapping[str, Any] = data["input"]
        self._read = {"input"}
        self._read_input: set[str] = set()

    @property
    def id(self) -> str:
        """The vector's `id`."""
        return str(self._data["id"])

    def __getitem__(self, key: str) -> Any:  # noqa: ANN401 - vector members are any JSON value
        """Read a member of the vector.

        Args:
            key: The member's name.

        Returns:
            Its value.
        """
        self._read.add(key)
        return self._data[key]

    def has(self, key: str) -> bool:
        """Tell whether the vector has a member, without reading it.

        Args:
            key: The member's name.

        Returns:
            Whether it is present.
        """
        return key in self._data

    def input(self, key: str) -> Any:  # noqa: ANN401 - inputs are any JSON value
        """Read a member of the vector's input.

        Args:
            key: The member's name.

        Returns:
            Its value.
        """
        self._read_input.add(key)
        return self._input[key]

    def has_input(self, key: str) -> bool:
        """Tell whether the input has a member, without reading it.

        Args:
            key: The member's name.

        Returns:
            Whether it is present.
        """
        return key in self._input

    def unread(self) -> list[str]:
        """List the members that no test has read and that state something.

        Returns:
            The names, with `input.` before those of the input.
        """
        top = set(self._data) - self._read - INFORMATIVE
        inner = {f"input.{key}" for key in set(self._input) - self._read_input}
        return sorted(top | inner)


def string_from_code_points(code_points: list[str]) -> str:
    """Build a string from code points written as `U+XXXX`.

    Args:
        code_points: The code points, in order.

    Returns:
        The string, which may hold a lone surrogate.
    """
    return "".join(chr(int(point.removeprefix("U+"), 16)) for point in code_points)


def float_from_hex(bits: str) -> float:
    """Read a `float64` from the hex of its bits, most significant byte first.

    Args:
        bits: Sixteen hexadecimal digits.

    Returns:
        The float, which may be NaN or an infinity.
    """
    return struct.unpack(">d", bytes.fromhex(bits))[0]


def float_to_hex(value: float) -> str:
    """Write a `float64` as the hex of its bits, most significant byte first.

    Args:
        value: The float.

    Returns:
        Sixteen hexadecimal digits.
    """
    return struct.pack(">d", value).hex()


def typed_input(value: object) -> object:
    """Read a value that may be given in a typed form, such as a NaN.

    Args:
        value: A JSON value, or `{"ieee754_hex": ...}` for a `float64`.

    Returns:
        The value, with a typed form turned into the value it names.
    """
    if isinstance(value, dict) and set(value) == {"ieee754_hex"}:
        return float_from_hex(value["ieee754_hex"])
    return value


def carrier_record(
    description: Mapping[str, Any], record: Mapping[str, object]
) -> dict[str, object]:
    """Read a record in the JSON carrier into typed values.

    In the carrier, a number in a `float64` column is decimal text and a
    string in a `date32` column is a date string. Python's JSON reader gives
    a number token as an exact `int` or as the correctly rounded `float`,
    which is the value that the token's decimal text gives under
    "Schema-Declared Typing" in the lock specification. A value in another JSON
    form than its type's is rejected. Columns that the description does not
    hold are passed through unchanged, so that the record hash can judge them.

    Args:
        description: The schema description.
        record: The record, as parsed from the vector file.

    Returns:
        The record, with each described column's value as a typed value.

    Raises:
        TypeMismatchError: If a value is in the wrong JSON form.
    """
    types = {field["name"]: field["type"] for field in description["fields"]}
    typed = dict(record)
    for name, type_name in types.items():
        if name in typed:
            typed[name] = _carrier_value(type_name, typed_input(typed[name]))
    return typed


def _carrier_value(type_name: str, value: object) -> object:
    item_type = LIST_ITEM_TYPES.get(type_name)
    if item_type is not None and isinstance(value, list):
        return [_carrier_value(item_type, item) for item in value]
    if type_name in {"int", "float64"} and isinstance(value, str):
        msg = f"the carrier writes a {type_name} as a number, not as a string"
        raise TypeMismatchError(msg)
    return convert_source_value(type_name, value)


def floats_only(value: JsonValue) -> JsonValue:
    """Make every number of a JSON value a float, as a payload's numbers are.

    Args:
        value: A JSON value, as parsed from the vector file.

    Returns:
        The same value, with each `int` replaced by the equal `float`.
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return float(value)
    if isinstance(value, list):
        return [floats_only(item) for item in value]
    if isinstance(value, dict):
        return {key: floats_only(item) for key, item in value.items()}
    return value


def changed_lock(base: Mapping[str, Any], changes: Sequence[Mapping[str, Any]]) -> Any:  # noqa: ANN401 - a lock is any JSON value
    """Apply the changes of a vector to a copy of a lock, then recompute its IDs.

    Each change is one of the three forms that the file's conventions state.
    `{path, new_value}` sets the value at a path from the lock's root, and
    sets one past the end of an array by appending. `{swap: [a, b]}` exchanges
    two values. `{remove: path}` deletes an array element.

    Args:
        base: The lock that the vector names as its base.
        changes: The vector's changes, in order.

    Returns:
        The changed lock, with `snapshot_id` and `licensing_id`
        recomputed over its parsed `content` and `licensing`.
    """
    lock = copy.deepcopy(dict(base))
    for change in changes:
        if "swap" in change:
            first, second = change["swap"]
            first_parent, second_parent = _parent(lock, first), _parent(lock, second)
            first_parent[first[-1]], second_parent[second[-1]] = (
                second_parent[second[-1]],
                first_parent[first[-1]],
            )
        elif "remove" in change:
            path = change["remove"]
            del _parent(lock, path)[path[-1]]
        else:
            path = change["path"]
            parent = _parent(lock, path)
            if isinstance(parent, list) and path[-1] == len(parent):
                parent.append(copy.deepcopy(change["new_value"]))
            else:
                parent[path[-1]] = copy.deepcopy(change["new_value"])
    lock["snapshot_id"] = snapshot_id(lock["content"])
    lock["licensing_id"] = licensing_id(lock["licensing"])
    return lock


def _parent(lock: Any, path: Sequence[str | int]) -> Any:  # noqa: ANN401 - a lock is any JSON value
    target = lock
    for step in path[:-1]:
        target = target[step]
    return target

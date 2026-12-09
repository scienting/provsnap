# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of the record hash, the schema hash, and the snapshot ID.

Covers "Record Hash", "`schema_sha256`", and "Sensitivity" in the lock
specification (`docs/spec/lock-v1.md`), and ADR 0020 and ADR 0021.
"""

import copy
from typing import Any

from hypothesis import given
from hypothesis import strategies as st
from lock_v1_vectors import load_vectors

from provsnap._core.canonical import JsonValue, licensing_id, snapshot_id
from provsnap._core.records import record_sha256
from provsnap._core.schema import parse_schema

VECTORS = {vector["id"]: vector for vector in load_vectors()}
COMPOUNDS = VECTORS["schema-compounds"]["input"]["schema"]
SCHEMA = parse_schema(COMPOUNDS)
LOCK = VECTORS["lock-snapshot-id"]["input"]["lock"]

RECORDS = st.fixed_dictionaries(
    {
        "_id": st.integers(1, 10**9).map(lambda cid: f"pubchem.compound:{cid}"),
        "_public_on": st.integers(-719162, 2932896),
        "_public_precision": st.just("day"),
        "charge": st.integers(-8, 8),
        "exact_mass": st.none() | st.text(max_size=10),
        "smiles": st.text(min_size=1, max_size=10),
        "xlogp": st.none() | st.floats(allow_nan=False, allow_infinity=False),
        "xlogp_variant": st.none() | st.text(max_size=8),
    }
)
HASHED = ["_id", "_public_on", "charge", "exact_mass", "smiles", "xlogp"]


def _other(value: object) -> object:
    # A value of the same column type that maps to other canonical JSON.
    if isinstance(value, str):
        return value + "x" if not value.startswith("pubchem.") else value + "0"
    if isinstance(value, bool) or value is None:
        return "x"
    if isinstance(value, int):
        return value + 1 if value < 2932896 else value - 1
    assert isinstance(value, float)
    return 1.0 if value != 1.0 else 2.0


@given(RECORDS, st.sampled_from(HASHED))
def test_a_changed_hashed_value_changes_the_record_hash(
    record: dict[str, object], column: str
) -> None:
    """Every hashed column enters the hash."""
    changed = {**record, column: _other(record[column])}
    if column == "exact_mass" and record[column] is None:
        changed[column] = "x"
    if column == "xlogp" and record[column] is None:
        changed[column] = 1.5
    assert record_sha256(SCHEMA, changed) != record_sha256(SCHEMA, record)


@given(RECORDS, st.none() | st.text(max_size=8), st.text(max_size=8))
def test_unhashed_and_reserved_values_never_change_the_record_hash(
    record: dict[str, object], variant: str | None, license_id: str
) -> None:
    """Neither an unhashed column nor a reserved one enters the hash."""
    changed = {**record, "xlogp_variant": variant, "_license": license_id, "_source": 1}
    assert record_sha256(SCHEMA, changed) == record_sha256(SCHEMA, record)


@given(RECORDS)
def test_the_order_of_record_members_never_matters(record: dict[str, object]) -> None:
    """A record is a mapping, and its order is not an input."""
    reordered = dict(reversed(list(record.items())))
    assert record_sha256(SCHEMA, reordered) == record_sha256(SCHEMA, record)


@given(st.permutations(COMPOUNDS["fields"]))
def test_the_order_of_fields_never_changes_the_schema_hash(
    fields: list[JsonValue],
) -> None:
    """The canonical description sorts its fields by name."""
    assert parse_schema({"fields": fields}).sha256 == SCHEMA.sha256


def _string_leaves(
    value: object, path: tuple[object, ...] = ()
) -> list[tuple[object, ...]]:
    if isinstance(value, dict):
        return [
            leaf
            for key, item in value.items()
            for leaf in _string_leaves(item, (*path, key))
        ]
    if isinstance(value, list):
        return [
            leaf
            for index, item in enumerate(value)
            for leaf in _string_leaves(item, (*path, index))
        ]
    return [path] if isinstance(value, str) else []


CONTENT_LEAVES = _string_leaves(LOCK["content"])
LICENSING_LEAVES = _string_leaves(LOCK["licensing"])


def _set(
    document: dict[str, Any], path: tuple[object, ...], value: object
) -> dict[str, Any]:
    changed = copy.deepcopy(document)
    target: Any = changed
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return changed


@given(st.sampled_from(CONTENT_LEAVES))
def test_a_changed_content_leaf_changes_the_snapshot_id(
    path: tuple[object, ...],
) -> None:
    """Changing any string leaf of the example's `content` changes the snapshot ID."""
    content = LOCK["content"]
    changed = _set(content, path, "changed")
    assert snapshot_id(changed) != snapshot_id(content)


@given(st.sampled_from(LICENSING_LEAVES))
def test_a_changed_licensing_leaf_changes_only_the_licensing_id(
    path: tuple[object, ...],
) -> None:
    """The snapshot ID does not cover licensing."""
    changed = _set(LOCK, ("licensing", *path), "changed")
    assert licensing_id(changed["licensing"]) != licensing_id(LOCK["licensing"])
    assert snapshot_id(changed["content"]) == snapshot_id(LOCK["content"])

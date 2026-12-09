# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The shipped JSON Schema of a lock, against the known-answer vectors.

The schema states the rules of "The Lock Document" in the lock specification
(`docs/spec/lock-v1.md`) that JSON Schema can express, and ADR 0010 holds the
reasons for generating it from the models.
Every lock that a vector accepts must be valid under
`docs/spec/lock-v1.schema.json`, read as JSON Schema 2020-12. A lock that
breaks a rule the schema can state must be invalid. The members of each
tagged union must be exclusive, so that a built-in source or a version 1
derivation that breaks its own model is never valid as an `Other*` member.
"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from json_schema_subset import KEYWORDS, errors, keywords_of
from lock_v1_vectors import changed_lock, load_vectors

SCHEMA_FILE = Path(__file__).resolve().parents[3] / "docs/spec/lock-v1.schema.json"
SCHEMA: dict[str, Any] = json.loads(SCHEMA_FILE.read_text(encoding="ascii"))

VECTORS = load_vectors()
BY_ID = {vector["id"]: vector for vector in VECTORS}


def _accepted_lock(vector: dict[str, Any]) -> Any:  # noqa: ANN401 - a JSON value
    inputs = vector["input"]
    if "lock" in inputs:
        return inputs["lock"]
    if "lock_file_text" in inputs:
        return json.loads(inputs["lock_file_text"])
    return changed_lock(
        BY_ID[inputs["base_vector"]]["input"]["lock"], inputs["changes"]
    )


ACCEPTED = [
    vector
    for vector in VECTORS
    if not vector.get("rejected")
    and {"lock", "lock_file_text", "base_vector"} & set(vector["input"])
]
"""Every vector that accepts a whole lock."""

STATED_BY_THE_SCHEMA = [
    "read-unknown-content-key-rejected",
    "read-unknown-context-key-rejected",
    "read-missing-context-rejected",
    "read-bare-hex-digest-rejected",
    "read-uppercase-digest-rejected",
    "read-unknown-missing-reason-rejected",
    "read-untyped-reference-rejected",
    "read-unknown-tier-rejected",
    "read-noncanonical-pdb-id-rejected",
    "read-noncanonical-cid-rejected",
    "read-zero-license-count-rejected",
    "read-context-adapter-id-not-a-source-id-rejected",
    "read-context-retrieval-source-not-a-source-id-rejected",
    "read-empty-heading-rejected",
    "read-version-as-string-rejected",
    "read-unknown-version-rejected",
    "read-empty-id-list-rejected",
    *(
        f"read-{name}-{fault}-rejected"
        for name in ("artifact-name", "retrieval-manifest-name")
        for fault in (
            "with-slash",
            "with-backslash",
            "with-space",
            "with-control-character",
            "not-ascii",
            "empty",
            "256-characters",
            "dot",
            "dot-dot",
            "not-a-string",
        )
    ),
    "read-artifact-name-with-trailing-linefeed-rejected",
    "read-artifact-name-path-traversal-rejected",
]
"""Rejected vectors whose one broken rule the JSON Schema states. It states the
form of a filename, and that a filename is neither `.` nor `..`, but not that
two names of one source differ in more than their letter case."""


@pytest.mark.parametrize(
    "vector_id",
    [
        "read-artifact-names-equal-rejected",
        "read-artifact-names-differ-only-in-case-rejected",
        "read-artifact-names-differ-only-in-case-not-adjacent-rejected",
    ],
)
def test_the_schema_cannot_state_the_rule_on_the_names_of_one_source(
    vector_id: str,
) -> None:
    """Two names that are one after ASCII lowercasing are each valid alone."""
    inputs = BY_ID[vector_id]["input"]
    lock = changed_lock(
        BY_ID[inputs["base_vector"]]["input"]["lock"], inputs["changes"]
    )
    assert errors(SCHEMA, lock) == []


def test_the_schema_uses_only_keywords_that_are_checked() -> None:
    """The validator of the tests knows every keyword of the shipped file."""
    assert keywords_of(SCHEMA) <= KEYWORDS
    assert SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_every_accepted_lock_has_a_vector_here() -> None:
    """The example, the minimal lock, derived locks, and an unknown source."""
    names = {vector["id"] for vector in ACCEPTED}
    assert {
        "lock-snapshot-id",
        "lock-minimal-snapshot-id",
        "lock-derived-window",
        "lock-derived-license-filter",
        "lock-derived-unknown-transform-version",
        "lock-unknown-source",
        "lock-file-layout-ignored",
        "lock-leaf-changed-transform-version",
    } <= names


@pytest.mark.parametrize("vector", ACCEPTED, ids=[v["id"] for v in ACCEPTED])
def test_every_accepted_lock_is_valid_under_the_schema(vector: dict[str, Any]) -> None:
    """The shipped schema never refuses a lock that the reader accepts."""
    assert errors(SCHEMA, _accepted_lock(vector)) == []


@pytest.mark.parametrize("vector_id", STATED_BY_THE_SCHEMA)
def test_a_rule_the_schema_states_is_enforced_by_it(vector_id: str) -> None:
    """A member set, a type, a pattern, or an enumeration that a lock breaks."""
    vector = BY_ID[vector_id]
    inputs = vector["input"]
    if "base_vector" in inputs:
        lock = changed_lock(
            BY_ID[inputs["base_vector"]]["input"]["lock"], inputs["changes"]
        )
    elif "lock" in inputs:
        lock = inputs["lock"]
    else:
        lock = json.loads(inputs["lock_file_text"])
    assert errors(SCHEMA, lock) != []


def _example() -> Any:  # noqa: ANN401 - a JSON value
    return copy.deepcopy(BY_ID["lock-snapshot-id"]["input"]["lock"])


def test_a_built_in_source_never_passes_as_another_source() -> None:
    """`rcsb` with a record set it lacks is invalid, not an unknown source."""
    lock = _example()
    lock["content"]["sources"][2]["select"]["record_sets"] = ["chains", "entries"]
    assert errors(SCHEMA, lock) != []
    lock = _example()
    lock["content"]["sources"][2]["id"] = "uniprot"
    assert errors(SCHEMA, lock) == []


def test_version_1_of_a_derivation_never_passes_as_another_transform() -> None:
    """`provsnap.window` 1 with a free-form `params` is invalid."""
    lock = copy.deepcopy(BY_ID["lock-derived-window"]["input"]["lock"])
    lock["content"]["record_sets"][0]["transform"]["params"] = {"anything": "x"}
    assert errors(SCHEMA, lock) != []
    lock["content"]["record_sets"][0]["transform"]["version"] = 2
    assert errors(SCHEMA, lock) == []


def _matches(union: list[Any], instance: object) -> int:
    return sum(not errors(SCHEMA, instance, branch) for branch in union)


def test_each_source_matches_exactly_one_member() -> None:
    """A built-in source matches its own model and never `OtherSource`."""
    union = SCHEMA["$defs"]["Content"]["properties"]["sources"]["items"]["oneOf"]
    sources = [
        *_example()["content"]["sources"],
        *BY_ID["lock-unknown-source"]["input"]["lock"]["content"]["sources"],
    ]
    assert [_matches(union, source) for source in sources] == [1, 1, 1, 1]


def test_each_transform_matches_exactly_one_member() -> None:
    """Version 1 of a derivation matches its own model only."""
    union = SCHEMA["$defs"]["RecordSet"]["properties"]["transform"]["oneOf"]
    transforms = [
        entry["transform"]
        for vector_id in ("lock-derived-window", "lock-derived-license-filter")
        for entry in BY_ID[vector_id]["input"]["lock"]["content"]["record_sets"][:1]
    ]
    transforms.append(_example()["content"]["record_sets"][0]["transform"])
    assert [_matches(union, transform) for transform in transforms] == [1, 1, 1]


def test_the_validator_tells_booleans_from_integers() -> None:
    """`true` is neither the integer 1 nor equal to it."""
    assert errors({"type": "integer"}, instance=True) != []
    assert errors({"const": 1}, instance=True) != []
    assert errors({"enum": [1]}, 1) == []
    assert errors({"type": ["string", "null"]}, None) == []


def test_the_validator_takes_an_integral_number_as_an_integer() -> None:
    """2020-12: `1.0` is an integer and equals 1; `1.5` is neither."""
    assert errors({"type": "integer"}, 1.0) == []
    assert errors({"type": "integer"}, -0.0) == []
    assert errors({"type": "integer"}, 1.5) != []
    assert errors({"type": "integer"}, float("inf")) != []
    assert errors({"const": 1}, 1.0) == []
    assert errors({"enum": [2]}, 2.0) == []
    assert errors({"type": "integer", "minimum": 0, "maximum": 2}, 3.0) != []


def test_the_validator_anchors_a_pattern_at_the_very_end() -> None:
    """`$` does not match before a final linefeed, as in ECMA-262."""
    assert errors({"pattern": "^a$"}, "a") == []
    assert errors({"pattern": "^a$"}, "a\n") != []
    assert errors({"pattern": "b"}, "abc") == []


def test_the_validator_applies_each_keyword() -> None:
    """A check of each keyword the lock's schema uses."""
    schema = {
        "$defs": {"N": {"type": "integer", "minimum": 1, "maximum": 2}},
        "type": "object",
        "required": ["n"],
        "properties": {
            "n": {"$ref": "#/$defs/N"},
            "s": {"type": "string", "minLength": 1, "maxLength": 2},
            "a": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 2,
            },
            "o": {"oneOf": [{"type": "integer"}, {"minimum": 0}]},
            "x": {"anyOf": [{"type": "null"}, {"type": "boolean"}]},
            "t": {"not": {"const": "no"}},
        },
        "propertyNames": {"pattern": "^[a-z]$"},
        "additionalProperties": False,
    }
    assert (
        errors(schema, {"n": 1, "s": "ab", "a": ["x"], "o": "y", "x": None, "t": "ok"})
        == []
    )
    for bad in (
        {},
        {"n": 0},
        {"n": 3},
        {"n": 1, "s": ""},
        {"n": 1, "s": "abc"},
        {"n": 1, "a": []},
        {"n": 1, "a": ["x", "y", "z"]},
        {"n": 1, "a": [1]},
        {"n": 1, "o": 5},
        {"n": 1, "x": 0},
        {"n": 1, "t": "no"},
        {"n": 1, "z": 1},
        {"n": 1, "AB": 1},
        [],
    ):
        assert errors(schema, bad) != [], bad
    assert errors({}, 1, schema=False) != []
    assert errors({"unknown": 1}, 1) != []

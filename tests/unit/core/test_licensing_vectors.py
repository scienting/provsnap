# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The license vectors of the lock specification, and the `licensing` of every lock.

Every vector of "`licensing`" in the lock specification (`docs/spec/lock-v1.md`)
runs here: a record's keys against the rules of a registry give the record's
license, and a registry that breaks one of those rules is refused with
`registry.invalid`. Every vector of "The Verdict" in the lock specification runs
too: its license IDs and registry facts give a verdict object whose canonical
bytes and digest must be the vector's. The `licensing` section of every lock in
the vector file is also checked. Those whose only fault lies in `licensing` must
be refused with the vector's condition, and every other one must pass, so that
the section's checks neither miss a fault nor invent one.
"""

import copy
import json
from collections import Counter
from collections.abc import Iterable
from typing import Any

import pytest
from lock_v1_vectors import Vector, load_vectors

from provsnap._core.canonical import canonical_json, digest, licensing_id
from provsnap._core.errors import InvalidRegistryError, ProvsnapError
from provsnap._core.license_ids import is_license_id, is_reserved_license
from provsnap._core.licensing import (
    LicenseFacts,
    Licensing,
    Mode,
    Obligation,
    Permission,
    Registry,
    assign_license,
    compute_verdict,
    load_registry,
    parse_licensing,
    read_registry,
)

VECTORS = load_vectors()
BY_ID = {vector["id"]: vector for vector in VECTORS}

VERDICTS = [vector for vector in VECTORS if vector["section"] == "9.10"]

ASSIGNMENTS = [v for v in VECTORS if v["id"].startswith("license-assign-")]
REGISTRIES = [v for v in VECTORS if v["id"].startswith("registry-")]

RECORD_SET = "demo.annotations"
"""The record set that the rules of a registry vector belong to; vectors name none."""

PLACEHOLDER_CITATION = {
    "statement_url": "https://example.org/terms",
    "checked_on": "2026-11-28",
}
"""The citation that the harness gives each rule of a registry vector.

A vector gives a rule only the members that decide a license, because the lock
specification leaves the grammar of `statement_url` and `checked_on` to the
registry's file format. No document specifies that format yet, and
"Added in Draft 6" in the lock specification lists it as open. The loader still
requires both, so the harness supplies one fixed citation that no license
depends on.
"""

PLACEHOLDER_FACTS = {
    "redistribution": "allowed",
    "commercial_use": "allowed",
    "share_alike": "not_required",
    "attribution": "not_required",
}
"""The facts of each license that a registry vector's rules name.

Every license that a rule assigns must be described, and assignment never
reads a license's facts.
"""


def _paths(vector: dict[str, Any]) -> list[list[Any]]:
    paths: list[list[Any]] = []
    for change in vector["input"].get("changes", []):
        if "path" in change:
            paths.append(change["path"])
        elif "swap" in change:
            paths.extend(change["swap"])
        else:
            paths.append(change["remove"])
    return paths


def _touches_only_licensing(vector: dict[str, Any]) -> bool:
    paths = _paths(vector)
    return bool(paths) and all(path[0] == "licensing" for path in paths)


LOCKS = [
    vector
    for vector in VECTORS
    if "lock" in vector["input"] or "base_vector" in vector["input"]
]
"""Every vector that holds a parsed lock, or derives one from another vector."""

LICENSING_FAULTS = [vector for vector in LOCKS if _touches_only_licensing(vector)]
"""The lock vectors whose one fault lies in `licensing`."""

OTHER_LOCKS = [vector for vector in LOCKS if not _touches_only_licensing(vector)]

SECTIONS = [vector for vector in VECTORS if "licensing" in vector["input"]]
"""The vectors that give a `licensing` section on its own."""


def _document(
    licenses: dict[str, Any],
    compatible: list[Any] | None = None,
    record_sets: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "version": "1",
        "licenses": licenses,
        "share_alike_compatible": compatible or [],
        "record_sets": record_sets or {},
        "rules": rules or {},
    }


def _facts(states: dict[str, str]) -> LicenseFacts:
    return LicenseFacts(
        Permission(states["redistribution"]),
        Permission(states["commercial_use"]),
        Obligation(states["share_alike"]),
        Obligation(states["attribution"]),
    )


def _registry(vector: Vector) -> Registry:
    # A fact of null means that the registry does not hold the license.
    facts = vector.input("registry_facts")
    compatible = vector.input("share_alike_compatible")
    described = {key: value for key, value in facts.items() if value is not None}
    ordinary = {
        key: value for key, value in described.items() if not is_reserved_license(key)
    }
    registry = load_registry(_document(ordinary, compatible))
    if ordinary == described:
        return registry
    # Our registry format refuses to describe a reserved ID in any letter case,
    # which is stricter than the lock specification, where a registry may give
    # one facts that are never used. So the vector's registry is built directly,
    # and those facts reach the verdict, which must ignore them.
    with pytest.raises(InvalidRegistryError, match="is reserved"):
        load_registry(_document(described, compatible))
    reserved = {
        key: _facts(value) for key, value in described.items() if key not in ordinary
    }
    return Registry(
        registry.version,
        {**registry.licenses, **reserved},
        registry.compatible,
        registry.columns,
        registry.rules,
    )


def _toml(value: object) -> str:
    # The escapes of a JSON string are all escapes of a TOML basic string, so a
    # string or a number needs no other care.
    return json.dumps(value)


def _registry_file(
    license_ids: Iterable[str],
    key_columns: list[str] | None = None,
    rules: Iterable[dict[str, Any]] = (),
) -> bytes:
    # A registry file for a registry vector, read as the product reads every file. A
    # key column that a vector gives as null goes to the rule's `null` list, since
    # TOML has no null, and key columns are sorted, as the format requires. A
    # repeated rule ID can only be written in a file, where TOML refuses it.
    licenses, rules = list(license_ids), list(rules)
    lines = ['version = "1"', "share_alike_compatible = []"]
    if not licenses:
        lines.append("licenses = {}")
    if key_columns is None:
        lines.append("record_sets = {}")
    if not rules:
        lines.append("rules = {}")
    for license_id in licenses:
        lines.append(f"[licenses.{_toml(license_id)}]")
        lines.extend(
            f"{name} = {_toml(state)}" for name, state in PLACEHOLDER_FACTS.items()
        )
    if key_columns is not None:
        lines.append(f"[record_sets.{_toml(RECORD_SET)}]")
        lines.append(f"columns = [{', '.join(map(_toml, sorted(key_columns)))}]")
    for rule in rules:
        match = ", ".join(
            f"{_toml(column)} = {_toml(value)}"
            for column, value in rule["key"].items()
            if value is not None
        )
        nulls = [column for column, value in rule["key"].items() if value is None]
        lines += [
            f"[rules.{_toml(rule['id'])}]",
            f"record_set = {_toml(RECORD_SET)}",
            f"match = {{{match}}}",
            f"null = [{', '.join(map(_toml, nulls))}]",
            f"license = {_toml(rule['license'])}",
            f"statement_url = {_toml(PLACEHOLDER_CITATION['statement_url'])}",
            f"checked_on = {PLACEHOLDER_CITATION['checked_on']}",
        ]
    return ("\n".join(lines) + "\n").encode()


def _rules_file(vector: Vector) -> bytes:
    rules = vector.input("rules")
    licenses = dict.fromkeys(
        rule["license"] for rule in rules if is_license_id(rule["license"])
    )
    return _registry_file(licenses, vector.input("key_columns"), rules)


def test_every_assignment_and_registry_vector_runs() -> None:
    """23 assignments, of which 5 are refused, and 12 registries, all refused."""
    assert len(ASSIGNMENTS) == 23
    assert len(REGISTRIES) == 12
    assert sum(bool(vector.get("rejected")) for vector in ASSIGNMENTS) == 5
    assert all(vector.get("rejected") for vector in REGISTRIES)
    nine_nine = [vector for vector in VECTORS if vector["section"] == "9.9"]
    assert len(nine_nine) == len(ASSIGNMENTS) + len(REGISTRIES)


@pytest.mark.parametrize(
    "data", ASSIGNMENTS, ids=[vector["id"] for vector in ASSIGNMENTS]
)
def test_the_assignment_vector_holds(data: dict[str, Any]) -> None:
    """The record's keys against the rules give the license, or the condition."""
    vector = Vector(data)
    registry, _ = read_registry(_rules_file(vector))
    keys = vector.input("keys")
    if vector.has("rejected"):
        assert vector["rejected"] is True
        with pytest.raises(ProvsnapError) as caught:
            assign_license(registry, RECORD_SET, keys)
        assert caught.value.code == vector["error"]
        assert vector["canonical_bytes"] is None
        assert vector["sha256"] is None
    else:
        assignment = assign_license(registry, RECORD_SET, keys)
        canonical = canonical_json({"license": assignment.license})
        assert canonical.decode() == vector["canonical_bytes"]
        assert digest(canonical) == vector["sha256"]
        # The order of the keys never matters.
        reverse = assign_license(registry, RECORD_SET, list(reversed(keys)))
        assert reverse == assignment
    assert vector.unread() == []


@pytest.mark.parametrize(
    "data", REGISTRIES, ids=[vector["id"] for vector in REGISTRIES]
)
def test_the_registry_vector_is_refused(data: dict[str, Any]) -> None:
    """Each registry breaks one rule and is refused at load."""
    vector = Vector(data)
    if vector.has_input("registry_license_ids"):
        data_file = _registry_file(vector.input("registry_license_ids"))
    else:
        data_file = _rules_file(vector)
    assert vector["rejected"] is True
    with pytest.raises(InvalidRegistryError) as caught:
        read_registry(data_file)
    assert type(caught.value) is InvalidRegistryError
    assert caught.value.code == vector["error"] == "registry.invalid"
    assert vector["canonical_bytes"] is None
    assert vector["sha256"] is None
    assert vector.unread() == []


def test_every_vector_of_the_verdict_runs() -> None:
    """The file holds the 14 verdict vectors, all accepted."""
    assert len(VERDICTS) == 14
    assert not any(vector.get("rejected") for vector in VERDICTS)


@pytest.mark.parametrize("data", VERDICTS, ids=[vector["id"] for vector in VERDICTS])
def test_the_verdict_vector_holds(data: dict[str, Any]) -> None:
    """The verdict of the vector's set gives exactly its bytes and its digest."""
    vector = Vector(data)
    license_ids = vector.input("license_ids")
    registry = _registry(vector)
    verdict = compute_verdict(license_ids, registry, mode=Mode.REDISTRIBUTION)
    canonical = canonical_json(verdict.model_dump(mode="json"))
    assert canonical.decode() == vector["canonical_bytes"]
    assert digest(canonical) == vector["sha256"]
    # The order of the set never matters.
    reverse = compute_verdict(reversed(license_ids), registry, mode=Mode.REDISTRIBUTION)
    assert reverse == verdict
    if vector.has("same_as"):
        assert BY_ID[vector["same_as"]]["sha256"] == digest(canonical)
    assert vector.unread() == []


def _changed_lock(vector: Vector) -> dict[str, Any]:
    # The change forms of the vector file's conventions, applied in order.
    lock = copy.deepcopy(BY_ID[vector.input("base_vector")]["input"]["lock"])
    for change in vector.input("changes"):
        if "path" in change:
            *parents, last = change["path"]
            target = _at(lock, parents)
            if isinstance(target, list) and last == len(target):
                target.append(change["new_value"])
            else:
                target[last] = change["new_value"]
        elif "swap" in change:
            first, second = change["swap"]
            a, b = _at(lock, first[:-1]), _at(lock, second[:-1])
            a[first[-1]], b[second[-1]] = b[second[-1]], a[first[-1]]
        else:
            *parents, last = change["remove"]
            del _at(lock, parents)[last]
    return lock


def _at(value: Any, path: list[Any]) -> Any:  # noqa: ANN401 - a JSON value
    for step in path:
        value = value[step]
    return value


def _lock(vector: Vector) -> dict[str, Any]:
    if vector.has_input("lock"):
        return vector.input("lock")
    return _changed_lock(vector)


def _check(lock: dict[str, Any]) -> Licensing:
    licensing = parse_licensing(lock["licensing"])
    licensing.check_record_counts(
        [(entry["name"], entry["records"]) for entry in lock["content"]["record_sets"]]
    )
    return licensing


def test_the_licensing_faults_are_the_eight_of_the_file() -> None:
    """The vectors of a whole lock that change only `licensing`."""
    assert Counter(vector["error"] for vector in LICENSING_FAULTS) == {
        "lock.invalid_structure": 8
    }
    assert {vector["id"] for vector in LICENSING_FAULTS} == {
        "read-license-counts-do-not-sum-rejected",
        "read-zero-license-count-rejected",
        "read-verdict-contradicts-codes-rejected",
        "read-verdict-field-contradicts-codes-rejected",
        "read-conflict-code-without-share-alike-required-rejected",
        "read-combined-code-without-its-parts-rejected",
        "read-reserved-license-without-unverified-rejected",
        "read-reserved-license-in-another-case-without-unverified-rejected",
    }


@pytest.mark.parametrize(
    "data", LICENSING_FAULTS, ids=[vector["id"] for vector in LICENSING_FAULTS]
)
def test_a_fault_in_licensing_is_refused(data: dict[str, Any]) -> None:
    """Each is refused with the condition that the vector names."""
    vector = Vector(data)
    vector.input("note")
    lock = _lock(vector)
    assert vector["rejected"] is True
    with pytest.raises(ProvsnapError) as caught:
        _check(lock)
    assert caught.value.code == vector["error"]
    assert vector["canonical_bytes"] is None
    assert vector["sha256"] is None


@pytest.mark.parametrize(
    "data", OTHER_LOCKS, ids=[vector["id"] for vector in OTHER_LOCKS]
)
def test_every_other_lock_has_a_valid_licensing_section(data: dict[str, Any]) -> None:
    """A lock whose fault lies elsewhere passes, and dumps as it was parsed."""
    vector = Vector(data)
    lock = _lock(vector)
    licensing = _check(lock)
    assert licensing.model_dump(mode="json") == lock["licensing"]
    if not data.get("rejected") and "licensing_id" in lock:
        dumped = licensing.model_dump(mode="json")
        assert licensing_id(dumped) == lock["licensing_id"]


@pytest.mark.parametrize("data", SECTIONS, ids=[vector["id"] for vector in SECTIONS])
def test_every_licensing_section_of_the_file_parses(data: dict[str, Any]) -> None:
    """A section given on its own parses and keeps its licensing ID."""
    section = data["input"]["licensing"]
    licensing = parse_licensing(section)
    assert licensing_id(licensing.model_dump(mode="json")) == data["sha256"]
    assert json.loads(data["canonical_bytes"]) == section


def test_a_lock_may_list_a_reserved_license_with_the_code_unverified() -> None:
    """The valid form of the two reserved-ID faults, with a complete lock."""
    vector = Vector(BY_ID["lock-licensing-reserved-license"])
    licensing = parse_licensing(vector.input("licensing"))
    content = BY_ID["lock-snapshot-id"]["input"]["lock"]["content"]
    licensing.check_record_counts(
        [(entry["name"], entry["records"]) for entry in content["record_sets"]]
    )
    assert "unverified" in licensing.verdict.reason_codes
    assert licensing.verdict.verdict == "blocked"
    canonical = canonical_json(licensing.model_dump(mode="json"))
    assert canonical.decode() == vector["canonical_bytes"]
    assert licensing_id(licensing.model_dump(mode="json")) == vector["sha256"]
    assert BY_ID[vector["differs_from"]]["sha256"] != vector["sha256"]
    assert vector.unread() == []


def test_the_lock_vectors_are_all_checked() -> None:
    """No lock vector is left out of both groups."""
    assert len(LICENSING_FAULTS) + len(OTHER_LOCKS) == len(LOCKS)
    assert len(OTHER_LOCKS) > 40
    assert len(SECTIONS) == 4

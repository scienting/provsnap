# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for record sets and the derivation record.

Covers "Record Sets" and "The Derivation Record" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0027.
"""

import copy
from typing import Any

import pytest
from exact_errors import raises_exactly
from pydantic import TypeAdapter, ValidationError

from provsnap._core.derivation import (
    LicenseFilterTransform,
    OtherTransform,
    RecordSet,
    Transform,
    WindowTransform,
    weakest_tier,
)
from provsnap._core.errors import InternalError
from provsnap._core.model import validation_message

TRANSFORM: TypeAdapter[Any] = TypeAdapter(Transform)

ARTIFACT = "sha256:" + "5a" * 32
ROOT = "sha256:" + "4e" * 32
LICENSE_ROOT = "sha256:" + "fe" * 32

OBSERVED: dict[str, Any] = {
    "name": "rcsb.entries",
    "tier": "forward",
    "records": 2,
    "schema_sha256": "sha256:" + "d0" * 32,
    "root_sha256": "sha256:" + "e0" * 32,
    "inputs": "observed",
    "derived_from": [],
    "transform": {
        "id": "rcsb.graphql.normalize",
        "version": 1,
        "params": {},
        "seed": None,
        "tools": [],
    },
    "recompute": "exact",
    "excluded": None,
}
"""A record set normalized from observed responses."""

WINDOW: dict[str, Any] = {
    "id": "provsnap.window",
    "version": 1,
    "params": {"role": "date.public", "since": None, "before": "2019-07-01"},
    "seed": None,
    "tools": [],
}

LICENSE_FILTER: dict[str, Any] = {
    "id": "provsnap.license_filter",
    "version": 1,
    "params": {"licenses": ["CC0-1.0", "LicenseRef-NCBI-public-domain"]},
    "seed": None,
    "tools": [],
}


def _record_set(**changes: object) -> dict[str, Any]:
    value = copy.deepcopy(OBSERVED)
    value.update(copy.deepcopy(changes))
    return value


def _windowed(**changes: object) -> dict[str, Any]:
    window: dict[str, object] = {
        "inputs": "listed",
        "derived_from": [{"kind": "record_set", "digest": ROOT}],
        "transform": WINDOW,
        "excluded": {"imprecise": 1, "undated": 0},
    }
    return _record_set(**(window | changes))


def _filtered(**changes: object) -> dict[str, Any]:
    license_filter: dict[str, object] = {
        "inputs": "listed",
        "derived_from": [
            {"kind": "license_map", "digest": LICENSE_ROOT},
            {"kind": "record_set", "digest": ROOT},
        ],
        "transform": LICENSE_FILTER,
    }
    return _record_set(**(license_filter | changes))


def _message(value: object) -> str:
    with pytest.raises(ValidationError) as caught:
        RecordSet.model_validate(value)
    return validation_message(caught.value, "record_set")


@pytest.mark.parametrize(
    ("value", "model"),
    [
        (WINDOW, WindowTransform),
        (LICENSE_FILTER, LicenseFilterTransform),
        ({**WINDOW, "version": 2, "params": {"anything": "x"}}, OtherTransform),
        ({**LICENSE_FILTER, "version": 2}, OtherTransform),
        (OBSERVED["transform"], OtherTransform),
    ],
)
def test_the_id_and_version_choose_a_transform_model(
    value: dict[str, Any], model: type
) -> None:
    """Only version 1 of the two derivations has a model of its own."""
    assert type(TRANSFORM.validate_python(value)) is model


def test_a_built_transform_goes_back_to_its_model() -> None:
    """A model instance is chosen by its own ID and version."""
    for value in (WINDOW, LICENSE_FILTER, OBSERVED["transform"]):
        transform = TRANSFORM.validate_python(value)
        assert TRANSFORM.validate_python(transform) is transform


def test_a_version_that_is_a_boolean_is_never_version_1() -> None:
    """`true` is not the integer 1, even where Python says they are equal."""
    message = "version: Input should be a valid integer"
    with pytest.raises(ValidationError) as caught:
        TRANSFORM.validate_python({**WINDOW, "version": True})
    assert validation_message(caught.value, "transform") == message
    with pytest.raises(ValidationError) as caught:
        WindowTransform.model_validate({**WINDOW, "version": True})
    assert validation_message(caught.value, "transform") == (
        "version: expected an integer, not bool"
    )


@pytest.mark.parametrize("transform_id", ["provsnap.window", "provsnap.license_filter"])
def test_version_1_of_a_derivation_never_takes_the_other_model(
    transform_id: str,
) -> None:
    """An `OtherTransform` built directly cannot be a built-in version 1."""
    value = {**OBSERVED["transform"], "id": transform_id}
    with pytest.raises(ValidationError) as caught:
        OtherTransform.model_validate(value)
    assert validation_message(caught.value, "transform") == (
        f"transform: version 1 of {transform_id} has a model of its own"
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (
            {**WINDOW, "params": {"role": "date.public", "since": None}},
            "params.before: Field required",
        ),
        (
            {**WINDOW, "params": {**WINDOW["params"], "role": "date.modified"}},
            "params.role: Input should be 'date.public'",
        ),
        (
            {
                **WINDOW,
                "params": {"role": "date.public", "since": None, "before": None},
            },
            "params: a window needs at least one bound: since, before, or both",
        ),
        (
            {
                **WINDOW,
                "params": {
                    "role": "date.public",
                    "since": "2019-07-01",
                    "before": "2019-07-01",
                },
            },
            (
                "params: a window's since, 2019-07-01, must be earlier than its before,"
                " 2019-07-01"
            ),
        ),
        ({**WINDOW, "seed": 7}, "seed: Input should be None"),
        (
            {**WINDOW, "tools": [{"name": "x", "version": "1"}]},
            "tools: the array may have at most 0 element(s), and has 1",
        ),
        (
            {**LICENSE_FILTER, "params": {"licenses": []}},
            ("params.licenses: the array needs at least 1 element(s), and has 0"),
        ),
        (
            {**LICENSE_FILTER, "params": {"licenses": ["MIT", "CC0-1.0"]}},
            "params.licenses: the array is not sorted in byte order, or has a repeat",
        ),
        (
            {**LICENSE_FILTER, "params": {"licenses": ["MIT OR CC0-1.0"]}},
            (
                "params.licenses[0]: String should match pattern"
                " '^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$'"
            ),
        ),
        (
            {**OBSERVED["transform"], "id": "Rcsb.normalize"},
            (
                "id: String should match pattern"
                " '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$'"
            ),
        ),
        (
            {**OBSERVED["transform"], "id": "normalize"},
            (
                "id: String should match pattern"
                " '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$'"
            ),
        ),
        (
            {**OBSERVED["transform"], "id": "a." + "b" * 127},
            "id: String should have at most 128 characters",
        ),
        (
            {**OBSERVED["transform"], "version": 0},
            "version: Input should be greater than or equal to 1",
        ),
        (
            {**OBSERVED["transform"], "seed": -1},
            "seed: Input should be greater than or equal to 0",
        ),
        (
            {**OBSERVED["transform"], "params": {"x": 0.5}},
            "params: params.x: a lock holds no float",
        ),
        (
            {
                **OBSERVED["transform"],
                "tools": [{"name": "b", "version": "1"}, {"name": "a", "version": "2"}],
            },
            "tools: the array is not sorted by name, then version, or has a repeat",
        ),
        (
            {
                **OBSERVED["transform"],
                "tools": [{"name": "a", "version": "2"}, {"name": "a", "version": "1"}],
            },
            "tools: the array is not sorted by name, then version, or has a repeat",
        ),
        (
            {**OBSERVED["transform"], "tools": [{"name": "a b", "version": "1"}]},
            "tools[0].name: String should match pattern '^[\\x21-\\x7e]{1,255}$'",
        ),
    ],
)
def test_a_transform_has_its_shape(value: dict[str, Any], message: str) -> None:
    """The exact shape of the two derivations, and the rules of any other."""
    with pytest.raises(ValidationError) as caught:
        TRANSFORM.validate_python(value)
    assert validation_message(caught.value, "transform") == message


def test_a_transform_id_of_128_characters_is_allowed() -> None:
    """The limit is inclusive."""
    value = {**OBSERVED["transform"], "id": "a." + "b" * 126}
    assert TRANSFORM.validate_python(value).id == value["id"]


def test_tools_sort_by_name_then_version() -> None:
    """Two releases of one tool are both listed, in order."""
    tools = [{"name": "a", "version": "1"}, {"name": "a", "version": "2"}]
    transform = TRANSFORM.validate_python({**OBSERVED["transform"], "tools": tools})
    assert [tool.version for tool in transform.tools] == ["1", "2"]


@pytest.mark.parametrize("value", [OBSERVED, _windowed(), _filtered()])
def test_a_record_set_that_holds(value: dict[str, Any]) -> None:
    """Observed inputs, and the two derivations of provsnap 0.1."""
    assert RecordSet.model_validate(value).name == "rcsb.entries"


def test_listed_inputs_of_another_transform() -> None:
    """A transform that reads a pinned artifact lists it."""
    value = _record_set(
        inputs="listed", derived_from=[{"kind": "artifact", "digest": ARTIFACT}]
    )
    assert RecordSet.model_validate(value).derived_from[0].kind == "artifact"


LISTED_OR_OBSERVED = (
    "record_set: derived_from names every input and is not empty for listed"
    " inputs, and is empty for observed inputs"
)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (_record_set(inputs="listed"), LISTED_OR_OBSERVED),
        (
            _record_set(derived_from=[{"kind": "artifact", "digest": ARTIFACT}]),
            LISTED_OR_OBSERVED,
        ),
        (
            _record_set(excluded={"imprecise": 0, "undated": 0}),
            (
                "record_set: excluded is an object exactly when the transform is"
                " provsnap.window"
            ),
        ),
        (
            _windowed(excluded=None),
            (
                "record_set: excluded is an object exactly when the transform is"
                " provsnap.window"
            ),
        ),
        (
            _windowed(recompute="pinned"),
            (
                "record_set: provsnap.window version 1 has inputs of the kinds"
                " record_set, listed, and recompute exact"
            ),
        ),
        (
            _windowed(
                derived_from=[
                    {"kind": "license_map", "digest": LICENSE_ROOT},
                    {"kind": "record_set", "digest": ROOT},
                ]
            ),
            (
                "record_set: provsnap.window version 1 has inputs of the kinds"
                " record_set, listed, and recompute exact"
            ),
        ),
        (
            _filtered(derived_from=[{"kind": "record_set", "digest": ROOT}]),
            (
                "record_set: provsnap.license_filter version 1 has inputs of the kinds"
                " license_map, record_set, listed, and recompute exact"
            ),
        ),
        (
            _filtered(recompute="pinned"),
            (
                "record_set: provsnap.license_filter version 1 has inputs of the kinds"
                " license_map, record_set, listed, and recompute exact"
            ),
        ),
        (
            _record_set(tier="rolling"),
            "tier: Input should be 'exact', 'membership', 'dated' or 'forward'",
        ),
        (
            _record_set(inputs="pinned"),
            "inputs: Input should be 'listed' or 'observed'",
        ),
        (
            _record_set(recompute="maybe"),
            "recompute: Input should be 'exact' or 'pinned'",
        ),
        (
            _record_set(records=-1),
            "records: Input should be greater than or equal to 0",
        ),
        (
            _record_set(name="rcsb"),
            (
                "name: String should match pattern"
                " '^[a-z][a-z0-9_]{0,31}\\.[a-z][a-z0-9_]{0,63}$'"
            ),
        ),
        (
            _record_set(
                inputs="listed",
                derived_from=[
                    {"kind": "record_set", "digest": ROOT},
                    {"kind": "artifact", "digest": ARTIFACT},
                ],
            ),
            (
                "derived_from: the array is not sorted by kind, then digest, or has a"
                " repeat"
            ),
        ),
        (
            _record_set(
                inputs="listed",
                derived_from=[
                    {"kind": "artifact", "digest": ARTIFACT},
                    {"kind": "artifact", "digest": ROOT},
                ],
            ),
            (
                "derived_from: the array is not sorted by kind, then digest, or has a"
                " repeat"
            ),
        ),
        (
            _record_set(inputs="listed", derived_from=[ARTIFACT]),
            (
                "derived_from[0]: Input should be a valid dictionary or instance of"
                " Reference"
            ),
        ),
        (
            _record_set(
                inputs="listed", derived_from=[{"kind": "parent", "digest": ROOT}]
            ),
            (
                "derived_from[0].kind: Input should be 'artifact', 'license_map' or"
                " 'record_set'"
            ),
        ),
        (
            _record_set(excluded={"imprecise": 0}),
            "excluded.undated: Field required",
        ),
    ],
)
def test_a_record_set_that_breaks_a_rule_is_refused(
    value: dict[str, Any], message: str
) -> None:
    """The derivation record, its order, and the shape of each member."""
    assert _message(value) == message


def test_another_version_of_the_window_still_has_excluded() -> None:
    """`excluded` follows the transform's ID, whatever the version."""
    later = {**WINDOW, "version": 2, "params": {"anything": "x"}}
    assert RecordSet.model_validate(_windowed(transform=later)).excluded is not None
    assert _message(_windowed(transform=later, excluded=None)) == (
        "record_set: excluded is an object exactly when the transform is"
        " provsnap.window"
    )


def test_another_version_of_a_derivation_is_not_checked_as_version_1() -> None:
    """A reader does not guess what a later version requires."""
    later = {**LICENSE_FILTER, "version": 2}
    value = _filtered(transform=later, recompute="pinned")
    assert type(RecordSet.model_validate(value).transform) is OtherTransform


@pytest.mark.parametrize(
    ("tiers", "weakest"),
    [
        (["exact"], "exact"),
        (["exact", "membership"], "membership"),
        (["dated", "membership", "exact"], "dated"),
        (["exact", "forward", "dated"], "forward"),
        (["forward", "forward"], "forward"),
    ],
)
def test_a_derived_record_set_has_the_weakest_tier(
    tiers: list[str], weakest: str
) -> None:
    """In the order exact, membership, dated, forward."""
    assert weakest_tier(tiers) == weakest


def test_the_weakest_tier_needs_tiers() -> None:
    """No input, or one that is not a tier, is a defect in the caller."""
    with raises_exactly(InternalError, "a derived record set has at least one input"):
        weakest_tier([])
    with raises_exactly(InternalError, "'rolling' is not a tier"):
        weakest_tier(["exact", "rolling"])


@pytest.mark.parametrize("value", ["provsnap.window", ["provsnap.window", 1], 1])
def test_a_transform_that_is_not_an_object_is_refused(value: object) -> None:
    """Anything but an object takes the general model, which refuses it."""
    with pytest.raises(ValidationError) as caught:
        TRANSFORM.validate_python(value)
    assert validation_message(caught.value, "transform") == (
        "transform: Input should be a valid dictionary or instance of OtherTransform"
    )

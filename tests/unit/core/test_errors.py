# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the typed error hierarchy in `provsnap._core.errors`.

Covers "Error Conditions" and "Exit Codes" in the lock specification
(`docs/spec/lock-v1.md`), and the conditions of provsnap's own that a run of
`lock` or `verify` meets.
"""

import ast
import copy
import json
import pickle
from pathlib import Path

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core import errors
from provsnap._core.errors import (
    CONDITIONS,
    RUN_ERRORS,
    Origin,
    ProvsnapError,
    exit_code,
)

FAMILIES = {
    errors.InternalError: ("internal", 1),
    errors.UsageError: ("usage", 2),
    errors.LicenseBlockedError: ("license_blocked", 3),
    errors.IntegrityError: ("integrity", 4),
    errors.DriftDetectedError: ("drift", 5),
    errors.UpstreamError: ("upstream", 6),
    errors.StoreError: ("store", 7),
    errors.RunInterruptedError: ("interrupted", 130),
    errors.DataError: ("data", 4),
}
"""Each family, with its code and its exit code when nothing more is known."""

FIXED = {
    errors.InvalidWindowError: ("date.invalid_window", 2),
    errors.RecipeTooLargeError: ("recipe.too_large", 2),
    errors.InvalidSelectionIdError: ("recipe.invalid_id", 2),
    errors.InvalidRecipeNameError: ("recipe.invalid_name", 2),
    errors.DuplicateSourceError: ("recipe.duplicate_source", 2),
    errors.InvalidPinError: ("recipe.invalid_pin", 2),
    errors.InvalidSelectionError: ("recipe.invalid_selection", 2),
    errors.InvalidRecipeError: ("recipe.invalid_structure", 2),
    errors.LockTooLargeError: ("lock.too_large", 2),
    errors.LockEncodingError: ("lock.invalid_encoding", 2),
    errors.LockJsonError: ("lock.invalid_json", 2),
    errors.UnsupportedLockVersionError: ("lock.unsupported_version", 2),
    errors.SnapshotIdMismatchError: ("lock.snapshot_id_mismatch", 4),
    errors.LicensingIdMismatchError: ("lock.licensing_id_mismatch", 4),
    errors.IndexLockMismatchError: ("index.lock_mismatch", 4),
    errors.LockStructureError: ("lock.invalid_structure", 2),
    errors.UnsafeNameError: ("lock.unsafe_name", 2),
    errors.UnknownSourceError: ("lock.unknown_source", 2),
    errors.UnknownTransformError: ("lock.unknown_transform", 2),
}
"""The nineteen conditions whose exit code is the same for user input, upstream,
and stored bytes."""

DATA = {
    errors.IntegerOutOfDomainError: "canonical.integer_out_of_domain",
    errors.FloatNotFiniteError: "canonical.float_not_finite",
    errors.InvalidUnicodeError: "canonical.invalid_unicode",
    errors.TypeMismatchError: "canonical.type_mismatch",
    errors.NullNotAllowedError: "canonical.null_not_allowed",
    errors.DateOutOfRangeError: "canonical.date_out_of_range",
    errors.DuplicateKeyError: "canonical.duplicate_key",
    errors.NestingTooDeepError: "canonical.nesting_too_deep",
    errors.MissingSchemaError: "schema.missing",
    errors.InvalidColumnNameError: "schema.invalid_name",
    errors.DuplicateColumnNameError: "schema.duplicate_name",
    errors.InvalidFieldError: "schema.invalid_field",
    errors.RoleRuleError: "schema.role_rule",
    errors.InvalidRecordIdError: "record.invalid_id",
    errors.DuplicateRecordIdError: "record.duplicate_id",
    errors.ColumnMismatchError: "record.column_mismatch",
    errors.InvalidRecordValueError: "record.invalid_value",
    errors.UnsortedIndexError: "index.unsorted",
    errors.InvalidDateError: "date.invalid",
    errors.InvalidSequenceCharacterError: "sequence.invalid_character",
    errors.EmptySequenceError: "sequence.empty",
    errors.InvalidGzipError: "artifact.gzip_invalid",
    errors.InvalidRegistryError: "registry.invalid",
}
"""The 23 data conditions, whose exit code follows the origin."""

RUN = {
    errors.InputFileRefusedError: ("input.file_refused", errors.UsageError, 2),
    errors.PlanOverCeilingError: ("plan.over_ceiling", errors.UsageError, 2),
    errors.PluginIdConflictError: ("plugin.id_conflict", errors.UsageError, 2),
    errors.PluginInvalidError: ("plugin.invalid", errors.UsageError, 2),
    errors.UnexpectedSnapshotIdError: (
        "verify.unexpected_id",
        errors.IntegrityError,
        4,
    ),
    errors.VerifyAbsentError: ("verify.absent", errors.DriftDetectedError, 5),
}
"""The six conditions of provsnap's own that a run meets, each with its code,
its one family, and its exit code."""

BY_ORIGIN = {
    Origin.USER_INPUT: 2,
    Origin.UPSTREAM: 6,
    Origin.STORED: 4,
    Origin.DECLARATION: 1,
}
"""The exit code of a data condition for each origin."""


def _all_subclasses(root: type[ProvsnapError]) -> set[type[ProvsnapError]]:
    found: set[type[ProvsnapError]] = set()
    pending = [root]
    while pending:
        for child in pending.pop().__subclasses__():
            found.add(child)
            pending.append(child)
    return found


def test_every_error_class_of_the_core_is_a_family_or_a_condition() -> None:
    """The core's hierarchy holds exactly the families and conditions listed here.

    Other layers, such as the network edge, define errors of their own in
    these families; the test over every code, with the network edge's tests,
    covers those.
    """
    expected = FAMILIES.keys() | FIXED.keys() | DATA.keys() | RUN.keys()
    found = {
        error
        for error in _all_subclasses(ProvsnapError)
        if error.__module__ == "provsnap._core.errors"
    }
    assert found == expected


@pytest.mark.parametrize(("error", "expected"), [*FAMILIES.items(), *FIXED.items()])
def test_each_class_has_its_code_and_exit_code(
    error: type[ProvsnapError], expected: tuple[str, int]
) -> None:
    """Every family and fixed condition has one code and one exit code."""
    assert (error.code, error.exit_code) == expected


@pytest.mark.parametrize(("error", "code"), DATA.items())
def test_each_data_condition_is_a_data_error(
    error: type[ProvsnapError], code: str
) -> None:
    """A data condition sits in the data family and keeps its exit code."""
    assert error.code == code
    assert issubclass(error, errors.DataError)
    assert "exit_code" not in vars(error)


def test_each_fixed_condition_belongs_to_one_family() -> None:
    """A fixed condition inherits its exit code from its one family."""
    for condition in FIXED:
        (family,) = [family for family in FAMILIES if issubclass(condition, family)]
        assert family is not errors.DataError
        assert "exit_code" not in vars(condition)


def test_the_codes_are_distinct() -> None:
    """No two classes share a code."""
    classes = [ProvsnapError, *FAMILIES, *FIXED, *DATA, *RUN]
    codes = [error.code for error in classes]
    assert len(set(codes)) == len(codes)


def test_the_root_is_an_internal_error_by_default() -> None:
    """The root has its own code and the internal exit code."""
    assert (ProvsnapError.code, ProvsnapError.exit_code) == ("error", 1)


def test_the_registry_holds_every_condition_by_its_code() -> None:
    """`CONDITIONS` maps each of the 42 codes to its class, and no other."""
    expected: dict[str, type[ProvsnapError]] = {
        code: error for error, (code, _) in FIXED.items()
    }
    expected |= {code: error for error, code in DATA.items()}
    assert expected == CONDITIONS
    assert len(CONDITIONS) == 42


def test_the_conditions_are_those_the_vectors_name() -> None:
    """The condition codes are exactly the codes that rejected vectors name.

    The vector file exercises every condition of "Error Conditions" in the lock
    specification, so this ties the hierarchy to the specification's list.
    """
    vectors = Path(__file__).resolve().parents[3] / "docs/spec/lock-v1-vectors.json"
    document = json.loads(vectors.read_text(encoding="ascii"))
    named = {
        vector["error"] for vector in document["vectors"] if vector.get("rejected")
    }
    assert set(CONDITIONS) == named


@pytest.mark.parametrize("condition", [*DATA, errors.DataError])
@pytest.mark.parametrize(("origin", "code"), BY_ORIGIN.items())
def test_a_data_condition_exits_by_its_origin(
    condition: type[ProvsnapError], origin: Origin, code: int
) -> None:
    """2 for the user's input, 6 upstream, 4 stored, 1 provsnap's own.

    The data family itself exits the same way as each of its conditions.
    """
    assert exit_code(condition("x"), origin) == code


def test_an_invalid_registry_exits_as_its_origin_says() -> None:
    """A user's registry is user input, and provsnap's own is a defect."""
    error = errors.InvalidRegistryError("x")
    assert CONDITIONS["registry.invalid"] is errors.InvalidRegistryError
    assert isinstance(error, errors.DataError)
    assert exit_code(error, Origin.USER_INPUT) == 2
    assert exit_code(error, Origin.DECLARATION) == 1


@pytest.mark.parametrize(
    ("condition", "code"), [(condition, code) for condition, (_, code) in FIXED.items()]
)
@pytest.mark.parametrize(
    "origin", [origin for origin in Origin if origin is not Origin.DECLARATION]
)
def test_a_fixed_condition_keeps_its_exit_code(
    condition: type[ProvsnapError], code: int, origin: Origin
) -> None:
    """The first three origins change nothing for a fixed condition."""
    assert not issubclass(condition, errors.DataError)
    assert exit_code(condition("x"), origin) == code


@pytest.mark.parametrize(
    ("family", "code"),
    [(ProvsnapError, 1)]
    + [
        (family, code)
        for family, (_, code) in FAMILIES.items()
        if family is not errors.DataError
    ],
)
@pytest.mark.parametrize("origin", Origin)
def test_a_family_keeps_its_exit_code_with_every_origin(
    family: type[ProvsnapError], code: int, origin: Origin
) -> None:
    """A family that is no condition is no defect, even with provsnap's input.

    An interrupt stays 130, a store failure 7, an upstream failure 6, drift 5,
    and a license block 3: the rule that makes provsnap's own input a defect
    binds the conditions only.
    """
    assert family.code not in CONDITIONS
    assert exit_code(family("x"), origin) == code


@pytest.mark.parametrize("condition", list(CONDITIONS.values()))
def test_a_rejection_of_provsnaps_own_input_is_a_defect(
    condition: type[ProvsnapError],
) -> None:
    """Exit code 1 for every condition, the fixed ones included."""
    assert exit_code(condition("x"), Origin.DECLARATION) == 1


def test_the_origins_are_those_of_the_specification() -> None:
    """The four origins of the specification, by its names for them."""
    assert [origin.value for origin in Origin] == [
        "user_input",
        "upstream",
        "stored",
        "provsnap",
    ]


def test_the_run_errors_are_the_six_of_provsnap() -> None:
    """`RUN_ERRORS` maps each of the six codes to its class, apart from `CONDITIONS`.

    They are provsnap's own conditions, not the lock specification's, so the
    registry of the 42 conditions never holds one.
    """
    assert {code: error for error, (code, _, _) in RUN.items()} == RUN_ERRORS
    assert len(RUN_ERRORS) == 6
    assert RUN_ERRORS.keys().isdisjoint(CONDITIONS)


@pytest.mark.parametrize(("error", "expected"), RUN.items())
def test_each_run_error_has_one_family_and_its_exit_code(
    error: type[ProvsnapError],
    expected: tuple[str, type[ProvsnapError], int],
) -> None:
    """A run error is a direct child of its family, and inherits its exit code."""
    code, family, exit_status = expected
    assert error.code == code
    assert error.__mro__[1] is family
    assert error.exit_code == exit_status
    assert "exit_code" not in vars(error)
    assert not issubclass(error, errors.DataError)


@pytest.mark.parametrize(("error", "expected"), RUN.items())
@pytest.mark.parametrize("origin", Origin)
def test_a_run_error_keeps_its_exit_code_with_every_origin(
    error: type[ProvsnapError],
    expected: tuple[str, type[ProvsnapError], int],
    origin: Origin,
) -> None:
    """No origin changes a run error's exit code: it is no condition of a lock."""
    assert exit_code(error("x"), origin) == expected[2]


def test_exit_code_takes_an_error_and_an_origin() -> None:
    """Anything else is a defect in the caller."""
    message = "exit_code takes a ProvsnapError and an Origin"
    with raises_exactly(errors.InternalError, message):
        exit_code(untyped(ValueError("x")), Origin.STORED)
    with raises_exactly(errors.InternalError, message):
        exit_code(errors.TypeMismatchError("x"), untyped("stored"))


def test_an_error_keeps_its_message() -> None:
    """The message is the only argument and is the error's text."""
    error = errors.TypeMismatchError("expected bytes, not str")
    assert str(error) == "expected bytes, not str"
    assert error.args == ("expected bytes, not str",)


@pytest.mark.parametrize("condition", [*DATA, errors.DataError])
def test_a_data_error_starts_with_no_origin(condition: type[errors.DataError]) -> None:
    """The pure core raises a data error without knowing where its data came from."""
    assert condition("x").origin is None


@pytest.mark.parametrize("origin", Origin)
def test_an_origin_can_be_attached_once(origin: Origin) -> None:
    """The boundary that knows the origin attaches it, and gets the error back."""
    error = errors.InvalidGzipError("x")
    assert error.attach_origin(origin) is error
    assert error.origin is origin


@pytest.mark.parametrize("origin", Origin)
def test_attaching_the_same_origin_again_changes_nothing(origin: Origin) -> None:
    """A boundary need not know whether an inner one already attached it."""
    error = errors.TypeMismatchError("x").attach_origin(origin)
    assert error.attach_origin(origin) is error
    assert error.origin is origin


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        (
            Origin.UPSTREAM,
            Origin.STORED,
            "a data error from upstream cannot be given the origin stored",
        ),
        (
            Origin.STORED,
            Origin.UPSTREAM,
            "a data error from stored cannot be given the origin upstream",
        ),
        (
            Origin.USER_INPUT,
            Origin.DECLARATION,
            "a data error from user_input cannot be given the origin provsnap",
        ),
    ],
)
def test_attaching_another_origin_is_misuse(
    first: Origin, second: Origin, message: str
) -> None:
    """A second origin would change the error's exit code, so it is a defect."""
    error = errors.InvalidGzipError("x").attach_origin(first)
    with raises_exactly(errors.InternalError, message):
        error.attach_origin(second)
    assert error.origin is first


def test_an_origin_must_be_an_origin() -> None:
    """A string that names an origin is not one."""
    error = errors.InvalidGzipError("x")
    with raises_exactly(errors.InternalError, "attach_origin takes an Origin"):
        error.attach_origin(untyped("upstream"))
    assert error.origin is None


@pytest.mark.parametrize(("origin", "code"), BY_ORIGIN.items())
def test_a_data_error_with_its_origin_exits_by_it(origin: Origin, code: int) -> None:
    """Given the origin it carries, a data error exits as that origin says."""
    error = errors.InvalidGzipError("x").attach_origin(origin)
    assert exit_code(error, origin) == code


@pytest.mark.parametrize(
    ("carried", "given", "message"),
    [
        (
            Origin.UPSTREAM,
            Origin.USER_INPUT,
            "exit_code was given the origin user_input for a data error from upstream",
        ),
        (
            Origin.STORED,
            Origin.DECLARATION,
            "exit_code was given the origin provsnap for a data error from stored",
        ),
    ],
)
def test_exit_code_refuses_an_origin_that_disagrees(
    carried: Origin, given: Origin, message: str
) -> None:
    """The origin a data error carries and the one passed cannot differ."""
    error = errors.InvalidGzipError("x").attach_origin(carried)
    with raises_exactly(errors.InternalError, message):
        exit_code(error, given)


def test_an_origin_survives_a_copy() -> None:
    """A copied or pickled data error keeps its origin and its message."""
    error = errors.InvalidGzipError("truncated").attach_origin(Origin.UPSTREAM)
    for clone in (copy.copy(error), pickle.loads(pickle.dumps(error))):  # noqa: S301 - the bytes were pickled by this test
        assert type(clone) is errors.InvalidGzipError
        assert str(clone) == "truncated"
        assert clone.origin is Origin.UPSTREAM


def test_an_upstream_error_carries_no_status_unless_given_one() -> None:
    """An upstream error that reports no answer of a host has no status."""
    assert errors.UpstreamError("x").status is None
    assert errors.UpstreamError("x", status=None).status is None


@pytest.mark.parametrize("status", [100, 204, 404, 599])
def test_an_upstream_error_carries_the_status_it_is_given(status: int) -> None:
    """The status is data beside the message, which stays the only argument."""
    error = errors.UpstreamError("the file is gone", status=status)
    assert error.status == status
    assert str(error) == "the file is gone"
    assert error.args == ("the file is gone",)


@pytest.mark.parametrize(
    "status",
    [99, 600, 0, -404, untyped(value=True), untyped(404.0), untyped("404")],
    ids=["99", "600", "zero", "negative", "bool", "float", "text"],
)
def test_a_status_that_is_no_http_status_is_misuse(status: int) -> None:
    """Only an `int` from 100 to 599 is a status, as a response states one."""
    with raises_exactly(
        errors.InternalError,
        "an upstream error's status is an int from 100 to 599, or None",
    ):
        errors.UpstreamError("x", status=status)


def test_a_status_survives_a_copy() -> None:
    """A copied or pickled upstream error keeps its status and its message."""
    error = errors.UpstreamError("gone", status=410)
    for clone in (copy.copy(error), pickle.loads(pickle.dumps(error))):  # noqa: S301 - the bytes were pickled by this test
        assert type(clone) is errors.UpstreamError
        assert str(clone) == "gone"
        assert clone.status == 410


def test_the_pure_core_never_sets_a_status() -> None:
    """Only the code that read an answer of a host gives an error its status.

    No module of the pure core passes `status` to an upstream error, or
    touches the attribute behind it.
    """
    core = Path(__file__).resolve().parents[3] / "src/provsnap/_core"
    found = [
        f"{path.name}:{node.lineno}"
        for path in sorted(core.glob("*.py"))
        if path.name != "errors.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Attribute) and node.attr == "_status")
        or (
            isinstance(node, ast.Call)
            and any(keyword.arg == "status" for keyword in node.keywords)
        )
    ]
    assert found == []


def test_the_pure_core_never_attaches_an_origin() -> None:
    """Only the code that knows where data came from attaches its origin.

    No module of the pure core but the one that defines the method calls it,
    or sets the attribute behind it.
    """
    core = Path(__file__).resolve().parents[3] / "src/provsnap/_core"
    found = [
        f"{path.name}:{node.lineno}"
        for path in sorted(core.glob("*.py"))
        if path.name != "errors.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in {"attach_origin", "_origin"}
    ]
    assert found == []

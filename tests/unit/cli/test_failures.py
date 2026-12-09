# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for what the tool reports of a failure, `provsnap.cli.failures`.

The groups here go through the engine's own conversion, `one_error`, on an
event loop of each backend, so that the cause a test reads is the cause a
run raises. That cause is redacted: an interrupt, an exit, and a
cancellation are made bare, and a stand-in replaces each exception that is
not provsnap's. Only a
cancellation is caught from a real cancel scope, since trio gives its
cancellation no public constructor.
"""

import anyio
import anyio.lowlevel
import pytest

from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    DriftDetectedError,
    IntegrityError,
    InternalError,
    InvalidRegistryError,
    LicenseBlockedError,
    Origin,
    ProvsnapError,
    RunInterruptedError,
    StoreError,
    UpstreamError,
    UsageError,
)
from provsnap._engine.groups import one_error
from provsnap._net.errors import SettingUnusableError
from provsnap.cli.failures import (
    CANCELED_MESSAGE,
    EXITED_MESSAGE,
    INTERRUPTED_MESSAGE,
    Failure,
    exit_status,
    failure_of,
    member_codes,
)

CANARY = "canary-6f1d2c secret token"
"""Text that no report may hold, in a member that is not provsnap's."""

FOREIGN_SHOWN = (
    "an exception that is not provsnap's: ValueError, from the module builtins"
)
"""What a `ValueError` shows as: the stand-in, which holds none of its text."""


async def _a_cancellation() -> BaseException:
    caught: list[BaseException] = []
    with anyio.CancelScope() as scope:
        scope.cancel()
        try:
            await anyio.lowlevel.checkpoint()
        except anyio.get_cancelled_exc_class() as cancellation:
            caught.append(cancellation)
            raise
    return caught[0]


def _shows_no_canary(failure: Failure) -> None:
    assert CANARY not in failure.message
    assert all(CANARY not in code for code in failure.members)


@pytest.mark.parametrize(
    ("error", "code", "status"),
    [
        (InternalError("a defect"), "internal", 1),
        (UsageError("a bad flag"), "usage", 2),
        (SettingUnusableError("a bad setting"), "env.setting_unusable", 2),
        (LicenseBlockedError("a blocked license"), "license_blocked", 3),
        (IntegrityError("a digest differs"), "integrity", 4),
        (DriftDetectedError("upstream moved"), "drift", 5),
        (UpstreamError("the host failed", status=503), "upstream", 6),
        (StoreError("the disk is full"), "store", 7),
        (RunInterruptedError("the run was stopped"), "interrupted", 130),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_each_family_shows_its_code_message_and_exit_status(
    error: ProvsnapError, code: str, status: int
) -> None:
    """A provsnap error that is no group's shows as itself, with no members."""
    assert failure_of(error) == Failure(
        code=code, message=str(error), members=(), exit_status=status
    )


@pytest.mark.parametrize(
    ("origin", "status"),
    [
        (Origin.USER_INPUT, 2),
        (Origin.UPSTREAM, 6),
        (Origin.STORED, 4),
        (Origin.DECLARATION, 1),
    ],
    ids=lambda value: value.value if isinstance(value, Origin) else None,
)
def test_a_data_error_exits_by_its_origin(origin: Origin, status: int) -> None:
    """The origin that the error carries decides its exit status."""
    error = DataError("a field breaks a rule").attach_origin(origin)
    assert failure_of(error) == Failure(
        code="data", message="a field breaks a rule", members=(), exit_status=status
    )


def test_a_data_error_without_an_origin_stands_with_the_internal_errors() -> None:
    """With no origin, it exits as the order ranks it: with the internal errors."""
    assert exit_status(DataError("a field breaks a rule")) == InternalError.exit_code


def test_an_interrupt_shows_as_interrupted_and_exits_130() -> None:
    """A Ctrl-C is no defect, and none of its own text is shown."""
    assert failure_of(KeyboardInterrupt(CANARY)) == Failure(
        code="interrupted", message=INTERRUPTED_MESSAGE, members=(), exit_status=130
    )


@pytest.mark.parametrize(
    ("raised", "status"),
    [
        (SystemExit(), 0),
        (SystemExit(None), 0),
        (SystemExit(0), 0),
        (SystemExit(3), 3),
        (SystemExit(CANARY), 1),
        (SystemExit(256), 0),
        (SystemExit(258), 2),
        (SystemExit(-1), 255),
        (SystemExit(True), 1),  # noqa: FBT003 - a bool as the code is the case
        (SystemExit(False), 0),  # noqa: FBT003 - a bool as the code is the case
    ],
    ids=[
        "bare",
        "none",
        "zero",
        "three",
        "text",
        "256",
        "258",
        "minus-one",
        "true",
        "false",
    ],
)
def test_an_exit_passes_its_status_through(raised: SystemExit, status: int) -> None:
    """A `SystemExit` shows as `exit`, with Python's status for its code."""
    failure = failure_of(raised)
    assert failure == Failure(
        code="exit", message=EXITED_MESSAGE, members=(), exit_status=status
    )
    _shows_no_canary(failure)


def test_an_exception_that_is_not_provsnap_s_shows_as_its_stand_in() -> None:
    """Its class and module, none of its text, and exit 1."""
    failure = failure_of(ValueError(CANARY))
    assert failure == Failure(
        code="internal", message=FOREIGN_SHOWN, members=(), exit_status=1
    )
    _shows_no_canary(failure)


def test_a_cause_that_is_no_group_gives_no_members() -> None:
    """Only a group in the cause has members."""
    error = StoreError("the disk is full")
    error.__cause__ = ValueError(CANARY)
    assert member_codes(error) == ()
    assert failure_of(error).members == ()


@pytest.mark.anyio
async def test_a_cancellation_shows_as_canceled() -> None:
    """A cancellation is no defect, though it exits 1 as any failure would."""
    cancellation = await _a_cancellation()
    assert failure_of(cancellation) == Failure(
        code="canceled", message=CANCELED_MESSAGE, members=(), exit_status=1
    )


@pytest.mark.anyio
async def test_an_interrupt_never_hides_an_integrity_alarm() -> None:
    """A group of an interrupt and an integrity error exits 130 and shows both."""
    group = BaseExceptionGroup(
        "raised together", [IntegrityError("the blob differs"), KeyboardInterrupt()]
    )
    failure = failure_of(one_error(group))
    assert failure == Failure(
        code="interrupted",
        message=INTERRUPTED_MESSAGE,
        members=("interrupted", "integrity"),
        exit_status=130,
    )


@pytest.mark.anyio
async def test_the_members_follow_the_order_with_the_cancellations_last() -> None:
    """Every leaf of every nested group, ranked, by its code alone."""
    cancellation = await _a_cancellation()
    upstream_data = DataError("a fetched field breaks a rule").attach_origin(
        Origin.UPSTREAM
    )
    group = BaseExceptionGroup(
        "raised together",
        [
            cancellation,
            DriftDetectedError("upstream moved"),
            StoreError("the disk is full"),
            ValueError(CANARY),
            BaseExceptionGroup("nested", [UsageError("a bad flag"), upstream_data]),
            SystemExit(4),
            LicenseBlockedError("a blocked license"),
        ],
    )
    failure = failure_of(one_error(group))
    assert failure == Failure(
        code="exit",
        message=EXITED_MESSAGE,
        members=(
            "exit",
            "license_blocked",
            "usage",
            "data",
            "store",
            "internal",
            "drift",
            "canceled",
        ),
        exit_status=4,
    )
    _shows_no_canary(failure)


@pytest.mark.anyio
async def test_a_data_error_in_a_group_exits_by_its_origin() -> None:
    """The copy that is raised keeps the origin, and with it the exit status."""
    stored = DataError("a stored field breaks a rule").attach_origin(Origin.STORED)
    group = BaseExceptionGroup(
        "raised together", [StoreError("the disk is full"), stored]
    )
    failure = failure_of(one_error(group))
    assert failure == Failure(
        code="data",
        message="a stored field breaks a rule",
        members=("data", "store"),
        exit_status=4,
    )


@pytest.mark.anyio
async def test_a_group_of_cancellations_alone_shows_as_canceled() -> None:
    """The conversion gives the first cancellation back, with no cause."""
    group = BaseExceptionGroup(
        "raised together", [await _a_cancellation(), await _a_cancellation()]
    )
    assert failure_of(one_error(group)) == Failure(
        code="canceled", message=CANCELED_MESSAGE, members=(), exit_status=1
    )


@pytest.mark.anyio
async def test_a_foreign_exception_first_in_a_group_shows_as_its_stand_in() -> None:
    """The one error is the stand-in, and every member is shown by its code."""
    group = BaseExceptionGroup(
        "raised together", [DriftDetectedError("upstream moved"), ValueError(CANARY)]
    )
    failure = failure_of(one_error(group))
    assert failure == Failure(
        code="internal",
        message=FOREIGN_SHOWN,
        members=("internal", "drift"),
        exit_status=1,
    )
    _shows_no_canary(failure)


def test_an_exit_status_is_a_plain_integer() -> None:
    """A bool's status is reported as the integer that the process exits with."""
    status = failure_of(SystemExit(True)).exit_status  # noqa: FBT003 - the case
    assert type(status) is int


def test_a_generator_exit_shows_as_its_stand_in() -> None:
    """It is no cancellation."""
    failure = failure_of(GeneratorExit(CANARY))
    assert failure == Failure(
        code="internal",
        message=(
            "an exception that is not provsnap's: GeneratorExit, from the module"
            " builtins"
        ),
        members=(),
        exit_status=1,
    )


def test_a_group_that_was_not_converted_is_read_as_the_conversion_reads_it() -> None:
    """Its first member is the one error, and every member is listed."""
    group = ExceptionGroup(
        "raised together", [StoreError("the disk is full"), IntegrityError("differs")]
    )
    assert failure_of(group) == Failure(
        code="integrity",
        message="differs",
        members=("integrity", "store"),
        exit_status=4,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "beside",
    [
        InvalidRegistryError("the registry is malformed").attach_origin(
            Origin.DECLARATION
        ),
        ColumnMismatchError("a column is missing"),
    ],
    ids=["registry-from-provsnap", "data-without-origin"],
)
async def test_a_foreign_member_follows_a_provsnap_error_at_its_place(
    beside: DataError,
) -> None:
    """Both stand at place 7, and provsnap's error comes first, as the one error."""
    group = BaseExceptionGroup("raised together", [ValueError(CANARY), beside])
    failure = failure_of(one_error(group))
    assert failure == Failure(
        code=beside.code,
        message=str(beside),
        members=(beside.code, "internal"),
        exit_status=1,
    )
    _shows_no_canary(failure)

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for one error out of a group, `provsnap._engine.groups` (ADR 0070).

Each test runs on an event loop of each backend, because the conversion
reads the cancellation class of the loop it runs on. A group's members are
built here, and only a cancellation is caught from a real cancel scope,
since trio gives its cancellation no public constructor.
"""

import base64
import importlib
import itertools
import pkgutil
import traceback
import urllib.parse
from collections.abc import Sequence
from enum import IntEnum
from typing import NoReturn

import anyio
import anyio.lowlevel
import pytest
from exact_errors import raises_exactly, untyped

import provsnap
from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    DriftDetectedError,
    IntegrityError,
    InternalError,
    InvalidGzipError,
    InvalidRegistryError,
    LicenseBlockedError,
    Origin,
    ProvsnapError,
    RunInterruptedError,
    StoreError,
    UsageError,
)
from provsnap._engine.groups import (
    CONVERSION_FAILED,
    GROUP_MESSAGE,
    one_error,
    ranked_members,
)
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    HostLockUnusableError,
    PhaseTimeoutError,
    RedactedUrl,
)

pytestmark = pytest.mark.anyio

CANARY = "pvk_live_7Hq2ZsX9cA4mW1eR8tYb"
"""A secret shaped like an API key, which must never be shown."""

SECRET_URL = f"https://data.rcsb.org/rest/v1/core/entry/4HHB?api_key={CANARY}"
"""A URL with a query that holds the canary."""


def _raise(error: BaseException) -> NoReturn:
    raise error


def _stand_in_message(kind: type[BaseException]) -> str:
    return (
        f"an exception that is not provsnap's: {kind.__qualname__}, from the"
        f" module {kind.__module__}"
    )


def _one_per_place() -> list[BaseException]:
    # One member of each place of the order, first to last.
    return [
        KeyboardInterrupt(),
        IntegrityError("a hash does not match"),
        LicenseBlockedError("the license gate blocked the run"),
        UsageError("the rate is not a number"),
        ConnectFailedError("no connection"),
        HostLockUnusableError("the lock directory is not the user's own"),
        InternalError("a defect"),
        DriftDetectedError("upstream changed"),
    ]


def _expect(error: BaseException, expected: BaseException) -> None:
    # The error is a copy of the expected member: its class and message.
    assert type(error) is type(expected)
    assert str(error) == str(expected)


async def _a_cancellation(reason: str | None = None) -> BaseException:
    caught: list[BaseException] = []
    with anyio.CancelScope() as scope:
        scope.cancel(reason)
        try:
            await anyio.lowlevel.checkpoint()
        except anyio.get_cancelled_exc_class() as cancellation:
            caught.append(cancellation)
            raise
    return caught[0]


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for member in error.exceptions for leaf in _leaves(member)]
    return [error]


def _group(members: Sequence[BaseException]) -> BaseExceptionGroup[BaseException]:
    return BaseExceptionGroup("unhandled errors in a TaskGroup", list(members))


@pytest.mark.parametrize("first", range(8))
async def test_the_first_place_that_a_group_holds_is_raised(first: int) -> None:
    """A group with a member of each place from one on gives that place's member.

    The members are listed last place first, so that the group's own order
    never decides.
    """
    members = _one_per_place()[first:]
    _expect(one_error(_group(members[::-1])), members[0])


async def test_an_interrupt_stands_before_an_integrity_alarm() -> None:
    """A `KeyboardInterrupt` beside an integrity failure stays a `KeyboardInterrupt`."""
    error = one_error(
        _group([IntegrityError("a hash does not match"), KeyboardInterrupt()])
    )
    assert type(error) is KeyboardInterrupt


async def test_provsnap_s_interrupt_stands_before_a_keyboard_interrupt() -> None:
    """Of the two interrupts, provsnap's own stands first, as in any tie."""
    error = one_error(_group([KeyboardInterrupt(), RunInterruptedError("stopped")]))
    with raises_exactly(RunInterruptedError, "stopped"):
        _raise(error)


async def test_a_system_exit_stands_after_an_interrupt_and_before_the_rest() -> None:
    """A `SystemExit` keeps its exit status, and only an interrupt stands before it."""
    error = one_error(_group([IntegrityError("a hash does not match"), SystemExit(3)]))
    assert type(error) is SystemExit
    assert error.code == 3
    error = one_error(_group([SystemExit(3), KeyboardInterrupt()]))
    assert type(error) is KeyboardInterrupt


async def test_a_nested_group_is_ranked_by_its_leaves() -> None:
    """An integrity failure two groups down stands before an upstream failure."""
    group = _group(
        [
            ConnectFailedError("no connection"),
            ExceptionGroup(
                "inner",
                [
                    StoreError("the disk is full"),
                    ExceptionGroup("deeper", [IntegrityError("a hash does not match")]),
                ],
            ),
        ]
    )
    with raises_exactly(IntegrityError, "a hash does not match"):
        _raise(one_error(group))


async def test_a_group_with_an_interrupt_deep_inside_is_ranked_by_it() -> None:
    """A `BaseExceptionGroup` nested in a group still ranks the interrupt it holds."""
    inner = BaseExceptionGroup("inner", [KeyboardInterrupt()])
    error = one_error(_group([IntegrityError("a hash does not match"), inner]))
    assert type(error) is KeyboardInterrupt


@pytest.mark.parametrize(
    ("origin", "before", "after"),
    [
        (
            Origin.STORED,
            RunInterruptedError("stopped"),
            LicenseBlockedError("blocked"),
        ),
        (
            Origin.USER_INPUT,
            LicenseBlockedError("blocked"),
            ConnectFailedError("no connection"),
        ),
        (
            Origin.UPSTREAM,
            UsageError("the rate is not a number"),
            StoreError("the disk is full"),
        ),
        (
            Origin.DECLARATION,
            StoreError("the disk is full"),
            DriftDetectedError("upstream changed"),
        ),
    ],
)
async def test_a_data_error_stands_with_the_family_of_its_origin(
    origin: Origin, before: ProvsnapError, after: ProvsnapError
) -> None:
    """A data error stands after the place before its origin's and before the next.

    Stored bytes stand with integrity, the user's input with usage, fetched
    bytes with upstream, and provsnap's own declarations with internal.
    """
    data = InvalidGzipError("the gzip stream is truncated").attach_origin(origin)
    error = one_error(_group([after, data]))
    with raises_exactly(InvalidGzipError, "the gzip stream is truncated"):
        _raise(error)
    assert isinstance(error, InvalidGzipError)
    assert error.origin is origin
    _expect(one_error(_group([data, before])), before)


async def test_a_data_error_with_no_origin_stands_with_internal() -> None:
    """Without an origin, a data error stands at the place of a defect, after store."""
    data = InvalidGzipError("the gzip stream is truncated")
    with raises_exactly(StoreError, "the disk is full"):
        _raise(one_error(_group([data, StoreError("the disk is full")])))
    with raises_exactly(InvalidGzipError, "the gzip stream is truncated"):
        _raise(one_error(_group([DriftDetectedError("upstream changed"), data])))


async def test_drift_stands_only_when_nothing_failed() -> None:
    """Drift beside a defect gives the defect, and drift alone gives drift."""
    drift = DriftDetectedError("upstream changed")
    with raises_exactly(InternalError, "a defect"):
        _raise(one_error(_group([drift, InternalError("a defect")])))
    with raises_exactly(DriftDetectedError, "upstream changed"):
        _raise(one_error(_group([drift])))


async def test_a_tie_puts_provsnap_s_errors_before_the_others() -> None:
    """At the internal place, provsnap's error stands before one that is not.

    Its message sorts after the stand-in's, so only that rule can choose it.
    """
    group = _group([RuntimeError("boom"), InternalError("zz a defect")])
    with raises_exactly(InternalError, "zz a defect"):
        _raise(one_error(group))


async def test_a_tie_then_puts_the_code_that_sorts_first() -> None:
    """Of two upstream errors, `net.connect_failed` stands before `net.timeout`."""
    timeout = PhaseTimeoutError("a phase timed out")
    connect = ConnectFailedError("zz no connection")
    for members in ([timeout, connect], [connect, timeout]):
        with raises_exactly(ConnectFailedError, "zz no connection"):
            _raise(one_error(_group(members)))


async def test_a_tie_then_puts_the_message_that_sorts_first() -> None:
    """Of two errors with one code, the one whose message sorts first stands."""
    first = ConnectFailedError("a: no connection to the first host")
    second = ConnectFailedError("b: no connection to the second host")
    for members in ([first, second], [second, first]):
        with raises_exactly(ConnectFailedError, "a: no connection to the first host"):
            _raise(one_error(_group(members)))


async def test_the_order_of_a_group_s_members_never_decides() -> None:
    """Every order of one group's members gives the same error.

    Two members share the store's place, and `env.host_lock_unusable` sorts
    before `store`.
    """
    members: list[BaseException] = [
        RuntimeError("boom"),
        InternalError("a defect"),
        InvalidGzipError("the gzip stream is truncated"),
        StoreError("the disk is full"),
        HostLockUnusableError("the lock directory is not the user's own"),
    ]
    for order in itertools.permutations(members):
        with raises_exactly(
            HostLockUnusableError, "the lock directory is not the user's own"
        ):
            _raise(one_error(_group(order)))


async def test_an_exception_of_another_kind_stands_with_internal() -> None:
    """A `BaseException` that is neither an interrupt nor an exit stands at place 7."""

    class Halt(BaseException):
        """An exception of a plugin's own kind."""

    with raises_exactly(StoreError, "the disk is full"):
        _raise(one_error(_group([Halt(), StoreError("the disk is full")])))
    with raises_exactly(InternalError, _stand_in_message(Halt)):
        _raise(one_error(_group([Halt()])))


async def test_a_group_of_cancellations_stays_a_cancellation() -> None:
    """With nothing but cancellations, the first comes back as it is, with no cause."""
    first, second = await _a_cancellation(), await _a_cancellation()
    error = one_error(_group([first, second]))
    assert error is first
    assert error.__cause__ is None
    assert one_error(_group([_group([first]), second])) is first


async def test_a_cancellation_is_not_ranked() -> None:
    """Beside a cancellation, drift still stands, and so does any failure."""
    cancellation = await _a_cancellation()
    with raises_exactly(DriftDetectedError, "upstream changed"):
        _raise(
            one_error(_group([cancellation, DriftDetectedError("upstream changed")]))
        )
    error = one_error(_group([cancellation, ConnectFailedError("no connection")]))
    assert type(error) is ConnectFailedError
    assert error.__cause__ is not None
    bare, kept = _leaves(error.__cause__)
    assert type(bare) is type(cancellation)
    assert bare is not cancellation
    assert type(kept) is ConnectFailedError


async def test_the_error_is_a_copy_whose_cause_is_the_group() -> None:
    """The member itself stays in the cause, and the copy keeps every attribute."""
    origin_cause = ValueError("the member's own cause")
    member = CircuitOpenError(
        "the breaker of pubchem is open",
        opened_by="net.timeout",
        url=RedactedUrl("https://pubchem.ncbi.nlm.nih.gov/rest/pug?q=REDACTED"),
        attempts_used=4,
        library_error="ReadTimeout",
    )
    member.__cause__ = origin_cause
    member.add_note("a note")
    other = StoreError("the disk is full")
    group = _group([other, member])
    error = one_error(group)
    assert isinstance(error, CircuitOpenError)
    assert error is not member
    assert (error.opened_by, error.url, error.attempts_used, error.library_error) == (
        member.opened_by,
        member.url,
        member.attempts_used,
        member.library_error,
    )
    assert error.__notes__ == ["a note"]
    error.add_note("a later note")
    assert member.__notes__ == ["a note"]
    assert error.__context__ is None
    assert error.__suppress_context__
    cause = error.__cause__
    assert type(cause) is ExceptionGroup
    assert cause.message == GROUP_MESSAGE
    assert _leaves(cause) == [other, member]
    assert cause.exceptions[1] is member
    assert member.__cause__ is origin_cause


async def test_the_cause_keeps_the_nesting_of_the_group() -> None:
    """Each group of the cause keeps its members, in order, under the fixed message."""
    inner = ExceptionGroup("inner", [StoreError("the disk is full")])
    group = _group([ConnectFailedError("no connection"), inner])
    cause = one_error(group).__cause__
    assert isinstance(cause, ExceptionGroup)
    assert [type(member) for member in cause.exceptions] == [
        ConnectFailedError,
        ExceptionGroup,
    ]
    nested = cause.exceptions[1]
    assert isinstance(nested, ExceptionGroup)
    assert nested.message == GROUP_MESSAGE
    assert nested.exceptions == inner.exceptions


def _secret_forms() -> list[str]:
    forms = [CANARY, SECRET_URL]
    forms += [urllib.parse.quote(form, safe="") for form in forms]
    forms += [base64.b64encode(form.encode()).decode() for form in (CANARY, SECRET_URL)]
    return forms


def _foreign() -> RuntimeError:
    # An exception that is not provsnap's, whose text, notes, and chain all
    # hold the URL and the canary, and which was raised, so that it has a
    # traceback of its own.
    error = RuntimeError(f"GET {SECRET_URL} failed", CANARY)
    error.add_note(f"while fetching {SECRET_URL}")
    error.__cause__ = ValueError(f"the key {CANARY} was refused")
    try:
        raise error
    except RuntimeError as raised:
        return raised


@pytest.mark.parametrize("beside", [None, ConnectFailedError("no connection")])
async def test_a_member_that_is_not_provsnap_s_leaks_nothing(
    beside: ProvsnapError | None,
) -> None:
    """Neither the URL nor the canary appears in the error, its cause, or its traceback.

    Each is searched for raw, percent-encoded, and in base64. The member is
    the one raised, alone, and then stands behind an upstream error.
    """
    members: list[BaseException] = [_foreign()]
    if beside is not None:
        members.append(beside)
    error = one_error(_group(members))
    expected = (
        beside if beside is not None else InternalError(_stand_in_message(RuntimeError))
    )
    _expect(error, expected)
    assert error.__cause__ is not None
    shown = [
        str(error),
        repr(error),
        *(
            f"{leaf!s} {leaf!r} {getattr(leaf, '__notes__', '')}"
            for leaf in _leaves(error.__cause__)
        ),
        "".join(traceback.format_exception(error)),
    ]
    for text in shown:
        for form in _secret_forms():
            assert form not in text
    stand_in = _leaves(error.__cause__)[0]
    assert type(stand_in) is InternalError
    assert str(stand_in) == _stand_in_message(RuntimeError)
    assert stand_in.__cause__ is None
    assert stand_in.__context__ is None
    assert stand_in.__traceback__ is None
    assert not hasattr(stand_in, "__notes__")


async def test_only_a_group_is_taken() -> None:
    """A single exception is a misuse of the conversion."""
    with raises_exactly(InternalError, "one_error takes an exception group"):
        one_error(untyped(StoreError("the disk is full")))


def _textless(kind: type[BaseException]) -> BaseException:
    # What the class holds when made with no arguments: no text of the
    # member it stands for. Trio's cancellation has no public constructor, so
    # it is made the same two steps that calling a class takes.
    bare = kind.__new__(kind)
    kind.__init__(bare)
    return bare


def _shown_text(error: BaseException) -> str:
    # Everything that printing the error and its chain shows.
    return "".join(traceback.format_exception(error))


async def test_an_interrupt_an_exit_and_a_cancellation_keep_their_class() -> None:
    """In the cause they are new instances of their own class, with no text.

    A `SystemExit` keeps an integer exit status and no other. The members are
    given the canary as their text, and the cancellation as its reason. The
    interrupt is the error returned, a copy with its own text, as the order
    raises it, and the new instance that the cause holds has none.
    """
    cancellation = await _a_cancellation(reason=f"stopped for {SECRET_URL}")
    members: list[BaseException] = [
        KeyboardInterrupt(CANARY),
        SystemExit(3),
        SystemExit(f"exit for {SECRET_URL}"),
        cancellation,
        StoreError("the disk is full"),
    ]
    error = one_error(_group(members))
    assert type(error) is KeyboardInterrupt
    cause = error.__cause__
    assert cause is not None
    leaves = _leaves(cause)
    assert [type(leaf) for leaf in leaves] == [type(member) for member in members]
    for leaf, member in zip(leaves[:4], members[:4], strict=True):
        assert leaf is not member
        assert vars(leaf) == {}
        assert str(leaf) == str(_textless(type(member)))
        assert leaf.args == _textless(type(member)).args
    status, stated = leaves[1], leaves[2]
    assert isinstance(status, SystemExit)
    assert isinstance(stated, SystemExit)
    assert (status.code, stated.code) == (3, None)
    assert leaves[4] is members[4]
    for form in _secret_forms():
        assert form not in _shown_text(cause)


async def test_no_group_s_message_reaches_the_cause() -> None:
    """Every group of the cause takes the fixed message, whatever its own held.

    A nested group's message holds the URL with the canary, as a library's
    message may hold the host it failed on.
    """
    inner = ExceptionGroup(
        f"while fetching {SECRET_URL}", [ConnectFailedError("no connection")]
    )
    outer = BaseExceptionGroup(
        f"run for {CANARY}", [StoreError("the disk is full"), inner]
    )
    error = one_error(outer)
    cause = error.__cause__
    assert isinstance(cause, BaseExceptionGroup)
    groups = [
        cause,
        *(
            member
            for member in cause.exceptions
            if isinstance(member, BaseExceptionGroup)
        ),
    ]
    assert [group.message for group in groups] == [GROUP_MESSAGE, GROUP_MESSAGE]
    for form in _secret_forms():
        assert form not in _shown_text(error)


class _UncopyableError(StoreError):
    """An error that `copy.copy` cannot rebuild from its message alone."""

    def __init__(self, message: str, *, path: str) -> None:
        super().__init__(message)
        self.path = path


async def test_a_failed_conversion_gives_an_internal_error_alone() -> None:
    """A member that cannot be copied gives a fixed `InternalError` with no chain.

    The group also holds a foreign member whose text holds the canary, which
    must not come out through the failure.
    """
    group = _group([_foreign(), _UncopyableError("the disk is full", path="data/x")])
    error = one_error(group)
    with raises_exactly(InternalError, CONVERSION_FAILED):
        _raise(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    for form in _secret_forms():
        assert form not in _shown_text(error)


def _provsnap_error_classes() -> list[type[ProvsnapError]]:
    # Every error class that a module of provsnap defines, once every module
    # of the package is imported.
    for module in pkgutil.walk_packages(provsnap.__path__, f"{provsnap.__name__}."):
        importlib.import_module(module.name)
    found: list[type[ProvsnapError]] = []
    pending: list[type[ProvsnapError]] = [ProvsnapError]
    while pending:
        kind = pending.pop()
        pending.extend(kind.__subclasses__())
        if kind.__module__.startswith(f"{provsnap.__name__}."):
            found.append(kind)
    return sorted(found, key=lambda kind: f"{kind.__module__}.{kind.__qualname__}")


@pytest.mark.parametrize(
    "kind", _provsnap_error_classes(), ids=lambda kind: kind.__qualname__
)
async def test_every_error_class_of_provsnap_survives_the_copy(
    kind: type[ProvsnapError],
) -> None:
    """The error raised is a faithful copy of its member, whatever its class.

    Each class is made from its message, and a data error is given an origin,
    which the copy keeps with every other attribute.
    """
    member = kind("a message")
    if isinstance(member, DataError):
        member.attach_origin(Origin.UPSTREAM)
    member.add_note("a note")
    error = one_error(_group([member]))
    assert type(error) is kind
    assert str(error) == "a message"
    assert vars(error) == vars(member)
    assert error is not member


class _Status(IntEnum):
    """Exit statuses of a program's own, as an `IntEnum`."""

    FAILED = 7


async def test_an_exit_status_of_an_int_kind_stays_as_a_plain_int() -> None:
    """In the cause, an `IntEnum` member's status is kept, as the integer it is."""
    error = one_error(_group([SystemExit(_Status.FAILED), StoreError("the disk")]))
    assert type(error) is SystemExit
    assert error.__cause__ is not None
    exit_, _ = _leaves(error.__cause__)
    assert isinstance(exit_, SystemExit)
    assert exit_.code == 7
    assert type(exit_.code) is int


class _HaltError(KeyboardInterrupt):
    """An interrupt whose class cannot be made without a reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)


class _LeaveError(SystemExit):
    """An exit whose class can be made neither without a reason nor by a copy."""

    def __init__(self, code: int, *, reason: str) -> None:
        super().__init__(code)
        self.reason = reason


def _cancellation_needing_a_reason(kind: type[BaseException]) -> BaseException:
    # A cancellation of a class of its own that cannot be made without a
    # reason, made by `__new__` alone, as trio's needs.
    class Halted(kind):  # ty: ignore[unsupported-base] - the backend's class, read at run time
        def __init__(self, reason: str) -> None:
            super().__init__(reason)

    member = Halted.__new__(Halted)
    assert isinstance(member, BaseException)
    return member


async def test_a_subclass_that_needs_arguments_gives_way_to_its_base() -> None:
    """The cause holds its base class, and the interrupt is still raised.

    So neither the interrupt nor the integrity failure beside it is lost
    behind a failed conversion.
    """
    members: list[BaseException] = [
        _LeaveError(4, reason="done"),
        IntegrityError("a hash does not match"),
        _HaltError("stop"),
    ]
    error = one_error(_group(members))
    assert type(error) is _HaltError
    assert str(error) == "stop"
    assert error.__cause__ is not None
    leaves = _leaves(error.__cause__)
    assert [type(leaf) for leaf in leaves] == [
        SystemExit,
        IntegrityError,
        KeyboardInterrupt,
    ]
    exit_ = leaves[0]
    assert isinstance(exit_, SystemExit)
    assert exit_.code == 4


async def test_a_cancellation_subclass_that_needs_a_reason_gives_way(
    anyio_backend: str,
) -> None:
    """In the cause, it is a new instance of the backend's own cancellation.

    Trio allows no subclass of its cancellation, so there the case cannot
    arise, which the test checks instead.
    """
    kind = anyio.get_cancelled_exc_class()
    if anyio_backend == "trio":
        with pytest.raises(TypeError):
            _cancellation_needing_a_reason(kind)
        return
    cancellation = _cancellation_needing_a_reason(kind)
    error = one_error(_group([cancellation, StoreError("the disk is full")]))
    assert error.__cause__ is not None
    bare, _ = _leaves(error.__cause__)
    assert type(bare) is kind


class _StopError(KeyboardInterrupt):
    """An interrupt whose class takes its reason by keyword, so no copy works."""

    def __init__(self, *, reason: str) -> None:
        super().__init__(reason)


async def test_an_interrupt_that_cannot_be_copied_is_raised_as_its_base() -> None:
    """An interrupt chosen before an integrity failure comes out as one, text kept."""
    members = [IntegrityError("a hash does not match"), _StopError(reason="stop")]
    error = one_error(_group(members))
    assert type(error) is KeyboardInterrupt
    assert str(error) == "stop"


async def test_an_exit_that_cannot_be_copied_is_raised_as_its_base() -> None:
    """An exit chosen before an integrity failure comes out as a `SystemExit`."""
    members = [IntegrityError("a hash does not match"), _LeaveError(4, reason="x")]
    error = one_error(_group(members))
    assert type(error) is SystemExit
    assert error.code == 4


def _codes(members: Sequence[BaseException]) -> list[str]:
    # Each member by its code, or by its class when it has none.
    return [
        member.code if isinstance(member, ProvsnapError) else type(member).__name__
        for member in members
    ]


async def test_the_members_are_ranked_as_the_one_error_is_chosen() -> None:
    """Every place, nested groups taken apart, with the first member the one error."""
    members = list(reversed(_one_per_place()))
    group = _group([*members[:4], _group(members[4:])])
    ranked = ranked_members(group)
    assert _codes(ranked) == _codes(_one_per_place())
    _expect(one_error(group), ranked[0])


async def test_the_cause_s_members_are_ranked_as_the_group_s() -> None:
    """The redacted cause gives the same order as the group it came from."""
    group = _group(
        [
            DriftDetectedError("upstream changed"),
            ValueError(CANARY),
            StoreError("the disk is full"),
            KeyboardInterrupt(),
        ]
    )
    error = one_error(group)
    assert error.__cause__ is not None
    in_cause = ranked_members(error.__cause__)
    assert _codes(in_cause) == _codes(ranked_members(group))
    assert _codes(in_cause) == ["KeyboardInterrupt", "store", "internal", "drift"]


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
async def test_a_stand_in_ranks_after_a_provsnap_error_at_its_place(
    beside: ProvsnapError,
) -> None:
    """Redacted, a foreign member still ranks after provsnap's errors at place 7.

    Both members stand at place 7, and the provsnap error's code sorts after
    `internal`, so only the tie-break on provsnap's errors puts it first.
    """
    group = _group([ValueError(CANARY), beside])
    error = one_error(group)
    _expect(error, beside)
    assert error.__cause__ is not None
    ranked = ranked_members(error.__cause__)
    assert _codes(ranked) == [beside.code, "internal"]
    stand_in = ranked[1]
    assert type(stand_in) is InternalError
    assert str(stand_in) == _stand_in_message(ValueError)


async def test_a_stand_in_returned_by_one_conversion_ranks_as_foreign_in_the_next() -> (
    None
):
    """The mark survives the copy that a conversion raises."""
    beside = InvalidRegistryError("the registry is malformed").attach_origin(
        Origin.DECLARATION
    )
    stand_in = one_error(_group([ValueError(CANARY), DriftDetectedError("moved")]))
    assert type(stand_in) is InternalError
    assert _codes(ranked_members(_group([stand_in, beside]))) == [
        "registry.invalid",
        "internal",
    ]
    _expect(one_error(_group([stand_in, beside])), beside)


async def test_a_plain_internal_error_ranks_as_provsnap_s() -> None:
    """Only a stand-in carries the mark."""
    beside = InvalidRegistryError("the registry is malformed").attach_origin(
        Origin.DECLARATION
    )
    ranked = ranked_members(_group([beside, InternalError("a defect")]))
    assert _codes(ranked) == ["internal", "registry.invalid"]


async def test_each_foreign_member_is_given_as_its_stand_in() -> None:
    """Its class and module alone, as the cause holds it."""
    ranked = ranked_members(_group([ValueError(CANARY), GeneratorExit(CANARY)]))
    assert [str(member) for member in ranked] == [
        _stand_in_message(GeneratorExit),
        _stand_in_message(ValueError),
    ]
    assert all(type(member) is InternalError for member in ranked)
    assert all(CANARY not in repr(member) for member in ranked)


async def test_cancellations_come_last_in_the_group_s_order() -> None:
    """A cancellation is not ranked; an interrupt and an exit are kept as they are."""
    first, second = await _a_cancellation(), await _a_cancellation()
    interrupt, leave = KeyboardInterrupt(), SystemExit(3)
    group = _group([first, DriftDetectedError("moved"), second, leave, interrupt])
    ranked = ranked_members(group)
    assert ranked[:2] == [interrupt, leave]
    assert _codes(ranked[2:3]) == ["drift"]
    assert ranked[3] is first
    assert ranked[4] is second


async def test_an_error_that_is_no_group_is_its_own_member() -> None:
    """Itself, or its stand-in when it is not provsnap's."""
    integrity = IntegrityError("a hash does not match")
    assert ranked_members(integrity) == [integrity]
    (stand_in,) = ranked_members(ValueError(CANARY))
    assert type(stand_in) is InternalError
    assert str(stand_in) == _stand_in_message(ValueError)


def test_the_members_are_ranked_without_an_event_loop() -> None:
    """The command-line tool ranks a cause after the run's loop has ended."""
    group = _group([StoreError("the disk is full"), IntegrityError("differs")])
    assert _codes(ranked_members(group)) == ["integrity", "store"]

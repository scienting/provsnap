# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""One error out of a group of errors, by one fixed order (ADR 0070).

The public API never raises an exception group (ADR 0013). When several
tasks fail together, the group that their task group raises becomes the one
error that `one_error` returns: its first member in this order.

1. An interrupt: a `KeyboardInterrupt`, which stays one, or a
   `RunInterruptedError`. Exit 130.
2. Integrity, and a data error on bytes that a lock pins. Exit 4.
3. License blocked. Exit 3.
4. Usage, and a data error on the user's input. Exit 2.
5. Upstream, and a data error on bytes fetched in this run. Exit 6.
6. Store. Exit 7.
7. Internal, a data error on what provsnap ships or builds, a data error with
   no origin, and any exception that is not provsnap's. Exit 1.
8. Drift, which therefore stands only when nothing failed. Exit 5.

The rules that go with the order:

- A group is ranked by its leaves: nested groups, a `BaseExceptionGroup`
  among them, are taken apart.
- A cancellation is not ranked, and a group that holds nothing else stays a
  cancellation. A `SystemExit` stays one, and it stands after an interrupt
  and before every other place.
- A data error stands with the family that its origin shares an exit code
  with (`DataError.origin`), and one without an origin at place 7.
- A tie is broken without the clock: provsnap's errors first, then the one
  whose string code sorts first, then the one whose message sorts first.
- The whole group stays attached as the cause of the error returned, with
  its nesting, and with nothing in it that could carry a URL or a secret
  into a traceback (ADR 0065). Provsnap's errors stay as they are. Each
  other error is replaced by an `InternalError` that names its class and its
  module and holds nothing else of it: not its text, its notes, or its own
  chain. The stand-in carries a mark, so that it still ranks as an error
  that is not provsnap's, after a provsnap error at its place, wherever it
  is ranked again.
  A `KeyboardInterrupt`, a `SystemExit`, and a cancellation are replaced by
  a new instance of their own class that holds no text, so that they show
  for what they are; a `SystemExit` keeps its exit status, if that is an
  integer. Every group takes one fixed message, because the code that made
  a group, and so its message, is not provsnap's.

`ranked_members` gives a group's members in the same order, each as the
cause of the returned error holds it, for the command-line tool, which prints
the code of every member (ADR 0070).

A conversion that fails, as for an error class that cannot be copied, gives
an `InternalError` in place of the one error, which holds nothing of the
group. The bridge calls `one_error` for each synchronous call, and the async
API calls the same function, so that neither raises a group (ADR 0009).
"""

import copy
from collections.abc import Iterator
from enum import IntEnum, auto

import anyio

from provsnap._core.errors import (
    DataError,
    DriftDetectedError,
    IntegrityError,
    InternalError,
    LicenseBlockedError,
    ProvsnapError,
    RunInterruptedError,
    StoreError,
    UpstreamError,
    UsageError,
    exit_code,
)


class _Rank(IntEnum):
    # The places of the order, first to last, with a `SystemExit` between
    # the first two: it is no place of its own, and it passes through.
    INTERRUPT = auto()
    SYSTEM_EXIT = auto()
    INTEGRITY = auto()
    LICENSE_BLOCKED = auto()
    USAGE = auto()
    UPSTREAM = auto()
    STORE = auto()
    INTERNAL = auto()
    DRIFT = auto()


GROUP_MESSAGE = "errors raised together"
"""The message of every group in the cause of the error that `one_error` returns."""

CONVERSION_FAILED = "a group of errors could not be turned into one error"
"""The message of the `InternalError` that a failed conversion gives."""

# The key, in a stand-in's own attributes, of its mark: it stands in for an
# exception that is not provsnap's. An attribute keeps the class
# `InternalError`, and a copy of the stand-in keeps the mark.
_STAND_IN_MARK = "_provsnap_stand_in"


# Each family's place, found by its exit code, which a data error shares with
# the family of its origin (ADR 0013).
_RANK_BY_EXIT_CODE = {
    RunInterruptedError.exit_code: _Rank.INTERRUPT,
    IntegrityError.exit_code: _Rank.INTEGRITY,
    LicenseBlockedError.exit_code: _Rank.LICENSE_BLOCKED,
    UsageError.exit_code: _Rank.USAGE,
    UpstreamError.exit_code: _Rank.UPSTREAM,
    StoreError.exit_code: _Rank.STORE,
    InternalError.exit_code: _Rank.INTERNAL,
    DriftDetectedError.exit_code: _Rank.DRIFT,
}


def one_error(group: BaseExceptionGroup[BaseException]) -> BaseException:
    """Return the one error to raise in place of a group of errors.

    Call it on the event loop whose tasks raised the group, which tells it
    the cancellation class of that loop's backend. Call it, and raise what
    it returns, outside the `except` clause that caught the group: anything
    raised inside that clause takes the group as it was, every member's text
    included, as its context.

    Args:
        group: The group, as a task group raised it.

    Returns:
        The group's first cancellation, unchanged, if the group holds nothing
        else. Otherwise, a copy of the group's first member by the order, or
        the stand-in of that member if it is not provsnap's, whose cause is
        the group with what is not provsnap's replaced. If that conversion
        fails, an `InternalError` with no cause.

    Raises:
        InternalError: If `group` is not an exception group.
    """
    if not isinstance(group, BaseExceptionGroup):
        msg = "one_error takes an exception group"
        raise InternalError(msg)
    cancellation = anyio.get_cancelled_exc_class()
    leaves = list(_leaves(group))
    errors = [leaf for leaf in leaves if not isinstance(leaf, cancellation)]
    if not errors:
        return leaves[0]
    try:
        # `min` keeps the first of equal keys, so members that tie on every
        # key are told apart by the group's own order, and by nothing else.
        error = _raised(min(errors, key=_key))
        error.__cause__ = _redacted(group, cancellation)
    except Exception:  # noqa: BLE001 - a failure here must not carry the group out
        # Made here, but raised by the caller, so it takes neither the
        # failure nor the group as its context.
        return InternalError(CONVERSION_FAILED)
    return error


def ranked_members(error: BaseException) -> list[BaseException]:
    """Return the members of a group of errors in the order of ADR 0070.

    The members are the leaves of the group, nested groups taken apart; an
    error that is no group is its own one member. They are ranked as
    `one_error` ranks them, ties broken the same way, so that the first is
    the member that `one_error` returns or stands in for, but for the case
    below. Each member that is not provsnap's is given as its stand-in, as
    the cause of the error that `one_error` returns holds it; an interrupt,
    an exit, and a cancellation are given as they are. A cancellation, which
    the order does not rank, comes after every other member, in the group's
    own order.

    The function needs no event loop, so it cannot ask the running backend
    which class its cancellation is. It takes as a cancellation every
    exception outside `Exception` that is not an interrupt, an exit, or a
    `GeneratorExit`, as the cancellations of asyncio and trio are. In a
    group that was never converted, a plugin's own exception of that kind
    is so taken, while `one_error` stands it in at place 7, so the two may
    differ. In the cause of the error that `one_error` returns, each such
    exception is already a stand-in, so there they agree, and that cause is
    what the command-line tool ranks.

    Args:
        error: A group of errors, such as the cause of the error that
            `one_error` returns, or any other error.

    Returns:
        The members, ranked.

    Examples:
        >>> from provsnap._core.errors import IntegrityError, StoreError
        >>> group = ExceptionGroup(
        ...     "raised together", [StoreError("full"), IntegrityError("differs")]
        ... )
        >>> [member.code for member in ranked_members(group)]
        ['integrity', 'store']
    """
    members = [_member(leaf) for leaf in _leaves(error)]
    ranked = sorted((member for member in members if not _canceled(member)), key=_key)
    return [*ranked, *(member for member in members if _canceled(member))]


def _member(leaf: BaseException) -> BaseException:
    if isinstance(leaf, ProvsnapError | KeyboardInterrupt | SystemExit):
        return leaf
    if _canceled(leaf):
        return leaf
    return _stand_in(leaf)


def _canceled(leaf: BaseException) -> bool:
    # The cancellations of anyio's backends, asyncio's `CancelledError` and
    # trio's `Cancelled`, derive from `BaseException` alone, as an interrupt,
    # an exit, and `GeneratorExit` do.
    return not isinstance(
        leaf, Exception | KeyboardInterrupt | SystemExit | GeneratorExit
    )


def _leaves(error: BaseException) -> Iterator[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        for member in error.exceptions:
            yield from _leaves(member)
    else:
        yield error


def _rank(leaf: BaseException) -> _Rank:
    if isinstance(leaf, KeyboardInterrupt):
        return _Rank.INTERRUPT
    if isinstance(leaf, SystemExit):
        return _Rank.SYSTEM_EXIT
    if isinstance(leaf, DataError):
        if leaf.origin is None:
            return _Rank.INTERNAL
        return _RANK_BY_EXIT_CODE[exit_code(leaf, leaf.origin)]
    if isinstance(leaf, ProvsnapError):
        return _RANK_BY_EXIT_CODE[leaf.exit_code]
    return _Rank.INTERNAL


def _key(leaf: BaseException) -> tuple[_Rank, bool, str, str]:
    # A member that is not provsnap's is compared by its stand-in, so that
    # its own text decides nothing that can be seen. A stand-in ranks as the
    # member it stands for: after provsnap's own errors at its place.
    if isinstance(leaf, ProvsnapError):
        return (_rank(leaf), _stands_in(leaf), leaf.code, str(leaf))
    stand_in = _stand_in(leaf)
    return (_rank(leaf), True, stand_in.code, str(stand_in))


def _stand_in(leaf: BaseException) -> InternalError:
    kind = type(leaf)
    stand_in = InternalError(
        f"an exception that is not provsnap's: {kind.__qualname__}, from the"
        f" module {kind.__module__}"
    )
    vars(stand_in)[_STAND_IN_MARK] = True
    return stand_in


def _stands_in(error: BaseException) -> bool:
    return vars(error).get(_STAND_IN_MARK) is True


def _raised(member: BaseException) -> BaseException:
    if not isinstance(member, ProvsnapError | KeyboardInterrupt | SystemExit):
        return _stand_in(member)
    # A copy, not the member: the member stays in the group with its own
    # chain, and the error raised is not a member of its own cause. A copy
    # keeps the class, the message, and every attribute, such as a data
    # error's origin or the exit status of a `SystemExit`.
    try:
        clone = copy.copy(member)
    except Exception:
        # An interrupt or an exit of a class that cannot be rebuilt is
        # raised as its base class, so that it is not lost; an error of
        # provsnap's that cannot be fails the conversion.
        if isinstance(member, KeyboardInterrupt):
            return KeyboardInterrupt(*member.args)
        if isinstance(member, SystemExit):
            return SystemExit(member.code)
        raise
    if "__notes__" in vars(member):
        clone.__notes__ = list(member.__notes__)
    return clone


def _redacted(error: BaseException, cancellation: type[BaseException]) -> BaseException:
    if isinstance(error, BaseExceptionGroup):
        members = [_redacted(member, cancellation) for member in error.exceptions]
        return BaseExceptionGroup(GROUP_MESSAGE, members).with_traceback(
            error.__traceback__
        )
    if isinstance(error, ProvsnapError):
        return error
    if isinstance(error, (KeyboardInterrupt, SystemExit, cancellation)):
        return _bare(error, cancellation)
    return _stand_in(error)


def _bare(leaf: BaseException, cancellation: type[BaseException]) -> BaseException:
    # A new instance of the leaf's class, made as calling the class with no
    # arguments makes one, which trio does not allow for its cancellation:
    # it holds none of the leaf's text, only what its class gives it. A
    # subclass that cannot be made so gives way to its base class, which can
    # always, so that the conversion never fails on it.
    if isinstance(leaf, KeyboardInterrupt):
        base: type[BaseException] = KeyboardInterrupt
    elif isinstance(leaf, SystemExit):
        base = SystemExit
    else:
        base = cancellation
    try:
        bare = _made_bare(type(leaf))
    except Exception:  # noqa: BLE001 - whatever stops a subclass, its base is made
        bare = _made_bare(base)
    if isinstance(bare, SystemExit) and isinstance(leaf, SystemExit):
        # An integer status, an `IntEnum` member's included, as a plain
        # integer; any other code is text, and is not kept.
        bare.code = int(leaf.code) if isinstance(leaf.code, int) else None
    return bare


def _made_bare(kind: type[BaseException]) -> BaseException:
    bare = kind.__new__(kind)
    kind.__init__(bare)
    return bare

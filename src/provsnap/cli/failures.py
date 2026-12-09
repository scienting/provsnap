# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""What the command-line tool reports of a failure, and the exit status it gives.

The engine's boundary raises one error, never a group (ADR 0013). When a
group of errors became that error, the group is its cause, with every
member kept and none that could carry a secret (ADR 0070). `failure_of`
reads the one error and its cause into a `Failure`:

- The code and the message of the error. A `KeyboardInterrupt` is
  `interrupted`, a `SystemExit` is `exit`, and a cancellation is `canceled`,
  each with a fixed message, so that none shows as a defect. An exception
  that is not provsnap's shows as the `InternalError` that stands in for it
  in a group, which names its class and module and holds none of its text.
- The code of every member of the group in the cause, in the order of
  ADR 0070, so that an interrupt never hides an integrity alarm from the
  user. The members come from `provsnap._engine.groups.ranked_members`,
  which ranks them as the conversion does, so the first code is the one
  error's. A cancellation is no member for that order, so the cancellations
  come after every other member, in the group's own order. A member is
  shown by its code alone, never its message.
- The exit status: an interrupt's 130; the exit code of a provsnap error,
  which for a data error follows the origin it carries, or 1 without one,
  as the order ranks it; and 1 for any other exception. A `SystemExit`
  passes through as itself (ADR 0070), with the status that the process
  then exits with: 0 for none, its integer reduced to the eight bits that
  the operating system reports, and 1 for anything else.

The engine's boundary never raises a group as it is. If one reached the
tool, it would be read as the conversion reads it: its first member is the
one error, and every member is listed.
"""

from dataclasses import dataclass

from provsnap._core.errors import (
    DataError,
    InternalError,
    ProvsnapError,
    RunInterruptedError,
    exit_code,
)
from provsnap._engine.groups import ranked_members

INTERRUPTED = RunInterruptedError.code
"""The code that a `KeyboardInterrupt` is shown by: `interrupted`."""

EXITED = "exit"
"""The code that a `SystemExit` is shown by."""

CANCELED = "canceled"
"""The code that a cancellation is shown by."""

INTERRUPT_STATUS = RunInterruptedError.exit_code
"""The exit status of an interrupted run: 130, the shell's code for `SIGINT`."""

INTERRUPTED_MESSAGE = "the run was interrupted"
"""The message of a `KeyboardInterrupt`, which holds no text of its own."""

EXITED_MESSAGE = "the run asked to exit before it finished"
"""The message of a `SystemExit`, whose own code is never shown."""

CANCELED_MESSAGE = "the run was canceled"
"""The message of a cancellation."""

# The bits of an exit status that the operating system reports to the parent
# process, which keeps the low eight bits of the integer that `exit` takes.
_STATUS_BITS = 0xFF


@dataclass(frozen=True, slots=True, kw_only=True)
class Failure:
    """What the command-line tool reports of the one error a command raised.

    Attributes:
        code: The error's code.
        message: The error's message, for a person to read.
        members: The code of every member of the group in the error's cause,
            in the order of ADR 0070 with the cancellations last; empty when
            the cause is no group.
        exit_status: The status that the process exits with.
    """

    code: str
    message: str
    members: tuple[str, ...]
    exit_status: int


def failure_of(error: BaseException) -> Failure:
    """Read the one error that a command raised.

    Args:
        error: The error.

    Returns:
        Its code, its message, the codes of its cause's members, and the exit
        status.

    Examples:
        >>> from provsnap._core.errors import StoreError
        >>> failure_of(StoreError("the disk is full"))
        Failure(code='store', message='the disk is full', members=(), exit_status=7)
        >>> failure_of(KeyboardInterrupt()).exit_status
        130
    """
    code, message = _shown(_one(error))
    return Failure(
        code=code,
        message=message,
        members=member_codes(error),
        exit_status=exit_status(error),
    )


def member_codes(error: BaseException) -> tuple[str, ...]:
    """Return the codes of the members of the group in an error's cause.

    Args:
        error: The error.

    Returns:
        The code of each member, in the order of ADR 0070, ties broken as
        the order breaks them, and then each cancellation's; empty when the
        cause is not a group. The members of a group that reached the tool
        as it is are its own.
    """
    cause = error.__cause__
    if isinstance(cause, BaseExceptionGroup):
        group: BaseException = cause
    elif isinstance(error, BaseExceptionGroup):
        group = error
    else:
        return ()
    return tuple(_shown(member)[0] for member in ranked_members(group))


def exit_status(error: BaseException) -> int:
    """Return the status that the process exits with after an error.

    Args:
        error: The one error that a command raised.

    Returns:
        130 for an interrupt; a provsnap error's exit code, by its origin for
        a data error, and 1 for a data error without one; for a
        `SystemExit`, the status that the process exits with; and 1 for
        anything else.
    """
    one = _one(error)
    if isinstance(one, KeyboardInterrupt):
        return INTERRUPT_STATUS
    if isinstance(one, SystemExit):
        return _exit_status(one.code)
    if isinstance(one, DataError) and one.origin is not None:
        return exit_code(one, one.origin)
    # A data error without an origin stands with the internal errors.
    if isinstance(one, ProvsnapError) and not isinstance(one, DataError):
        return one.exit_code
    return InternalError.exit_code


def _one(error: BaseException) -> BaseException:
    # The error as it is shown: itself, or the stand-in of an exception that
    # is not provsnap's, or the first member of a group that was not turned
    # into one error.
    return ranked_members(error)[0]


def _exit_status(code: object) -> int:
    # Python's rule for the status of a `SystemExit`, with an integer, a bool
    # among them, reduced as the operating system reduces it.
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code) & _STATUS_BITS
    return 1


def _shown(member: BaseException) -> tuple[str, str]:
    # The code and the message that the user sees for one error or member,
    # as `ranked_members` gives it.
    if isinstance(member, ProvsnapError):
        return member.code, str(member)
    if isinstance(member, KeyboardInterrupt):
        return INTERRUPTED, INTERRUPTED_MESSAGE
    if isinstance(member, SystemExit):
        return EXITED, EXITED_MESSAGE
    # `ranked_members` gives every other exception as its stand-in, so what
    # is left is a cancellation.
    return CANCELED, CANCELED_MESSAGE

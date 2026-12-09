# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The bridge from a synchronous call to the async engine (ADR 0009).

Each synchronous call runs its work on a portal of its own, which anyio's
`start_blocking_portal` starts: a private event loop in a thread of its own.
So the call works in a script, and inside a notebook whose own loop is
running. The calling thread waits on the work's future.

On Ctrl-C, the `KeyboardInterrupt` reaches the calling thread, and the bridge
cancels the future, which cancels the work, waits up to the policy's
`close_grace` for the work's cleanup to finish, and raises the
`KeyboardInterrupt` again. Provsnap's own code never joins a thread, whose
wait a `KeyboardInterrupt` can cut short while the engine runs on
(ADR 0009). Leaving the portal's context stops the portal, and anyio then
joins the portal's thread. That join has no bound of its own, but it follows
a cleanup that is already bounded: cleanup runs in shielded scopes, and
worker threads poll for cancellation. A second Ctrl-C breaks out of a join
that does not end. So the portal's thread never outlives the call.

The worker threads that the work used are not joined. Anyio tells its
asyncio worker threads to stop as the portal ends, and they end on their own
a moment later. Trio keeps an idle worker thread for some seconds, to use
again. Turning the interrupt into exit 130 is the command-line tool's.

A Ctrl-C that comes while the portal starts is held back until the portal is
up, and then let through inside the portal's context, whose exit stops the
portal (`InterruptHold`). Let through at once, it would leave anyio waiting
on a portal that never stops. The portal's thread starts with `SIGINT`
blocked, and so do the threads that it starts, so that a Ctrl-C is taken by
the thread that waits for the work.

A group of errors from the work becomes one error by the order of ADR 0070,
through `provsnap._engine.groups.one_error`, on the portal's loop, and is
raised in the calling thread. Any other outcome passes through as it is:
the work's value, or a single exception, a `SystemExit` among them. A
cancellation that the call did not ask for becomes an `InternalError`,
because only a defect lets one escape the work.

A synchronous call made on one of provsnap's own event-loop threads, as by
work that calls the synchronous API again, would block the loop that runs
it. It raises `SyncCallInEventLoopError`, which points to the async API.
A thread that runs some other event loop, such as a notebook's, may make
synchronous calls.
"""

import math
import signal
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from types import FrameType
from typing import Literal

import anyio
from anyio.from_thread import start_blocking_portal

from provsnap._core.errors import InternalError
from provsnap._engine.groups import one_error
from provsnap._net.errors import SyncCallInEventLoopError
from provsnap._net.policy import POLICIES

PORTAL_THREAD_NAME = "provsnap-portal"
"""The name of the thread that runs a synchronous call's event loop."""

CANCELED_FROM_WITHIN = (
    "the work of a synchronous call was canceled, though the call did not cancel it"
)
"""The message of the `InternalError` that replaces a cancellation that
escaped the work."""

type Backend = Literal["asyncio", "trio"]
"""An event-loop backend of anyio. The supported one is asyncio, and the
tests also run trio (ADR 0009). A trio portal cannot be started from a thread
that already runs trio, because trio refuses to be called from its own
threads, so only a test asks for one, from a thread that runs no loop."""


class _LoopThread(threading.local):
    """Whether the current thread runs the event loop of a provsnap portal."""

    provsnap: bool = False


_LOOP_THREAD = _LoopThread()


class InterruptHold:
    """Ctrl-C held back from the calling thread until `release`.

    `SIGINT` is blocked in the calling thread, so that a thread started
    meanwhile, such as a portal's, inherits the block and never takes the
    signal. On the main thread, a Python handler of `SIGINT` is also swapped
    for one that only notes the signal, in case another thread of the
    process took it and the handler would run before the release.
    """

    def __init__(self) -> None:
        """Start holding `SIGINT` back."""
        self._handler: Callable[[int, FrameType | None], object] | None = None
        self._noted = False
        self._released = False
        if threading.current_thread() is threading.main_thread():
            handler = signal.getsignal(signal.SIGINT)
            if callable(handler):
                self._handler = handler
                signal.signal(signal.SIGINT, self._note)
        # Blocked after the swap, so that a signal between the two is noted.
        self._mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})

    def _note(self, _signum: int, _frame: FrameType | None) -> None:
        self._noted = True

    def release(self) -> None:
        """Let `SIGINT` through again, and hand on one that came meanwhile.

        Releasing again does nothing. The mask is restored first and the
        handler after it, so that nothing is left held if the handler
        raises.

        Raises:
            KeyboardInterrupt: From the handler of `SIGINT`, if a signal came
                while it was held and the handler raises one, as Python's
                own does.
        """
        if self._released:
            return
        self._released = True
        signal.pthread_sigmask(signal.SIG_SETMASK, self._mask)
        if self._handler is not None:
            signal.signal(signal.SIGINT, self._handler)
            if self._noted:
                self._handler(signal.SIGINT, None)


@dataclass(frozen=True, slots=True)
class _Value[T]:
    value: T


@dataclass(frozen=True, slots=True)
class _Failure:
    error: BaseException


class _Call[T]:
    """One synchronous call's work, as the portal runs it."""

    def __init__(self, work: Callable[[], Awaitable[T]]) -> None:
        self._work = work
        self.finished = threading.Event()
        """Set once the work has ended, its cleanup included."""

    async def run(self) -> _Value[T] | _Failure:
        """Run the work on the portal's loop, and hand back how it ended.

        A failure is handed back as a value, so that an exception that is
        not an `Exception`, such as a `KeyboardInterrupt` among a group's
        members, never ends the portal's own loop. Only a cancellation is
        raised, so that the portal sees the work canceled.

        Returns:
            The work's value, or the error to raise in its place.

        Raises:
            BaseException: The backend's cancellation, when the work was
                canceled or a group held nothing but cancellations.
        """
        _LOOP_THREAD.provsnap = True
        cancellation = anyio.get_cancelled_exc_class()
        try:
            try:
                return _Value(await self._work())
            except BaseException as error:
                if isinstance(error, (cancellation, GeneratorExit)):
                    raise
                failure = error
            # Converted here, outside the clause that caught the group, so
            # that nothing raised on the way takes the group as its context.
            if isinstance(failure, BaseExceptionGroup):
                failure = one_error(failure)
                if isinstance(failure, cancellation):
                    raise failure
            return _Failure(failure)
        finally:
            self.finished.set()


def run_blocking[T](
    work: Callable[[], Awaitable[T]],
    *,
    backend: Backend = "asyncio",
    close_grace: float = POLICIES.default.numbers.close_grace,
) -> T:
    """Run async work to its end from synchronous code.

    Args:
        work: A function with no arguments that returns the work to await.
        backend: The event-loop backend to run it on.
        close_grace: How long to wait, after a `KeyboardInterrupt` has
            canceled the work, for its cleanup to finish, in seconds: by
            default the time that the default policy gives a canceled run's
            connections to close (ADR 0064).

    Returns:
        The work's value.

    Raises:
        SyncCallInEventLoopError: If the calling thread runs the event loop of
            another synchronous call.
        InternalError: If `close_grace` is not a positive, finite number, or
            if the work was canceled from within.
        KeyboardInterrupt: If one reached the calling thread while it waited;
            the work has then been canceled.
    """
    if _LOOP_THREAD.provsnap:
        msg = (
            "a synchronous call cannot run on one of provsnap's own event-loop"
            " threads; await the same call from provsnap.aio instead"
        )
        raise SyncCallInEventLoopError(msg)
    if not (
        type(close_grace) in {int, float}
        and math.isfinite(close_grace)
        and close_grace > 0
    ):
        msg = "close_grace must be a positive, finite number of seconds"
        raise InternalError(msg)
    call = _Call(work)
    hold = InterruptHold()
    try:
        with start_blocking_portal(backend, name=PORTAL_THREAD_NAME) as portal:
            # A Ctrl-C held back while the portal started comes out here, and
            # one before the wait below leaves this block at once; either way
            # the portal's exit cancels the work as it stops the portal.
            hold.release()
            future = portal.start_task_soon(call.run)
            try:
                outcome = future.result()
            except KeyboardInterrupt:
                future.cancel()
                call.finished.wait(close_grace)
                raise
            except CancelledError:
                outcome = _Failure(InternalError(CANCELED_FROM_WITHIN))
    finally:
        hold.release()
    # Raised here, outside every `except` clause, so that nothing that the
    # work raised becomes the context of the error.
    if isinstance(outcome, _Failure):
        raise outcome.error
    return outcome.value

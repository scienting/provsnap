# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the bridge from synchronous calls, `provsnap._engine.bridge` (ADR 0009).

A synchronous test runs the bridge once on each backend, through the
`anyio_backend` fixture, and a test that is itself async shows that a thread
that runs another event loop may still make synchronous calls.

The interrupt tests send a real `SIGINT` to this process's main thread, as
Ctrl-C would, under a handler that each test installs for itself. So a
process that ignores `SIGINT`, as a job started in the background of a shell
does, cannot leave a test waiting forever. The handler raises one
`KeyboardInterrupt` and ignores later signals, so that a test may send the
signal again while the main thread has not taken it. A signal that lands
just as a thread starts to block on a lock can go unseen until the lock is
released. A test learns where the main thread waits from that thread's
stack, which it reads again at each checkpoint until it settles, and no time
is measured. The subprocess test of an interrupt that ends the process is
the integration suite's.
"""

import inspect
import math
import signal
import sys
import threading
import traceback
from collections.abc import Iterator
from concurrent.futures import Future
from types import CodeType, FrameType, FunctionType
from typing import NoReturn

import anyio
import anyio.lowlevel
import pytest
from anyio.from_thread import start_blocking_portal
from exact_errors import raises_exactly, untyped

from provsnap._core.errors import IntegrityError, InternalError, StoreError
from provsnap._engine.bridge import (
    CANCELED_FROM_WITHIN,
    PORTAL_THREAD_NAME,
    Backend,
    InterruptHold,
    run_blocking,
)
from provsnap._engine.groups import CONVERSION_FAILED
from provsnap._net.errors import ConnectFailedError, SyncCallInEventLoopError
from provsnap._net.policy import POLICIES, Numbers

REENTRANT = (
    "a synchronous call cannot run on one of provsnap's own event-loop threads;"
    " await the same call from provsnap.aio instead"
)
"""The message of a synchronous call made on a provsnap event-loop thread."""

CANARY = "pvk_live_7Hq2ZsX9cA4mW1eR8tYb"
"""A secret shaped like an API key, which must never be shown."""


@pytest.fixture
def backend(anyio_backend: str) -> Backend:
    """Run the test once with each backend.

    Args:
        anyio_backend: The backend's name, from the shared fixture.

    Returns:
        The backend, for the bridge.
    """
    return "trio" if anyio_backend == "trio" else "asyncio"


@pytest.fixture
def no_thread_survives() -> object:
    """Fail the test if a thread that it started is still alive at its end.

    Yields:
        Nothing; the test runs inside.
    """
    before = set(threading.enumerate())
    yield None
    assert set(threading.enumerate()) <= before


@pytest.fixture
def ctrl_c() -> Iterator[None]:
    """Make the first `SIGINT` raise a `KeyboardInterrupt`, for the test's length.

    Later signals are ignored. The handler that was in place comes back
    after the test, which then checks that `SIGINT` was not left blocked.

    Yields:
        Nothing; the test runs inside.
    """
    raised: list[bool] = []

    def handler(_signum: int, _frame: FrameType | None) -> None:
        if not raised:
            raised.append(True)
            raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    assert signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, [])


async def _a_cancellation() -> BaseException:
    # A real cancellation, caught from a scope that has ended, since trio's
    # has no public constructor.
    caught: list[BaseException] = []
    with anyio.CancelScope() as scope:
        scope.cancel()
        try:
            await anyio.lowlevel.checkpoint()
        except anyio.get_cancelled_exc_class() as cancellation:
            caught.append(cancellation)
            raise
    return caught[0]


@pytest.mark.usefixtures("no_thread_survives")
def test_a_call_returns_the_work_s_value(backend: Backend) -> None:
    """The work runs on the portal's own thread, and its value comes back."""
    threads: list[str] = []

    async def work() -> int:
        threads.append(threading.current_thread().name)
        await anyio.lowlevel.checkpoint()
        return 42

    assert run_blocking(work, backend=backend) == 42
    assert threads == [PORTAL_THREAD_NAME]


@pytest.mark.usefixtures("no_thread_survives")
def test_an_error_from_the_work_passes_through(backend: Backend) -> None:
    """A single error of provsnap's comes out as it was raised."""

    async def work() -> NoReturn:
        msg = "the disk is full"
        raise StoreError(msg)

    with raises_exactly(StoreError, "the disk is full"):
        run_blocking(work, backend=backend)


def test_a_single_exception_that_is_not_provsnap_s_passes_through(
    backend: Backend,
) -> None:
    """Only a group is converted; any other exception comes out as it is."""

    async def work() -> NoReturn:
        msg = "a defect"
        raise LookupError(msg)

    with pytest.raises(LookupError) as caught:
        run_blocking(work, backend=backend)
    assert type(caught.value) is LookupError


def test_a_system_exit_from_the_work_passes_through(backend: Backend) -> None:
    """A `SystemExit` keeps its exit status."""

    async def work() -> NoReturn:
        raise SystemExit(4)

    with pytest.raises(SystemExit) as caught:
        run_blocking(work, backend=backend)
    assert caught.value.code == 4


@pytest.mark.usefixtures("no_thread_survives")
def test_a_task_group_s_failure_comes_out_as_one_error(backend: Backend) -> None:
    """A task group with one failed task raises a group, and the call raises the error.

    The group stays as the error's cause, and nothing that the work raised
    becomes its context.
    """

    async def fail() -> NoReturn:
        msg = "no connection"
        raise ConnectFailedError(msg)

    async def work() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(fail)

    with raises_exactly(ConnectFailedError, "no connection"):
        run_blocking(work, backend=backend)
    with pytest.raises(ConnectFailedError) as caught:
        run_blocking(work, backend=backend)
    cause = caught.value.__cause__
    assert isinstance(cause, ExceptionGroup)
    assert [type(member) for member in cause.exceptions] == [ConnectFailedError]
    assert caught.value.__context__ is None


@pytest.mark.usefixtures("no_thread_survives")
def test_a_group_with_an_interrupt_raises_the_interrupt(backend: Backend) -> None:
    """A `KeyboardInterrupt` in the work's group reaches the caller as itself.

    It is ranked before the integrity failure beside it, and it does not end
    the portal's loop before the call does.
    """

    async def work() -> NoReturn:
        members = [IntegrityError("a hash does not match"), KeyboardInterrupt()]
        msg = "unhandled errors in a TaskGroup"
        raise BaseExceptionGroup(msg, members)

    with pytest.raises(KeyboardInterrupt) as caught:
        run_blocking(work, backend=backend)
    assert type(caught.value) is KeyboardInterrupt
    cause = caught.value.__cause__
    assert isinstance(cause, BaseExceptionGroup)
    assert [type(member) for member in cause.exceptions] == [
        IntegrityError,
        KeyboardInterrupt,
    ]


@pytest.mark.usefixtures("no_thread_survives")
def test_a_call_on_a_provsnap_loop_thread_is_refused(backend: Backend) -> None:
    """Work that makes a synchronous call gets the typed error, and the call never runs.

    The inner call asks for the supported backend, which could start from a
    thread that runs either backend, so that without the check the call
    would run, and the test fail, and not wait forever.
    """
    ran: list[str] = []

    async def inner() -> None:
        ran.append("inner")

    async def outer() -> None:
        ran.append("outer")
        run_blocking(inner)

    with raises_exactly(SyncCallInEventLoopError, REENTRANT):
        run_blocking(outer, backend=backend)
    assert ran == ["outer"]


@pytest.mark.anyio
async def test_a_thread_that_runs_another_loop_may_call() -> None:
    """A synchronous call from inside another event loop, as in a notebook, runs.

    The calling loop is of each backend in turn, and the call runs on the
    supported one, asyncio.
    """

    async def work() -> str:
        await anyio.lowlevel.checkpoint()
        return "done"

    assert run_blocking(work) == "done"


@pytest.mark.parametrize("grace", [0, -1.0, math.inf, math.nan, untyped("5")])
def test_the_cleanup_time_must_be_a_positive_number(grace: float) -> None:
    """A cleanup time that is not a positive, finite number is refused first."""
    ran: list[str] = []

    async def work() -> None:
        ran.append("work")

    with raises_exactly(
        InternalError, "close_grace must be a positive, finite number of seconds"
    ):
        run_blocking(work, close_grace=grace)
    assert ran == []


def test_the_cleanup_time_is_the_policy_s() -> None:
    """By default the bridge waits as long as a canceled run gives its connections."""
    default = inspect.signature(run_blocking).parameters["close_grace"].default
    assert default == POLICIES.default.numbers.close_grace


class _UncopyableError(StoreError):
    """An error that `copy.copy` cannot rebuild from its message alone."""

    def __init__(self, message: str, *, path: str) -> None:
        super().__init__(message)
        self.path = path


@pytest.mark.usefixtures("no_thread_survives")
def test_a_conversion_that_fails_comes_out_as_an_internal_error(
    backend: Backend,
) -> None:
    """The call raises a fixed `InternalError` that holds nothing of the group.

    The group's foreign member holds the canary, which must not come out.
    """

    async def work() -> NoReturn:
        members = [
            RuntimeError(f"the key {CANARY} was refused"),
            _UncopyableError("the disk is full", path="data/x"),
        ]
        msg = "unhandled errors in a TaskGroup"
        raise ExceptionGroup(msg, members)

    with raises_exactly(InternalError, CONVERSION_FAILED):
        run_blocking(work, backend=backend)
    with pytest.raises(InternalError) as caught:
        run_blocking(work, backend=backend)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert CANARY not in "".join(traceback.format_exception(caught.value))


@pytest.mark.usefixtures("no_thread_survives")
def test_a_cancellation_from_within_the_work_comes_out_typed(
    backend: Backend,
) -> None:
    """A cancellation that the call did not ask for is a defect, alone or in a group."""

    async def alone() -> NoReturn:
        raise await _a_cancellation()

    async def grouped() -> NoReturn:
        msg = "unhandled errors in a TaskGroup"
        raise BaseExceptionGroup(msg, [await _a_cancellation()])

    for work in (alone, grouped):
        with raises_exactly(InternalError, CANCELED_FROM_WITHIN):
            run_blocking(work, backend=backend)


@pytest.mark.usefixtures("ctrl_c")
def test_a_ctrl_c_held_back_comes_out_on_release() -> None:
    """A `SIGINT` sent while held raises nothing until the release, which raises it.

    Releasing again does nothing.
    """
    main = threading.main_thread().ident
    assert main is not None
    record: list[str] = []
    hold = InterruptHold()
    signal.pthread_kill(main, signal.SIGINT)
    record.append("held")
    with pytest.raises(KeyboardInterrupt):
        hold.release()
    assert record == ["held"]
    hold.release()


@pytest.mark.usefixtures("ctrl_c")
def test_a_ctrl_c_that_another_thread_takes_is_held_back_too() -> None:
    """A `SIGINT` taken by a thread that does not block it waits for the release.

    The thread is started before the hold, so it does not inherit the block.
    """
    ready = threading.Event()

    def take() -> None:
        ready.wait()
        signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    taker = threading.Thread(target=take)
    taker.start()
    record: list[str] = []
    hold = InterruptHold()
    ready.set()
    taker.join()
    record.append("held")
    with pytest.raises(KeyboardInterrupt):
        hold.release()
    assert record == ["held"]


@pytest.mark.usefixtures("ctrl_c")
def test_a_hold_on_another_thread_leaves_the_handler_alone() -> None:
    """Off the main thread, where Python runs no handler, only the mask is held."""
    handler = signal.getsignal(signal.SIGINT)
    seen: list[object] = []

    def hold_and_release() -> None:
        hold = InterruptHold()
        seen.append(signal.getsignal(signal.SIGINT))
        hold.release()

    other = threading.Thread(target=hold_and_release)
    other.start()
    other.join()
    assert seen == [handler]


def test_a_ctrl_c_held_back_while_ignored_stays_ignored() -> None:
    """With `SIGINT` ignored, a signal held back raises nothing on release either."""
    main = threading.main_thread().ident
    assert main is not None
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        hold = InterruptHold()
        signal.pthread_kill(main, signal.SIGINT)
        hold.release()
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, previous)
    assert signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, [])


@pytest.mark.usefixtures("no_thread_survives", "ctrl_c")
def test_the_portal_starts_with_ctrl_c_held_back(backend: Backend) -> None:
    """The portal's thread starts with `SIGINT` blocked; the caller's state comes back.

    So the portal started inside the hold, and the handler and the mask of
    the calling thread are as they were once the call returns.
    """
    handler = signal.getsignal(signal.SIGINT)

    async def work() -> bool:
        return signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, [])

    assert run_blocking(work, backend=backend)
    assert signal.getsignal(signal.SIGINT) is handler
    assert signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, [])


def _main_stack() -> list[FrameType]:
    # The main thread's frames, innermost first.
    frames = sys._current_frames()  # noqa: SLF001 - the documented way to read another thread's stack
    frame = frames.get(threading.main_thread().ident or 0)
    stack: list[FrameType] = []
    while frame is not None:
        stack.append(frame)
        frame = frame.f_back
    return stack


def _the_caller_waits_in(code: CodeType) -> bool:
    # True when the main thread's stack holds the function of `code`, called
    # from the bridge itself, and not, say, from anyio's own wait as the
    # portal starts.
    for frame in _main_stack():
        if frame.f_code is code:
            caller = frame.f_back
            return caller is not None and caller.f_code is run_blocking.__code__
    return False


def _portal_code() -> CodeType:
    # The code of the generator behind `start_blocking_portal`, whose frame
    # is on the main thread's stack while the portal starts or stops.
    function = inspect.unwrap(start_blocking_portal)
    assert isinstance(function, FunctionType)
    return function.__code__


def _where_the_caller_waits() -> str | None:
    if _the_caller_waits_in(threading.Event.wait.__code__):
        return "in the bridge's wait"
    portal = _portal_code()
    if any(frame.f_code is portal for frame in _main_stack()):
        return "in the portal's exit"
    return None


@pytest.mark.usefixtures("no_thread_survives", "ctrl_c")
def test_an_interrupt_cancels_the_work_and_comes_out_after_its_cleanup(
    backend: Backend,
) -> None:
    """Ctrl-C while the caller waits cancels the work and comes out after its cleanup.

    The work sends `SIGINT` once the caller waits on its future, and again
    while the caller still does. The bridge itself cancels the work: its
    cleanup finds the caller in the bridge's own wait, which cannot end
    before the cleanup does, and not in the portal's exit, where a bridge
    that did not cancel would leave it. The cleanup awaits in a shielded
    scope, as cleanup does (ADR 0009). The policy's time for cleanup is long,
    so that no load on the machine can end the bridge's wait first.
    """
    record: list[str] = []
    main = threading.main_thread().ident
    assert main is not None

    async def work() -> None:
        try:
            while not _the_caller_waits_in(Future.result.__code__):
                await anyio.lowlevel.checkpoint()
            while _the_caller_waits_in(Future.result.__code__):
                signal.pthread_kill(main, signal.SIGINT)
                await anyio.lowlevel.checkpoint()
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            record.append("canceled")
            raise
        finally:
            with anyio.CancelScope(shield=True):
                while (where := _where_the_caller_waits()) is None:
                    await anyio.lowlevel.checkpoint()
                record.append(where)

    grace = Numbers(close_grace=30.0).close_grace
    with pytest.raises(KeyboardInterrupt):
        run_blocking(work, backend=backend, close_grace=grace)
    assert record == ["canceled", "in the bridge's wait"]

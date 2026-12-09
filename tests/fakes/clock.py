# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A `Clock` on virtual time, which moves only when every participant waits.

A scenario's workers register with the clock as its participants. The clock
moves, to the earliest pending wait, only when every participant is blocked
in a wait on the clock or has finished. A participant that waits for
anything else, such as a response head, a body, or a worker thread, is
running. So time stands still from a request's admission until its response
has been handled and its task waits on the clock again. That needs no count
from the code under test: the participants alone decide when time moves.

Waits that end at the same time are woken one at a time, in the order they
began, and the next is woken only when the rule holds again. So at most one
participant runs at a time once all have started. A wait for a time that has
passed ends at the current time, and takes its turn like any other.
`run_participants` starts the participants one at a time, each once the one
before it has first waited or has finished, so the order of their first
waits does not depend on the event loop's scheduling, which trio
randomizes. One scenario therefore gives one timeline on every run and on
both backends.

A wait on the clock by a task that is not a participant fails the test with
`VirtualTimeError`, which catches a hidden background wait. The clock also
keeps each such failure in `violations`, for a check after the scenario, in
case the code under test caught the error. So does any other misuse.

A participant must wait on nothing but the clock and the code under test,
such as a server: if it waited for another participant, neither could move.
A scenario therefore uses no more workers than its limit group has
connections, and the task that starts the participants is not one of them.

Time moves when the woken participant resumes, so one that is canceled as it
is woken moves none. A participant that another cancels while it waits on
the clock still counts as waiting until it runs again, because no event loop
tells one task that another task's cancellation is pending. On trio, whose tasks resume
in no fixed order, the clock may then wake the next one first, so
participants cancel nothing but through their task group's failure.
"""

import itertools
import math
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import NoReturn

import anyio

START_WALL = datetime(2026, 1, 1, tzinfo=UTC)
"""The wall-clock time at which a `FakeClock` starts, unless given another."""


class VirtualTimeError(AssertionError):
    """A test broke the virtual-time rule, as by waiting outside a participant."""


class _State(Enum):
    RESERVED = auto()  # counted by `run_participants`, but not yet started
    RUNNING = auto()
    WAITING = auto()


@dataclass(eq=False)
class _Participant:
    state: _State
    task: int | None = None
    # Set when the participant first waits on the clock or finishes, so that
    # `run_participants` can start the next one.
    blocked: anyio.Event | None = None


@dataclass(eq=False)
class _Waiter:
    end: float
    order: int
    owner: _Participant
    event: anyio.Event
    woken: bool = False


class FakeClock:
    """A `Clock` whose time moves by the virtual-time rule alone.

    Both clocks of the port start where the constructor says, and the wall
    clock moves with the monotonic one.
    """

    def __init__(self, *, monotonic: float = 0.0, wall: datetime = START_WALL) -> None:
        """Start the clock.

        Args:
            monotonic: The monotonic time to start at, in seconds.
            wall: The wall-clock time to start at, in UTC.

        Raises:
            ValueError: If `monotonic` is not finite or `wall` is not in UTC.
        """
        if not math.isfinite(monotonic) or wall.utcoffset() != timedelta(0):
            msg = "a fake clock starts at a finite monotonic time and a time in UTC"
            raise ValueError(msg)
        self._start = monotonic
        self._now = monotonic
        self._wall = wall
        self._participants: list[_Participant] = []
        self._by_task: dict[int, _Participant] = {}
        self._waiters: list[_Waiter] = []
        self._order = itertools.count()
        self._violations: list[str] = []

    def monotonic(self) -> float:
        """Return the virtual monotonic time.

        Returns:
            The time, in seconds.
        """
        return self._now

    def wall(self) -> datetime:
        """Return the virtual wall-clock time.

        Returns:
            The start's wall-clock time plus the virtual time that has passed.
        """
        return self._wall + timedelta(seconds=self._now - self._start)

    @property
    def waiting(self) -> int:
        """How many waits are pending."""
        return len(self._waiters)

    @property
    def participants(self) -> int:
        """How many participants there are, those not yet started included."""
        return len(self._participants)

    @property
    def violations(self) -> tuple[str, ...]:
        """Each misuse of the clock so far, in order."""
        return tuple(self._violations)

    async def wait_until(self, when: float) -> None:
        """Wait, as a participant, until the virtual time is at least `when`.

        Args:
            when: A monotonic time, in seconds.

        Raises:
            VirtualTimeError: If the current task is not a participant, or
                `when` is not finite.
        """
        participant = self._participant_of_current_task("wait on the clock")
        if not math.isfinite(when):
            self._fail(f"a participant waited until {when!r}, which is not a time")
        waiter = _Waiter(
            end=max(when, self._now),
            order=next(self._order),
            owner=participant,
            event=anyio.Event(),
        )
        participant.state = _State.WAITING
        self._waiters.append(waiter)
        self._signal_blocked(participant)
        self._advance()
        try:
            await waiter.event.wait()
        except BaseException:
            if not waiter.woken:
                # Canceled while it waited: it runs again, to handle that.
                self._waiters.remove(waiter)
                participant.state = _State.RUNNING
            raise
        # Time moves only once the woken participant runs, so a participant
        # that was canceled as it was woken, as when its task group fails,
        # moves no time.
        self._now = max(self._now, waiter.end)

    @asynccontextmanager
    async def participant(self) -> AsyncGenerator[None]:
        """Make the current task a participant for the length of the block.

        Yields:
            Nothing; the block runs as a participant.

        Raises:
            VirtualTimeError: If the task is already a participant.
        """
        participant = _Participant(state=_State.RUNNING)
        self._bind(participant)
        self._participants.append(participant)
        try:
            yield
        finally:
            self._finish(participant)

    async def run_participants(self, *works: Callable[[], Awaitable[None]]) -> None:
        """Run each work in a task of its own, as the scenario's participants.

        All of them count as participants from the start, so the clock cannot
        move before each has started. Each starts once the one before it has
        first waited on the clock or has finished.

        Args:
            works: The workers, each a function with no arguments.

        Raises:
            VirtualTimeError: If the current task is a participant, which would
                wait on the others and never on the clock.
        """
        if anyio.get_current_task().id in self._by_task:
            self._fail("a participant started participants, which it would wait on")
        slots = [_Participant(state=_State.RESERVED) for _ in works]
        self._participants.extend(slots)
        try:
            async with anyio.create_task_group() as group:
                for slot, work in zip(slots, works, strict=True):
                    blocked = anyio.Event()
                    slot.blocked = blocked
                    group.start_soon(self._runner(slot, work))
                    await blocked.wait()
        finally:
            for slot in slots:
                if slot.state is _State.RESERVED:
                    self._participants.remove(slot)

    def _runner(
        self, slot: _Participant, work: Callable[[], Awaitable[None]]
    ) -> Callable[[], Coroutine[object, object, None]]:
        async def run() -> None:
            self._bind(slot)
            slot.state = _State.RUNNING
            try:
                await work()
            finally:
                self._finish(slot)

        return run

    def _bind(self, participant: _Participant) -> None:
        task = anyio.get_current_task().id
        if task in self._by_task:
            self._fail("a task joined the clock as a participant twice")
        participant.task = task
        self._by_task[task] = participant

    def _finish(self, participant: _Participant) -> None:
        self._participants.remove(participant)
        if participant.task is not None:
            del self._by_task[participant.task]
        self._signal_blocked(participant)
        self._advance()

    def _participant_of_current_task(self, action: str) -> _Participant:
        participant = self._by_task.get(anyio.get_current_task().id)
        if participant is None:
            self._fail(f"a task that is not a participant tried to {action}")
        return participant

    def _signal_blocked(self, participant: _Participant) -> None:
        if participant.blocked is not None:
            participant.blocked.set()

    def _advance(self) -> None:
        # Wake the earliest wait, if every participant is waiting or done.
        if not self._waiters or any(
            participant.state is not _State.WAITING
            for participant in self._participants
        ):
            return
        waiter = min(self._waiters, key=lambda waiter: (waiter.end, waiter.order))
        self._waiters.remove(waiter)
        waiter.woken = True
        waiter.owner.state = _State.RUNNING
        waiter.event.set()

    def _fail(self, message: str) -> NoReturn:
        self._violations.append(message)
        raise VirtualTimeError(message)

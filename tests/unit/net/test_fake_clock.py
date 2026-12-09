# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the virtual-time clock of the tests, `fakes.clock`.

The clock moves, to the earliest pending wait, only when every participant
waits on it or has finished; equal waits wake one at a time, in the order
they began. These tests show that rule, its misuses, and that one scenario
gives one timeline on both backends.
"""

import itertools
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import pytest
from hypothesis import given
from hypothesis import strategies as st

from fakes.clock import START_WALL, FakeClock, VirtualTimeError

if TYPE_CHECKING:
    from provsnap._ports import Clock

type Log = list[tuple[str, float]]


def _waits(
    clock: FakeClock, name: str, times: list[float], log: Log
) -> Callable[[], Awaitable[None]]:
    # A participant that waits until each time in turn and logs when it wakes.
    async def work() -> None:
        for when in times:
            await clock.wait_until(when)
            log.append((name, clock.monotonic()))

    return work


def test_the_clock_starts_where_it_is_told() -> None:
    """Both clocks start at the given times, and the fake is a `Clock`."""
    clock: Clock = FakeClock()
    assert clock.monotonic() == 0.0
    assert clock.wall() == START_WALL == datetime(2026, 1, 1, tzinfo=UTC)
    later = FakeClock(monotonic=100.0, wall=datetime(2026, 6, 1, 12, tzinfo=UTC))
    assert later.monotonic() == 100.0
    assert later.wall() == datetime(2026, 6, 1, 12, tzinfo=UTC)
    assert (later.waiting, later.participants, later.violations) == (0, 0, ())


@pytest.mark.parametrize(
    ("monotonic", "wall"),
    [
        (float("inf"), START_WALL),
        (float("nan"), START_WALL),
        (0.0, START_WALL.replace(tzinfo=None)),
        (0.0, START_WALL.astimezone(timezone(timedelta(hours=-5)))),
    ],
)
def test_the_clock_starts_at_a_real_time(monotonic: float, wall: datetime) -> None:
    """A start that is no time is a defect in the test."""
    with pytest.raises(ValueError, match=r"^a fake clock starts at a finite monotonic"):
        FakeClock(monotonic=monotonic, wall=wall)


@pytest.mark.anyio
async def test_a_lone_participant_moves_the_clock_at_once() -> None:
    """With no other participant, each wait ends at its time; wall time follows."""
    clock = FakeClock(monotonic=10.0)
    async with clock.participant():
        assert clock.participants == 1
        await clock.wait_until(15.5)
        assert clock.monotonic() == 15.5
        assert clock.wall() == START_WALL + timedelta(seconds=5.5)
        await clock.wait_until(12.0)
        assert clock.monotonic() == 15.5
    assert (clock.participants, clock.waiting, clock.violations) == (0, 0, ())


@pytest.mark.anyio
async def test_the_earliest_wait_wakes_first() -> None:
    """Time moves to each pending wait in the order of their times."""
    clock = FakeClock()
    log: Log = []
    await clock.run_participants(
        _waits(clock, "a", [3.0, 4.0], log),
        _waits(clock, "b", [1.0, 5.0], log),
        _waits(clock, "c", [2.0], log),
    )
    assert log == [("b", 1.0), ("c", 2.0), ("a", 3.0), ("a", 4.0), ("b", 5.0)]
    assert (clock.monotonic(), clock.participants, clock.waiting) == (5.0, 0, 0)


@pytest.mark.anyio
async def test_equal_waits_wake_one_at_a_time_in_the_order_they_began() -> None:
    """A tie is broken by the start of the wait, never by scheduling."""
    clock = FakeClock()
    log: Log = []
    await clock.run_participants(
        _waits(clock, "a", [1.0, 2.0], log),
        _waits(clock, "b", [1.0, 2.0], log),
        _waits(clock, "c", [1.0, 2.0], log),
    )
    assert log == [
        ("a", 1.0),
        ("b", 1.0),
        ("c", 1.0),
        ("a", 2.0),
        ("b", 2.0),
        ("c", 2.0),
    ]


@pytest.mark.anyio
async def test_a_wait_for_a_past_time_takes_its_turn() -> None:
    """It ends at the current time, after the waits that began before it."""
    clock = FakeClock()
    log: Log = []
    await clock.run_participants(
        _waits(clock, "a", [2.0, 2.0], log),
        _waits(clock, "b", [2.0, 1.0], log),
        _waits(clock, "c", [3.0], log),
    )
    assert log == [("a", 2.0), ("b", 2.0), ("a", 2.0), ("b", 2.0), ("c", 3.0)]


@pytest.mark.anyio
async def test_time_stands_still_while_a_participant_runs() -> None:
    """A participant that waits for anything but the clock holds time still.

    `b` waits on the clock for 5 while `a` waits for a gate that a task outside
    the scenario opens after many turns of the event loop. Time moves only once
    `a` waits on the clock again, and then first to the earlier time of `a`.
    """
    clock = FakeClock()
    log: Log = []
    gate, entered = anyio.Event(), anyio.Event()

    async def a() -> None:
        entered.set()
        await gate.wait()
        log.append(("a ran", clock.monotonic()))
        await clock.wait_until(1.0)
        log.append(("a", clock.monotonic()))

    async def opener() -> None:
        await entered.wait()
        for _ in range(20):
            await anyio.lowlevel.checkpoint()
        log.append(("opened", clock.monotonic()))
        gate.set()

    async with anyio.create_task_group() as group:
        group.start_soon(opener)
        await clock.run_participants(_waits(clock, "b", [5.0], log), a)
    assert log == [("opened", 0.0), ("a ran", 0.0), ("a", 1.0), ("b", 5.0)]


@pytest.mark.anyio
async def test_no_time_passes_before_every_participant_has_started() -> None:
    """A participant that has not started yet holds the clock as a running one."""
    clock = FakeClock()
    log: Log = []

    async def late() -> None:
        log.append(("late started", clock.monotonic()))
        await clock.wait_until(1.0)
        log.append(("late", clock.monotonic()))

    async def first() -> None:
        await clock.wait_until(0.5)
        log.append(("first", clock.monotonic()))

    await clock.run_participants(first, late)
    assert log == [("late started", 0.0), ("first", 0.5), ("late", 1.0)]


@pytest.mark.anyio
async def test_a_canceled_wait_moves_no_time() -> None:
    """A participant canceled in its wait runs again, and its wait is gone."""
    clock = FakeClock()
    log: Log = []
    scopes: list[anyio.CancelScope] = []
    a_resumed, gate = anyio.Event(), anyio.Event()

    async def a() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await clock.wait_until(10.0)
        log.append(("a canceled", clock.monotonic()))
        a_resumed.set()
        await clock.wait_until(2.0)
        log.append(("a", clock.monotonic()))

    async def b() -> None:
        await gate.wait()
        log.append(("b", clock.monotonic()))

    async def canceler() -> None:
        while clock.waiting == 0:
            await anyio.lowlevel.checkpoint()
        scopes[0].cancel()
        await a_resumed.wait()
        while clock.waiting == 0:
            await anyio.lowlevel.checkpoint()
        gate.set()

    async with anyio.create_task_group() as group:
        group.start_soon(canceler)
        await clock.run_participants(a, b)
    assert scopes[0].cancelled_caught
    assert log == [("a canceled", 0.0), ("b", 0.0), ("a", 2.0)]
    assert (clock.waiting, clock.participants) == (0, 0)


@pytest.mark.anyio
async def test_a_wait_outside_a_participant_fails_the_test() -> None:
    """A hidden background wait fails at once, and stays on the record."""
    clock = FakeClock()
    message = "a task that is not a participant tried to wait on the clock"
    with pytest.raises(VirtualTimeError, match=f"^{message}$"):
        await clock.wait_until(1.0)
    assert clock.violations == (message,)
    assert clock.monotonic() == 0.0
    assert issubclass(VirtualTimeError, AssertionError)


@pytest.mark.anyio
async def test_a_child_of_a_participant_is_not_one() -> None:
    """Only the registered task is a participant, not the tasks it starts."""
    clock = FakeClock()
    errors: list[str] = []

    async def child() -> None:
        try:
            await clock.wait_until(1.0)
        except VirtualTimeError as error:
            errors.append(str(error))

    async with clock.participant(), anyio.create_task_group() as group:
        group.start_soon(child)
    assert errors == ["a task that is not a participant tried to wait on the clock"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("when", "shown"), [(float("inf"), "inf"), (float("nan"), "nan")]
)
async def test_a_wait_until_no_time_fails_the_test(when: float, shown: str) -> None:
    """A wait must end at a finite time."""
    clock = FakeClock()
    message = f"a participant waited until {shown}, which is not a time"
    async with clock.participant():
        with pytest.raises(VirtualTimeError, match=f"^{message}$"):
            await clock.wait_until(when)
    assert clock.violations == (message,)


@pytest.mark.anyio
async def test_a_task_joins_the_clock_once() -> None:
    """A participant that joins again has a defect."""
    clock = FakeClock()
    message = "a task joined the clock as a participant twice"
    async with clock.participant():
        with pytest.raises(VirtualTimeError, match=f"^{message}$"):
            async with clock.participant():
                pass  # pragma: no cover - the block never runs
        assert clock.participants == 1
    assert clock.participants == 0
    assert clock.violations == (message,)


@pytest.mark.anyio
async def test_a_participant_starts_no_participants() -> None:
    """It would wait on them and never on the clock, so neither could move."""
    clock = FakeClock()
    message = "a participant started participants, which it would wait on"
    async with clock.participant():
        with pytest.raises(VirtualTimeError, match=f"^{message}$"):
            await clock.run_participants(_waits(clock, "a", [1.0], []))
    assert (clock.participants, clock.violations) == (0, (message,))


@pytest.mark.anyio
async def test_a_failed_participant_leaves_no_slot_behind() -> None:
    """When a participant fails, those not yet started are no longer counted."""
    clock = FakeClock()

    async def fail() -> None:
        raise ValueError

    async def never() -> None:  # pragma: no cover - the failure cancels it first
        await anyio.sleep_forever()

    with pytest.RaisesGroup(ValueError):
        await clock.run_participants(fail, never)
    assert (clock.participants, clock.waiting) == (0, 0)
    async with clock.participant():
        await clock.wait_until(1.0)
    assert clock.monotonic() == 1.0


@pytest.mark.anyio
async def test_no_participants_is_no_scenario() -> None:
    """Running none returns at once."""
    clock = FakeClock()
    await clock.run_participants()
    assert (clock.monotonic(), clock.participants) == (0.0, 0)


_DELTA = st.sampled_from([-1.0, 0.0, 0.25, 0.5, 1.0, 2.0])
"""A wait's length from the time it begins; a negative one is for a past time."""


def _model(scripts: list[list[float]]) -> Log:
    # The timeline that the rule gives: the workers start in order, each until
    # its first wait, and then the earliest wait, by its end and then by the
    # order it began in, wakes alone.
    now = 0.0
    order = itertools.count()
    pending: list[tuple[float, int, int, int]] = []
    log: Log = []
    for worker, script in enumerate(scripts):
        if script:
            pending.append((max(now + script[0], now), next(order), worker, 0))
    while pending:
        pending.sort()
        end, _, worker, step = pending.pop(0)
        now = max(now, end)
        log.append((str(worker), now))
        if step + 1 < len(scripts[worker]):
            delta = scripts[worker][step + 1]
            pending.append((max(now + delta, now), next(order), worker, step + 1))
    return log


def _run(scripts: list[list[float]], backend: str) -> Log:
    clock = FakeClock()
    log: Log = []

    def worker(name: str, script: list[float]) -> Callable[[], Awaitable[None]]:
        async def work() -> None:
            for delta in script:
                await clock.wait_until(clock.monotonic() + delta)
                log.append((name, clock.monotonic()))

        return work

    async def scenario() -> None:
        await clock.run_participants(
            *(worker(str(index), script) for index, script in enumerate(scripts))
        )

    anyio.run(scenario, backend=backend)
    assert clock.violations == ()
    return log


@given(st.lists(st.lists(_DELTA, max_size=5), min_size=1, max_size=4))
def test_one_scenario_gives_one_timeline_on_both_backends(
    scripts: list[list[float]],
) -> None:
    """The timeline is the rule's, on asyncio and on trio alike.

    The trio backend runs ready tasks in an order it randomizes, so agreement
    on it shows that no step of the timeline rests on scheduling.
    """
    expected = _model(scripts)
    assert _run(scripts, "asyncio") == expected
    assert _run(scripts, "trio") == expected

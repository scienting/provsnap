# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Scenarios of the limiter and the retry rules on the fake clock.

Each scenario sends requests through the limiter as the polite client will.
A worker thinks for a while before each request, asks for its admission under
the group's lock, and waits on the fake clock when told to. Once admitted,
its answer arrives after a latency, waited on the clock, so other requests of
the group may be admitted before it. The answer is either a response head,
which moves the stored time for a pause or a slower rate and counts toward
the breaker, or an error before the head. The request then ends, or tries
again, as the retry rules say. Nothing is sent anywhere, so virtual time
moves only when every worker waits on the clock, as the fake clock's rule
keeps it for the real client.

The scenarios open no socket, no file, and no server, so the mutation run
can select them (ADR 0067). Each runs on asyncio and on trio, and the
property test checks that both give one timeline.
"""

import itertools
import math
import random
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import anyio
import pytest
from hypothesis import given, target
from hypothesis import strategies as st

from fakes.clock import START_WALL, FakeClock
from fakes.stored_time import InMemoryStoredTime
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    TlsFailedError,
)
from provsnap._net.events import ThrottleStatus
from provsnap._net.limiter import (
    Admitted,
    GroupState,
    Instant,
    Politeness,
    Verdict,
    Wait,
    try_admit,
    try_hold,
)
from provsnap._net.policy import (
    PUBCHEM,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    ThrottleHeader,
    with_rate,
)
from provsnap._net.retry import Attempt, Fail, RandomSource, Retries, Retry, Return
from provsnap._net.urls import redact_url
from provsnap._ports import MAX_ATTEMPTS, Headers, Method, Request, ResponseClass

TEXT = "https://localhost:8443/rest/pug/compound/cid/2244/JSON?key=canary"
URL = redact_url(TEXT)
REQUEST = Request(method=Method.GET, url=TEXT, response_class=ResponseClass.API)
NUMBERS = Numbers()
SECOND = timedelta(seconds=1)


def policy(rate: float = 4.0, *, numbers: Numbers = NUMBERS) -> GroupPolicy:
    """Return the policy of the scenarios' group, PubChem's in shape.

    Args:
        rate: The rate, in requests a second.
        numbers: The politeness numbers.

    Returns:
        The policy.
    """
    return GroupPolicy(
        name="fault",
        hosts=(Host(host="localhost", port=8443, kind=HostKind.API),),
        rate=rate,
        max_rate=100.0,
        connections=4,
        throttle_header=ThrottleHeader.X_THROTTLING_CONTROL,
        numbers=numbers,
    )


def head(
    throttling: tuple[str, str, str] | str | None = None,
    retry_after: str | None = None,
) -> Headers:
    """Return the header fields of a scripted response head.

    Args:
        throttling: The three indicators of PubChem's header, or a value
            to send as it is, or `None` for no header.
        retry_after: The value of `Retry-After`, or `None`.

    Returns:
        The header fields.
    """
    fields: list[tuple[str, str]] = []
    if isinstance(throttling, tuple):
        count, time, service = throttling
        value = (
            f"Request Count status: {count} (10%), Request Time status: {time}"
            f" (20%), Service status: {service} (30%)"
        )
        fields.append(("X-Throttling-Control", value))
    elif throttling is not None:
        fields.append(("X-Throttling-Control", throttling))
    if retry_after is not None:
        fields.append(("Retry-After", retry_after))
    return Headers(fields)


@dataclass(frozen=True)
class Answer:
    """What answers one attempt, after a latency.

    Attributes:
        status: The response's status.
        headers: The response's header fields.
        latency: How long after the admission the answer arrives, in seconds.
        error: The class of an error before the response head, which answers
            in place of the response, or `None`.
    """

    status: int = 200
    headers: Headers = field(default_factory=Headers)
    latency: float = 0.0
    error: type[NetworkError] | None = None


type Plan = Sequence[tuple[float, Sequence[Answer]]]
"""A worker's requests: for each, the time it thinks first, in seconds, and the
answers to its attempts, after which every attempt is answered with 200."""


@dataclass(frozen=True)
class Sent:
    """One admission, as the scenario records it."""

    run: int
    worker: int
    monotonic: float
    wall: datetime
    rate: float
    status: ThrottleStatus | None


@dataclass(frozen=True)
class Paused:
    """One pause that a response drew."""

    run: int
    wall: datetime
    seconds: float


@dataclass(frozen=True)
class Held:
    """One move of the stored time that a response asked for."""

    run: int
    wall: datetime
    until: datetime


class Steady:
    """A random source that always draws the same number."""

    def __init__(self, draw: float) -> None:
        """Hold the number.

        Args:
            draw: The number from 0 to 1.
        """
        self._draw = draw

    def random(self) -> float:
        """Draw the number.

        Returns:
            The number.
        """
        return self._draw


@dataclass(frozen=True)
class Run:
    """One run of the user: its own politeness state and retry rules."""

    index: int
    group: GroupState
    retries: Retries


@dataclass
class World:
    """The clock, the stored times that the runs share, and the record."""

    clock: FakeClock = field(default_factory=FakeClock)
    stored: InMemoryStoredTime = field(default_factory=InMemoryStoredTime)
    sent: list[Sent] = field(default_factory=list)
    paused: list[Paused] = field(default_factory=list)
    held: list[Held] = field(default_factory=list)
    outcomes: list[tuple[int, int, str]] = field(default_factory=list)

    def run(self, index: int, group_policy: GroupPolicy, source: RandomSource) -> Run:
        """Start a run with a state of its own, as another process has.

        Args:
            index: The run's number.
            group_policy: The group's policy in that run.
            source: The run's random source.

        Returns:
            The run.
        """
        group = Politeness().group(group_policy)
        return Run(index, group, Retries(group_policy.numbers, source))


type Outcome = Return | Fail | CircuitOpenError


async def admit(world: World, run: Run) -> Admitted | None:
    """Ask for an admission until one is given, or the breaker refuses.

    Args:
        world: The scenario.
        run: The run that asks.

    Returns:
        The admission, or `None` if the breaker is open.
    """
    while True:
        admission = try_admit(world.stored, run.group, world.clock)
        assert admission is not None
        if not isinstance(admission, Wait):
            return admission if isinstance(admission, Admitted) else None
        assert admission.at.monotonic == world.clock.monotonic()
        await world.clock.wait_until(admission.until)


async def send(
    world: World, run: Run, worker: int, answers: Iterator[Answer]
) -> Outcome:
    """Send one request through the limiter, as the polite client will.

    Args:
        world: The scenario.
        run: The run that sends it.
        worker: The worker's number, for the record.
        answers: The answers to its attempts, in turn.

    Returns:
        How the request ended.
    """
    number = 0
    while True:
        number += 1
        admission = await admit(world, run)
        if admission is None:
            with pytest.raises(CircuitOpenError) as caught:
                run.group.check_breaker(url=URL, attempts_used=number - 1)
            return caught.value
        moment = admission.at
        status = run.group.status(moment)
        world.sent.append(
            Sent(
                run.index, worker, moment.monotonic, moment.wall, admission.rate, status
            )
        )
        answer = next(answers)
        if answer.latency:
            await world.clock.wait_until(moment.monotonic + answer.latency)
        step = take(world, run, Attempt(REQUEST, number, URL), answer)
        if not isinstance(step, Retry):
            return step
        if step.backoff:
            await world.clock.wait_until(world.clock.monotonic() + step.backoff)


def take(world: World, run: Run, attempt: Attempt, answer: Answer) -> Outcome | Retry:
    """Take in the answer to one attempt, before the task yields again.

    Args:
        world: The scenario.
        run: The run that sent the attempt.
        attempt: The attempt.
        answer: Its answer, which arrives now.

    Returns:
        How the request ends, or that it is tried again.
    """
    if answer.error is not None:
        error = answer.error(f'the request to "{URL}" failed', url=URL)
        opened = run.group.record_failure(error)
        return run.retries.after_error(attempt, error, opened=opened)
    now = Instant.read(world.clock)
    feedback = run.group.on_response(answer.status, answer.headers, now)
    if feedback.pause is not None:
        world.paused.append(Paused(run.index, now.wall, feedback.pause))
    if feedback.hold_until is not None:
        world.held.append(Held(run.index, now.wall, feedback.hold_until))
        assert try_hold(world.stored, run.group, feedback.hold_until, world.clock)
    if feedback.verdict is Verdict.SUCCESS:
        run.group.record_success()
    return run.retries.after_response(
        attempt, run.group.answer(answer.status, feedback, attempt)
    )


def _shown(outcome: Outcome) -> str:
    if isinstance(outcome, Fail):
        return f"{type(outcome.error).__name__}: {outcome.error}"
    if isinstance(outcome, CircuitOpenError):
        return f"CircuitOpenError: {outcome}"
    return type(outcome).__name__


def worker(
    world: World, run: Run, index: int, plan: Plan
) -> Callable[[], Awaitable[None]]:
    """Return a participant that sends a plan's requests, one after another.

    It records how each request ended in the world's `outcomes`; once the
    breaker is open, each later request is refused before it is sent.

    Args:
        world: The scenario.
        run: The run that the worker belongs to.
        index: The worker's number.
        plan: Its requests.

    Returns:
        The participant's work.
    """

    async def work() -> None:
        for think, answers in plan:
            if think:
                await world.clock.wait_until(world.clock.monotonic() + think)
            stream = itertools.chain(answers, itertools.repeat(Answer()))
            outcome = await send(world, run, index, stream)
            world.outcomes.append((run.index, index, _shown(outcome)))

    return work


def each(*answers: Answer) -> Plan:
    """Return a plan of one request for each answer, with no time to think.

    Args:
        answers: The answer to the first attempt of each request.

    Returns:
        The plan.
    """
    return [(0.0, [answer]) for answer in answers]


def _gaps(sent: Sequence[Sent]) -> list[float]:
    return [
        later.monotonic - earlier.monotonic
        for earlier, later in itertools.pairwise(sent)
    ]


# Storms that end at the breaker.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "first"),
    [(503, NUMBERS.pause_after_503), (429, NUMBERS.pause_after_429)],
)
async def test_a_storm_ends_at_the_breaker_after_four_doubling_pauses(
    status: int, first: float
) -> None:
    """A host that answers only 503, or only 429, pauses and then ends the run.

    The pauses are those of the group's schedule, doubling from its first. The
    fifth failure opens the breaker, so the request that drew it ends with the
    error of an open breaker, which names its status, and the next request is
    refused before it is sent.
    """
    world = World()
    run = world.run(0, policy(), Steady(0.5))
    threshold = NUMBERS.breaker_threshold
    storm = [Answer(status)] * threshold
    await world.clock.run_participants(
        worker(world, run, 0, [(0.0, storm), (0.0, storm)])
    )
    pauses = [first * 2**n for n in range(threshold - 1)]
    assert [paused.seconds for paused in world.paused][: threshold - 1] == pauses
    assert pauses == [first, 2 * first, 4 * first, 8 * first]
    starts = [sum(pauses[:n]) for n in range(threshold)]
    assert [sent.monotonic for sent in world.sent] == starts
    assert world.outcomes == [
        (
            0,
            0,
            (
                f'CircuitOpenError: the request to "{URL}" was answered with status'
                f" {status}, which opened the circuit breaker of the limit group fault"
                f" after {threshold} consecutive failed attempts"
            ),
        ),
        (
            0,
            0,
            (
                f'CircuitOpenError: the request to "{URL}" was not sent: the circuit'
                " breaker of the limit group fault opened after"
                f" {threshold} consecutive failed attempts, the last of which was"
                f" answered with status {status}"
            ),
        ),
    ]
    assert world.clock.violations == ()


@pytest.mark.anyio
async def test_an_error_that_opens_the_breaker_ends_its_request_as_itself() -> None:
    """With attempts left, it is not tried again; later requests name its code."""
    world = World()
    numbers = Numbers(breaker_threshold=3)
    run = world.run(0, policy(numbers=numbers), Steady(0.5))
    failing = [Answer(error=ConnectFailedError)] * MAX_ATTEMPTS
    await world.clock.run_participants(
        worker(world, run, 0, [(0.0, failing), (0.0, failing)])
    )
    backoffs = [0.5 * numbers.backoff_base * 2**n for n in range(2)]
    assert [sent.monotonic for sent in world.sent] == [
        0.0,
        backoffs[0],
        backoffs[0] + backoffs[1],
    ]
    assert world.outcomes == [
        (0, 0, f'ConnectFailedError: the request to "{URL}" failed'),
        (
            0,
            0,
            (
                f'CircuitOpenError: the request to "{URL}" was not sent: the circuit'
                " breaker of the limit group fault opened after 3 consecutive failed"
                " attempts, the last of which failed with net.connect_failed"
            ),
        ),
    ]


@pytest.mark.anyio
async def test_a_black_200_that_opens_the_breaker_is_not_returned() -> None:
    """Below the threshold it is returned; at it, its request ends with the error."""
    world = World()
    numbers = Numbers(breaker_threshold=2)
    run = world.run(0, policy(numbers=numbers), Steady(0.5))
    black = Answer(headers=head(("Green", "Green", "Black")))
    await world.clock.run_participants(worker(world, run, 0, each(black, black)))
    assert [sent.monotonic for sent in world.sent] == [0.0, numbers.pause_after_503]
    assert world.outcomes == [
        (0, 0, "Return"),
        (
            0,
            0,
            (
                f'CircuitOpenError: the request to "{URL}" was answered with status'
                " 200 and a Black throttling status, which opened the circuit breaker"
                " of the limit group fault after 2 consecutive failed attempts"
            ),
        ),
    ]


# A pause binds every request that has not been sent.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "pause"),
    [(503, NUMBERS.pause_after_503), (429, NUMBERS.pause_after_429)],
)
async def test_four_waiting_requests_wait_out_a_pause_that_the_first_draws(
    status: int, pause: float
) -> None:
    """Requests that were waiting for their slots when it began are not sent in it.

    None of them kept the admission it would have had: each asks again when it
    wakes, finds the pause, and waits it out; after it, the group runs at half
    its rate.
    """
    world = World()
    start = START_WALL + SECOND
    world.stored.update("fault", lambda _: start)
    group_policy = policy()
    run = world.run(0, group_policy, Steady(0.5))
    plans = [each(Answer(status)), each(Answer()), each(Answer()), each(Answer())]
    await world.clock.run_participants(
        *(worker(world, run, index, plan) for index, plan in enumerate(plans))
    )
    end = 1.0 + pause
    interval = 1 / (group_policy.rate * NUMBERS.rate_after_pause)
    assert [(sent.worker, sent.monotonic) for sent in world.sent] == [
        (0, 1.0),
        (0, end),
        (1, end + interval),
        (2, end + 2 * interval),
        (3, end + 3 * interval),
    ]
    assert sorted(world.outcomes) == [(0, index, "Return") for index in range(4)]


@pytest.mark.anyio
async def test_a_late_response_binds_the_requests_not_yet_sent() -> None:
    """A 503 that arrives after later admissions pauses the requests after it."""
    world = World()
    group_policy = policy()
    run = world.run(0, group_policy, Steady(0.5))
    latency = 0.6
    await world.clock.run_participants(
        worker(world, run, 0, each(Answer(503, latency=latency))),
        worker(world, run, 1, each(Answer(), Answer(), Answer())),
    )
    interval = 1 / group_policy.rate
    end = latency + NUMBERS.pause_after_503
    halved = 1 / (group_policy.rate * NUMBERS.rate_after_pause)
    assert [(sent.worker, sent.monotonic) for sent in world.sent] == [
        (0, 0.0),
        (1, interval),
        (1, 2 * interval),
        (0, end),
        (1, end + halved),
    ]


@pytest.mark.anyio
async def test_a_pause_reaches_another_run_which_keeps_its_full_rate() -> None:
    """The pause is in the stored time that the runs share; the halved rate is not."""
    world = World()
    group_policy = policy()
    first = world.run(1, group_policy, Steady(0.5))
    second = world.run(2, group_policy, Steady(0.5))
    await world.clock.run_participants(
        worker(world, first, 0, each(Answer(503), Answer(), Answer(), Answer())),
        worker(world, second, 1, each(Answer(), Answer(), Answer(), Answer())),
    )
    pause = NUMBERS.pause_after_503
    assert (world.sent[0].run, world.sent[0].monotonic) == (1, 0.0)
    later = world.sent[1:]
    assert min(sent.monotonic for sent in later) == pause
    halved = group_policy.rate * NUMBERS.rate_after_pause
    assert {sent.rate for sent in later if sent.run == 1} == {halved}
    assert {sent.rate for sent in later if sent.run == 2} == {group_policy.rate}
    for earlier, after in itertools.pairwise(world.sent):
        assert after.monotonic - earlier.monotonic >= 1 / earlier.rate


# Slow rates, whose interval passes the longest pause.


@pytest.mark.anyio
async def test_a_rate_slower_than_the_longest_pause_spaces_its_requests() -> None:
    """At 0.001 a second, each request follows the last by 1,000 seconds."""
    world = World()
    rate = 0.001
    run = world.run(0, policy(rate), Steady(0.5))
    await world.clock.run_participants(
        worker(world, run, 0, each(Answer(), Answer(), Answer()))
    )
    assert [sent.monotonic for sent in world.sent] == [0.0, 1 / rate, 2 / rate]


@pytest.mark.anyio
async def test_a_rate_halved_past_the_longest_pause_spaces_its_requests() -> None:
    """At 1/200 a second, halved after a pause, the next request waits 400 seconds.

    The 503 states a wait longer than the first admission's interval, so the
    retry is admitted at the end of the pause, inside the halved window.
    """
    world = World()
    rate = 1 / 200
    stated = 250.0
    run = world.run(0, policy(rate), Steady(0.5))
    unavailable = Answer(503, head(retry_after=f"{stated:.0f}"))
    await world.clock.run_participants(
        worker(world, run, 0, each(unavailable, Answer()))
    )
    assert 1 / rate < stated < NUMBERS.retry_after_max
    halved = 1 / (rate * NUMBERS.rate_after_pause)
    assert halved > NUMBERS.longest_pause
    assert [sent.monotonic for sent in world.sent] == [0.0, stated, stated + halved]


@pytest.mark.anyio
async def test_a_request_after_the_halved_window_waits_for_its_run_s_own_slot() -> None:
    """At 1/200 a second, a request that asks after a halved retry still waits.

    A 503 that states 250 seconds pauses the run, its retry is admitted at the
    end of the pause at the halved rate, and the run's next request asks 31
    seconds later, once the halved window has passed. The slot of the retry,
    400 seconds on, then lies beyond the full rate's bound, and the run's own
    slot still holds the request.
    """
    world = World()
    rate = 1 / 200
    stated = 250.0
    run = world.run(0, policy(rate), Steady(0.5))
    unavailable = Answer(503, head(retry_after=f"{stated:.0f}"))
    think = NUMBERS.recent_window + 1.0
    await world.clock.run_participants(
        worker(world, run, 0, [(0.0, [unavailable]), (think, [Answer()])])
    )
    halved = 1 / (rate * NUMBERS.rate_after_pause)
    assert halved - think > max(NUMBERS.longest_pause, 1 / rate)
    assert [sent.monotonic for sent in world.sent] == [0.0, stated, stated + halved]


@pytest.mark.anyio
async def test_a_slow_run_keeps_its_rate_beside_a_fast_one() -> None:
    """One run at one request per 400 seconds, another at 4 a second, on PubChem.

    The fast run reads each slot of the slow one as damaged, but the slow run
    still keeps its own rate, and no second of the group holds more than
    PubChem's maximum.
    """
    world = World()
    slow_rate = 1 / 400
    slow = world.run(0, with_rate(PUBCHEM, slow_rate), Steady(0.5))
    fast = world.run(1, PUBCHEM, Steady(0.5))
    took = Answer(latency=0.1)
    await world.clock.run_participants(
        worker(world, slow, 0, each(took, took)),
        worker(world, slow, 1, each(took, took)),
        worker(world, fast, 2, each(*[took] * 120)),
        worker(world, fast, 3, each(*[took] * 120)),
    )
    own = [sent for sent in world.sent if sent.run == 0]
    assert len(own) == 4
    # Each slow slot holds the group for the longest pause, at most.
    later = [sent.monotonic for sent in world.sent if sent.run == 1]
    assert min(later) == PUBCHEM.numbers.longest_pause
    assert _gaps(own) == [1 / slow_rate] * 3
    assert len(world.sent) == 4 + 240
    assert PUBCHEM.max_rate is not None
    sent = sorted(world.sent, key=lambda item: item.wall)
    for index, first in enumerate(sent):
        window = [item for item in sent[index:] if item.wall < first.wall + SECOND]
        assert len(window) <= PUBCHEM.max_rate


@pytest.mark.anyio
async def test_a_retry_after_too_long_that_opens_the_breaker_ends_with_it() -> None:
    """The open breaker's error wins over the wait that is too long."""
    world = World()
    numbers = Numbers(breaker_threshold=2)
    run = world.run(0, policy(numbers=numbers), Steady(0.5))
    too_long = f"{numbers.retry_after_max + 1:.0f}"
    answers = [Answer(503), Answer(503, head(retry_after=too_long))]
    await world.clock.run_participants(worker(world, run, 0, [(0.0, answers)]))
    assert [sent.monotonic for sent in world.sent] == [0.0, numbers.pause_after_503]
    assert world.outcomes == [
        (
            0,
            0,
            (
                f'CircuitOpenError: the request to "{URL}" was answered with status'
                " 503, which opened the circuit breaker of the limit group fault"
                " after 2 consecutive failed attempts"
            ),
        ),
    ]


@pytest.mark.anyio
async def test_a_pause_reaches_a_run_at_the_same_slow_rate() -> None:
    """At 1/200 a second, a second pause of one run holds the other run too.

    The first run's 503 states 250 seconds; its retry, at the halved rate,
    draws a second 503 that pauses the group until 270 seconds. The second run
    asks at 260 seconds, inside that pause, and waits: the slot that the first
    run wrote is never more than the longest pause ahead, so it reads as real.
    """
    world = World()
    rate = 1 / 200
    first = world.run(0, policy(rate), Steady(0.5))
    second = world.run(1, policy(rate), Steady(0.5))
    stated = 250.0
    answers = [Answer(503, head(retry_after=f"{stated:.0f}")), Answer(503)]
    asked = stated + NUMBERS.pause_after_503
    await world.clock.run_participants(
        worker(world, first, 0, [(0.0, answers)]),
        worker(world, second, 1, [(asked, [Answer()])]),
    )
    end = stated + 2 * NUMBERS.pause_after_503
    assert stated < asked < end
    assert not [s for s in world.sent if s.run == 1 and stated < s.monotonic < end]
    written = stated + NUMBERS.longest_pause
    assert [(sent.run, sent.monotonic) for sent in world.sent] == [
        (0, 0.0),
        (0, stated),
        (1, written),
        (0, written + 1 / rate),
    ]


# The rate follows the throttling status.


@pytest.mark.anyio
async def test_red_holds_the_group_to_the_rate_at_red_for_the_window() -> None:
    """From the first Red to the window after the last, one request each interval."""
    world = World()
    group_policy = policy()
    run = world.run(0, group_policy, Steady(0.5))
    red = Answer(headers=head(("Green", "Green", "Red")))
    green = Answer(headers=head(("Green", "Green", "Green")))
    reds = 3
    window = NUMBERS.recent_window
    slow = 1 / NUMBERS.rate_at_red
    greens = int(window / slow) + 4
    await world.clock.run_participants(
        worker(world, run, 0, each(*[red] * reds, *[green] * greens))
    )
    last_red = world.sent[reds - 1].monotonic
    gaps = _gaps(world.sent)
    later = world.sent[1:]
    during = [
        gap
        for gap, sent in zip(gaps, later, strict=True)
        if sent.monotonic <= last_red + window
    ]
    after = [
        gap
        for gap, sent in zip(gaps, later, strict=True)
        if sent.monotonic > last_red + window
    ]
    assert during == [slow] * len(during)
    assert len(during) == reds - 1 + int(window / slow)
    assert after == [1 / group_policy.rate] * len(after)
    assert after
    for sent in later:
        if sent.status is ThrottleStatus.RED:
            assert sent.rate == NUMBERS.rate_at_red


@pytest.mark.anyio
async def test_yellow_keeps_the_interval() -> None:
    """A stretch of Yellow is admitted at the same interval as Green before it."""
    world = World()
    group_policy = policy()
    run = world.run(0, group_policy, Steady(0.5))
    green = Answer(headers=head(("Green", "Green", "Green")))
    yellow = Answer(headers=head(("Yellow", "Yellow", "Yellow")))
    answers = [green] * 3 + [yellow] * 6 + [green] * 3
    await world.clock.run_participants(worker(world, run, 0, each(*answers)))
    assert _gaps(world.sent) == [1 / group_policy.rate] * (len(answers) - 1)
    assert {sent.rate for sent in world.sent} == {group_policy.rate}


@pytest.mark.anyio
async def test_a_retry_waits_its_backoff_and_then_for_the_limiter() -> None:
    """A retry after a 500 is not sent before the group's next slot."""
    world = World()
    group_policy = policy()
    draw = 0.1
    run = world.run(0, group_policy, Steady(draw))
    await world.clock.run_participants(worker(world, run, 0, each(Answer(500))))
    backoff = draw * NUMBERS.backoff_base
    assert backoff < 1 / group_policy.rate
    assert [sent.monotonic for sent in world.sent] == [0.0, 1 / group_policy.rate]
    assert world.outcomes == [(0, 0, "Return")]


@pytest.mark.anyio
async def test_a_retry_after_on_a_redirect_holds_the_group() -> None:
    """The stated time pauses every request of the group.

    The redirected worker's next request stands for its hop, which waits out the
    pause as any other request of the group does.
    """
    world = World()
    group_policy = policy()
    run = world.run(0, group_policy, Steady(0.5))
    redirect = Answer(302, head(retry_after="20"))
    await world.clock.run_participants(
        worker(world, run, 0, each(redirect, Answer())),
        worker(world, run, 1, each(Answer())),
    )
    assert [(sent.worker, sent.monotonic) for sent in world.sent] == [
        (0, 0.0),
        (0, 20.0),
        (1, 20.0 + 1 / (group_policy.rate * NUMBERS.rate_after_pause)),
    ]


# The property of the rate.

COLORS = st.sampled_from(["Green", "Yellow", "Red", "Black"])
STATUSES = st.sampled_from(
    [
        *(200, 200, 200, 200, 204),
        *(301, 302, 303, 307, 308),
        *(404, 429, 500, 502, 503, 503, 504),
    ]
)
ERRORS = st.sampled_from(
    [None] * 12 + [ConnectFailedError, PhaseTimeoutError, ProtocolError, TlsFailedError]
)
ANSWERS = st.builds(
    Answer,
    status=STATUSES,
    headers=st.builds(
        head,
        throttling=st.one_of(
            st.none(), st.tuples(COLORS, COLORS, COLORS), st.just("Red")
        ),
        retry_after=st.sampled_from(
            [None, None, "0", "1", "3", "45", "301", "Thu, 01 Jan 2026 00:00:30 GMT"]
        ),
    ),
    latency=st.sampled_from([0.0, 0.0, 0.05, 0.2, 0.6, 1.3, 2.5]),
    error=ERRORS,
)
THINK = st.sampled_from([0.0, 0.0, 0.1, 0.4, 1.7, 5.0, 33.0])
PLANS = st.lists(
    st.tuples(THINK, st.lists(ANSWERS, min_size=1, max_size=5)), min_size=1, max_size=6
)
# Rates down to one request per 1,000 seconds, whose interval passes the
# longest pause, and rates from one per 300 seconds, whose interval passes it
# only when a pause halves the rate.
RATES = st.sampled_from(
    [0.001, 0.0025, 0.005, 0.1, 0.3, 0.5, 0.8, 1.0, 2.5, 3.0, 4.0, 5.0, 10.0, 50.0]
)
RUNS = st.lists(
    st.tuples(RATES, st.lists(PLANS, min_size=1, max_size=4)), min_size=1, max_size=3
)
THRESHOLDS = st.sampled_from([3, NUMBERS.breaker_threshold, 50])


@dataclass(frozen=True)
class Scenario:
    """What Hypothesis draws: the runs, the breaker's threshold, and a seed."""

    runs: list[tuple[float, list[Plan]]]
    threshold: int
    seed: int


@dataclass(frozen=True)
class Timeline:
    """What one scenario recorded."""

    sent: tuple[Sent, ...]
    paused: tuple[Paused, ...]
    held: tuple[Held, ...]
    outcomes: tuple[tuple[int, int, str], ...]


def _timeline(scenario: Scenario, backend: str) -> Timeline:
    world = World()
    works: list[Callable[[], Awaitable[None]]] = []
    numbers = Numbers(breaker_threshold=scenario.threshold)
    for index, (rate, plans) in enumerate(scenario.runs):
        source = random.Random(scenario.seed + index)  # noqa: S311 - jitter, not a secret
        run = world.run(index, policy(rate, numbers=numbers), source)
        works.extend(
            worker(world, run, number, plan) for number, plan in enumerate(plans)
        )

    async def participants() -> None:
        await world.clock.run_participants(*works)

    anyio.run(participants, backend=backend)
    assert world.clock.violations == ()
    return Timeline(
        tuple(world.sent),
        tuple(world.paused),
        tuple(world.held),
        tuple(world.outcomes),
    )


def _check_zero_burst(sent: Sequence[Sent], longest: float) -> None:
    # Admissions in time order. Each is at least one interval of the earlier
    # one's rate after it, or `longest` where that is shorter. So no
    # half-open second holds more than the highest such rate among them,
    # rounded up to a whole request.
    for earlier, later in itertools.pairwise(sent):
        spacing = min(1 / earlier.rate, longest)
        assert later.wall - earlier.wall >= timedelta(seconds=spacing)
    for index, first in enumerate(sent):
        window = [item for item in sent[index:] if item.wall < first.wall + SECOND]
        fastest = max(max(item.rate, 1 / longest) for item in window)
        assert len(window) <= math.ceil(fastest)


@given(
    st.builds(
        Scenario,
        runs=RUNS,
        threshold=THRESHOLDS,
        seed=st.integers(0, 2**32 - 1),
    )
)
def test_no_window_holds_more_admissions_than_the_rate_in_force(
    scenario: Scenario,
) -> None:
    """Zero burst, for any pattern of requests, answers, and throttling headers.

    Requests come after a time to think, answers after a latency, so a
    response may arrive after later admissions, and some attempts end in an
    error before the head. Any two admissions of one run are at least one
    interval of the earlier one's rate apart, whatever its rate. So no
    half-open window of one second holds more of them than the highest rate
    in force at them, rounded up to a whole request, since a rate below one a
    second still admits one. Across the runs that share the group's stored
    time, the same holds with each interval cut to the longest pause, past
    which nothing is written. Nothing is admitted during a pause or before a
    response's hold of the stored time ends, whichever run drew it. A run's
    rate is capped at Red and halved after its own pauses, and the timeline is
    the same on asyncio and on trio.
    """
    timeline = _timeline(scenario, "asyncio")
    assert _timeline(scenario, "trio") == timeline
    # Steer the search toward busy scenarios, whose windows are full.
    target(float(len(timeline.sent)), label="admissions")
    sent = sorted(timeline.sent, key=lambda item: item.wall)
    rates = [rate for rate, _ in scenario.runs]
    for run in range(len(rates)):
        _check_zero_burst([item for item in sent if item.run == run], math.inf)
    # Across runs, each admission holds the group for its interval, but no
    # longer than the longest pause, past which nothing is written.
    _check_zero_burst(sent, NUMBERS.longest_pause)
    for held in timeline.held:
        assert not [item for item in sent if held.wall < item.wall < held.until]
    for pause in timeline.paused:
        end = pause.wall + timedelta(seconds=pause.seconds)
        assert not [item for item in sent if pause.wall < item.wall < end]
        halved = rates[pause.run] * NUMBERS.rate_after_pause
        after = end + timedelta(seconds=NUMBERS.recent_window)
        for item in sent:
            if item.run == pause.run and end <= item.wall < after:
                assert item.rate <= halved
    for item in sent:
        if item.status in {ThrottleStatus.RED, ThrottleStatus.BLACK}:
            assert item.rate <= NUMBERS.rate_at_red

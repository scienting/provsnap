# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the limiter, `provsnap._net.limiter`, one decision at a time.

Each test hands the limiter its moments, so time moves only as the test
says, and every number comes from the policy. The scenarios that run whole
requests on the fake clock, and the property of the rate, are in
`test_limiter_scenarios.py`.
"""

import math
from datetime import UTC, datetime, timedelta

import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.stored_time import InMemoryStoredTime
from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    CeilingExceededError,
    CircuitOpenError,
    ConnectFailedError,
    DeadlineExceededError,
    EncodingRefusedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    ResponseTooLargeError,
    RetriesExhaustedError,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.events import HeaderState, ThrottleStatus, WaitReason
from provsnap._net.limiter import (
    BREAKER_ERRORS,
    Admitted,
    Feedback,
    GroupState,
    Instant,
    Politeness,
    Refused,
    StoredTime,
    Verdict,
    Wait,
    counts_toward_breaker,
    hold,
    read_throttling,
    stored_time_in_force,
    try_admit,
    try_hold,
    verdict,
)
from provsnap._net.policy import (
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    ThrottleHeader,
    with_rate,
)
from provsnap._net.retry import Answer, Attempt
from provsnap._net.urls import redact_url
from provsnap._ports import Headers, Method, Request, ResponseClass

START = datetime(2026, 12, 1, tzinfo=UTC)
HEADER = ThrottleHeader.X_THROTTLING_CONTROL
TEXT = "https://localhost:8443/rest/pug/compound/cid/2244/JSON?key=canary"
URL = redact_url(TEXT)
REQUEST = Request(method=Method.GET, url=TEXT, response_class=ResponseClass.API)
GREEN, YELLOW, RED, BLACK = (
    ThrottleStatus.GREEN,
    ThrottleStatus.YELLOW,
    ThrottleStatus.RED,
    ThrottleStatus.BLACK,
)


def at(seconds: float) -> Instant:
    """Return the moment `seconds` after the start, on both clocks.

    Args:
        seconds: The time since the start.

    Returns:
        The moment.
    """
    return Instant(seconds, START + timedelta(seconds=seconds))


def policy(
    rate: float = 4.0,
    *,
    header: ThrottleHeader | None = HEADER,
    numbers: Numbers | None = None,
    name: str = "fault",
) -> GroupPolicy:
    """Return a group's policy for the tests: one API origin on loopback.

    Args:
        rate: The rate, in requests a second.
        header: The throttling header, or `None`.
        numbers: The politeness numbers, or the defaults.
        name: The group's name.

    Returns:
        The policy.
    """
    return GroupPolicy(
        name=name,
        hosts=(Host(host="localhost", port=8443, kind=HostKind.API),),
        rate=rate,
        max_rate=10.0,
        connections=4,
        throttle_header=header,
        numbers=numbers or Numbers(),
    )


def throttling(
    count: str = "Green", time: str = "Green", service: str = "Green"
) -> Headers:
    """Return a response head with PubChem's throttling header.

    Args:
        count: The Request Count status.
        time: The Request Time status.
        service: The Service status.

    Returns:
        The header fields.
    """
    value = (
        f"Request Count status: {count} (10%), Request Time status: {time} (20%),"
        f" Service status: {service} (30%)"
    )
    return Headers([("X-Throttling-Control", value)])


def retry_after(value: str) -> Headers:
    """Return a response head that states a `Retry-After`.

    Args:
        value: The field's value.

    Returns:
        The header fields.
    """
    return Headers([("Retry-After", value)])


def _span(seconds: float) -> timedelta:
    # A time in whole microseconds, rounded up, as the stored time keeps it.
    return timedelta(microseconds=math.ceil(seconds * 1_000_000))


def _error(kind: type[NetworkError]) -> NetworkError:
    return kind("failed", url=URL)


# The throttling header.


@pytest.mark.parametrize(
    ("indicators", "expected"),
    [
        (("Green", "Green", "Green"), GREEN),
        (("Yellow", "Green", "Green"), YELLOW),
        (("Green", "Green", "Yellow"), YELLOW),
        (("Red", "Green", "Green"), RED),
        (("Green", "Red", "Green"), RED),
        (("Green", "Green", "Red"), RED),
        (("Yellow", "Red", "Yellow"), RED),
        (("Black", "Green", "Green"), BLACK),
        (("Green", "Black", "Red"), BLACK),
        (("Green", "Green", "Black"), BLACK),
    ],
)
def test_the_header_reports_the_worst_of_its_three_indicators(
    indicators: tuple[str, str, str], expected: ThrottleStatus
) -> None:
    """Any indicator can set the status, Service status among them."""
    assert read_throttling(throttling(*indicators), HEADER) is expected


@pytest.mark.parametrize(
    "value",
    [
        (
            "Request Count status: Green (0%), Request Time status: Green (0%),"
            " Service status: Green (20%)"
        ),
        (
            "Service status: Red (77%), Request Count status: Green (0%),"
            " Request Time status: Green (0%)"
        ),
        (
            "Request Count status: Green (0%),Request Time status: Green (100%) ,"
            "\tService status: Red (93%) "
        ),
    ],
)
def test_the_header_is_read_in_any_order_and_with_optional_white_space(
    value: str,
) -> None:
    """PubChem's own form reads, and so do forms in another order or spacing."""
    expected = RED if "Red" in value else GREEN
    for name in ("X-Throttling-Control", "x-throttling-control"):
        assert read_throttling(Headers([(name, value)]), HEADER) is expected


def test_a_missing_header_is_reported_as_missing() -> None:
    """A response without the header reports why it has no status."""
    assert read_throttling(Headers(), HEADER) is HeaderState.MISSING
    other = Headers([("X-Throttling", "Request Count status: Red (90%)")])
    assert read_throttling(other, HEADER) is HeaderState.MISSING


@pytest.mark.parametrize(
    "value",
    [
        "",
        "Green",
        "Request Count status: Red (90%), Request Time status: Green (0%)",
        (
            "Request Count status: Red (90%), Request Time status: Green (0%),"
            " Service status: Green (2%), Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90%), Request Count status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90%), Request Time status: Green (0%),"
            " Server status: Green (2%)"
        ),
        (
            "Request Count status: red (90%), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Busy (90%), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (%), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red(90%), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90%); Request Time status: Green (0%);"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90%), Request Time status: Green (0%),"
            " Service status: Green (2%),"
        ),
        (
            "\xa0Request Count status: Red (90%), Request Time status: Green (0%),"
            " Service status: Green (2%)"
        ),
        (
            "Request Count status: Red (90%), Request Time status: Green (0%),"
            "\r Service status: Green (2%)"
        ),
    ],
)
def test_a_header_that_does_not_parse_is_reported_as_invalid(value: str) -> None:
    """Anything but the three indicators, each once, in PubChem's format."""
    headers = Headers([("X-Throttling-Control", value)])
    assert read_throttling(headers, HEADER) is HeaderState.INVALID


def test_a_header_given_twice_does_not_parse() -> None:
    """Two fields join into one value of six indicators, which is not the format."""
    one = "Request Count status: Red (90%), Request Time status: Green (0%), "
    two = "Service status: Green (2%)"
    headers = Headers([("X-Throttling-Control", one + two)] * 2)
    assert read_throttling(headers, HEADER) is HeaderState.INVALID


# What a response means to the circuit breaker.


@pytest.mark.parametrize(
    ("status", "reading", "expected"),
    [
        (200, None, Verdict.SUCCESS),
        (204, GREEN, Verdict.SUCCESS),
        (206, RED, Verdict.SUCCESS),
        (301, YELLOW, Verdict.SUCCESS),
        (399, HeaderState.MISSING, Verdict.SUCCESS),
        (200, HeaderState.INVALID, Verdict.SUCCESS),
        (400, None, Verdict.NEUTRAL),
        (404, RED, Verdict.NEUTRAL),
        (428, None, Verdict.NEUTRAL),
        (430, None, Verdict.NEUTRAL),
        (499, None, Verdict.NEUTRAL),
        (429, None, Verdict.FAILURE),
        (429, GREEN, Verdict.FAILURE),
        (500, None, Verdict.FAILURE),
        (501, None, Verdict.FAILURE),
        (503, GREEN, Verdict.FAILURE),
        (599, None, Verdict.FAILURE),
        (200, BLACK, Verdict.FAILURE),
        (404, BLACK, Verdict.FAILURE),
    ],
)
def test_the_verdict_of_a_response(
    status: int, reading: ThrottleStatus | HeaderState | None, expected: Verdict
) -> None:
    """A 5xx, a 429, or Black fails; another 4xx is neutral; the rest succeed."""
    assert verdict(status, reading) is expected


@pytest.mark.parametrize(
    ("kind", "counts"),
    [
        (ConnectFailedError, True),
        (TlsFailedError, True),
        (PhaseTimeoutError, True),
        (ProtocolError, True),
        (DeadlineExceededError, False),
        (EncodingRefusedError, False),
        (ResponseTooLargeError, False),
        (RetriesExhaustedError, False),
        (UrlNotAllowedError, False),
        (CeilingExceededError, False),
    ],
)
def test_which_errors_count_toward_the_breaker(
    kind: type[NetworkError], *, counts: bool
) -> None:
    """A failure to connect, a certificate among them, a timeout, or a bad body."""
    assert counts_toward_breaker(_error(kind)) is counts
    assert (kind in BREAKER_ERRORS) is counts


# The stored time and its moves.

LONGEST = Numbers().longest_pause
"""The longest pause, past which no time is written to the stored time."""

QUARTER = 0.25
"""The interval of the tests' default rate, 4 a second."""


def test_a_stored_time_up_to_the_longest_pause_ahead_is_in_force() -> None:
    """A time in the past, now, or as far ahead as any pause, is read as it is."""
    numbers = Numbers()
    longest = timedelta(seconds=numbers.longest_pause)
    for stored in (START - timedelta(days=1), START, START + longest):
        assert stored_time_in_force(stored, START, numbers, QUARTER) == stored
    assert stored_time_in_force(None, START, numbers, QUARTER) is None


def test_a_stored_time_further_ahead_than_the_longest_pause_is_absent() -> None:
    """A time no rule could write is read as no time at all."""
    numbers = Numbers()
    longest = timedelta(seconds=numbers.longest_pause)
    beyond = START + longest + timedelta(microseconds=1)
    assert stored_time_in_force(beyond, START, numbers, QUARTER) is None
    far = START + timedelta(days=365)
    assert stored_time_in_force(far, START, numbers, QUARTER) is None
    short = Numbers(
        retry_after_max=5.0,
        pause_after_503=2.0,
        pause_after_503_max=4.0,
        pause_after_429_max=3.0,
    )
    assert short.longest_pause == 5.0
    five = START + timedelta(seconds=5)
    assert stored_time_in_force(five, START, short, QUARTER) == five
    six = START + timedelta(seconds=6)
    assert stored_time_in_force(six, START, short, QUARTER) is None


def test_a_stored_time_up_to_a_slow_interval_ahead_is_in_force() -> None:
    """An interval longer than the longest pause widens the bound to itself."""
    numbers = Numbers()
    interval = numbers.longest_pause * 3
    ahead = START + timedelta(seconds=interval)
    assert stored_time_in_force(ahead, START, numbers, interval) == ahead
    beyond = ahead + timedelta(microseconds=1)
    assert stored_time_in_force(beyond, START, numbers, interval) is None
    assert stored_time_in_force(ahead, START, numbers, QUARTER) is None


def test_a_hold_moves_the_stored_time_to_at_least_its_time() -> None:
    """An earlier or absent time moves forward, and a later one stays."""
    numbers = Numbers()
    until = START + timedelta(seconds=10)
    assert hold(None, until, START, numbers, QUARTER) == until
    earlier = START + timedelta(seconds=3)
    assert hold(earlier, until, START, numbers, QUARTER) == until
    assert hold(until, until, START, numbers, QUARTER) == until
    later = START + timedelta(seconds=12)
    assert hold(later, until, START, numbers, QUARTER) == later


def test_a_hold_replaces_a_stored_time_that_cannot_be_real() -> None:
    """A time beyond both bounds gives way to the hold; one within them stays."""
    numbers = Numbers()
    until = START + timedelta(seconds=10)
    far = START + timedelta(seconds=numbers.longest_pause + 1)
    assert hold(far, until, START, numbers, QUARTER) == until
    slow = numbers.longest_pause + 1
    assert hold(far, until, START, numbers, slow) == START + timedelta(
        seconds=numbers.longest_pause
    )


# Admission.


def test_a_group_with_no_stored_time_admits_at_once() -> None:
    """The new stored time is one interval of the rate past now."""
    group = GroupState(policy())
    admission = group.admit(None, at(2.0))
    assert admission == Admitted(at(2.0), at(2.0).wall + _span(1 / 4.0), 4.0)
    assert admission.stored == START + timedelta(seconds=2.25)


def test_a_decision_holds_the_moment_it_was_made() -> None:
    """The admission's moment stamps the request's event, and a wait begins at it."""
    group = GroupState(policy())
    moment = Instant(7.5, START + timedelta(seconds=99))
    admitted = group.admit(None, moment)
    assert isinstance(admitted, Admitted)
    assert admitted.at is moment
    waiting = group.admit(admitted.stored, moment)
    assert isinstance(waiting, Wait)
    assert waiting.at is moment
    assert (waiting.until, waiting.seconds) == (7.5 + QUARTER, QUARTER)


def test_a_stored_time_that_has_come_admits() -> None:
    """A time in the past, or now itself, has come, for a run that sent nothing."""
    for stored in (START, START + timedelta(seconds=1)):
        admission = GroupState(policy()).admit(stored, at(1.0))
        assert admission == Admitted(at(1.0), START + timedelta(seconds=1.25), 4.0)


def test_a_stored_time_ahead_makes_the_request_wait_for_it() -> None:
    """The request waits until the stored time, which it leaves as it is."""
    group = GroupState(policy())
    stored = START + timedelta(seconds=1.75)
    admission = group.admit(stored, at(1.5))
    assert admission == Wait(at(1.5), stored, 1.75, 0.25, WaitReason.RATE)
    assert group.admit(stored, at(1.75)) == Admitted(
        at(1.75), START + timedelta(seconds=2), 4.0
    )


def test_a_stored_time_that_cannot_be_real_admits_and_is_replaced() -> None:
    """A far time does not stall the run: it is read as absent."""
    group = GroupState(policy())
    far = START + timedelta(seconds=Numbers().longest_pause + 1)
    assert group.admit(far, at(0.0)) == Admitted(
        at(0.0), START + timedelta(seconds=0.25), 4.0
    )


@pytest.mark.parametrize(
    ("rate", "microseconds"),
    [(3.0, 333_334), (4.0, 250_000), (7.0, 142_858), (0.5, 2_000_000)],
)
def test_an_interval_is_rounded_up_to_a_whole_microsecond(
    rate: float, microseconds: int
) -> None:
    """So that rounding never lets one more request into a second."""
    group = GroupState(policy(rate))
    admission = group.admit(None, at(0.0))
    assert admission == Admitted(
        at(0.0), START + timedelta(microseconds=microseconds), rate
    )


def test_a_rate_slower_than_the_longest_pause_holds_its_interval() -> None:
    """At 0.001 a second, the next request waits the whole 1,000 seconds."""
    rate = 0.001
    group = GroupState(policy(rate))
    first = group.admit(None, at(0.0))
    assert first == Admitted(at(0.0), START + timedelta(seconds=LONGEST), rate)
    assert 1 / rate > Numbers().longest_pause
    assert group.admit(first.stored, at(1.0)) == Wait(
        at(1.0), first.stored, 1 / rate, 1 / rate - 1.0, WaitReason.RATE
    )
    last = at(1 / rate)
    assert group.admit(first.stored, last) == Admitted(
        last, last.wall + timedelta(seconds=LONGEST), rate
    )


def test_a_rate_that_a_pause_halves_past_the_longest_pause_holds_its_interval() -> None:
    """At 1/200 a second, halved to 1/400 after a 503, the next waits 400 seconds."""
    numbers = Numbers()
    rate = 1 / 200
    group = GroupState(policy(rate, header=None, numbers=numbers))
    assert 1 / rate < numbers.longest_pause
    group.on_response(503, Headers(), at(0.0))
    end = at(numbers.pause_after_503)
    halved = rate * numbers.rate_after_pause
    assert 1 / halved > numbers.longest_pause
    admitted = group.admit(None, end)
    assert admitted == Admitted(end, end.wall + timedelta(seconds=LONGEST), halved)
    later = at(numbers.pause_after_503 + 1.0)
    assert group.admit(admitted.stored, later) == Wait(
        later,
        admitted.stored,
        numbers.pause_after_503 + 1 / halved,
        1 / halved - 1.0,
        WaitReason.RATE,
    )


def test_a_hold_reads_the_stored_time_with_the_group_s_own_interval() -> None:
    """A slow group keeps a far stored time; a fast one replaces it."""
    numbers = Numbers()
    until = START + timedelta(seconds=10)
    far = START + timedelta(seconds=numbers.longest_pause + 100)
    interval = numbers.longest_pause + 200
    slow = GroupState(policy(1 / interval, numbers=numbers))
    assert slow.hold(far, until, at(0.0)) == START + timedelta(seconds=LONGEST)
    beyond = START + timedelta(seconds=interval + 100)
    assert slow.hold(beyond, until, at(0.0)) == until
    fast = GroupState(policy(numbers=numbers))
    assert fast.hold(far, until, at(0.0)) == until


def test_a_run_never_admits_before_its_own_last_slot() -> None:
    """Its last admission and interval hold it, whatever the stored time says."""
    group = GroupState(policy())
    admitted = group.admit(None, at(0.0))
    assert isinstance(admitted, Admitted)
    for stored in (None, START - timedelta(days=1)):
        assert group.admit(stored, at(0.1)) == Wait(
            at(0.1), stored, QUARTER, QUARTER - 0.1, WaitReason.RATE
        )
    assert group.admit(None, at(QUARTER)) == Admitted(
        at(QUARTER), START + timedelta(seconds=2 * QUARTER), 4.0
    )


def test_a_slot_read_as_damaged_after_the_halved_window_still_holds_its_run() -> None:
    """At 1/200 a second, after a 503 that states a wait, nothing goes too soon.

    The 503 states 250 seconds. The retry is admitted at the end of the pause
    at the halved rate, and its slot, 400 seconds later, lies beyond the bound
    of the full rate once the halved window has passed. A request that asks
    then, at 281 seconds, is still held by the run's own slot.
    """
    numbers = Numbers()
    rate = 1 / 200
    group = GroupState(policy(rate, header=None, numbers=numbers))
    first = group.admit(None, at(0.0))
    assert isinstance(first, Admitted)
    stated = 250.0
    group.on_response(503, retry_after(f"{stated:.0f}"), at(0.0))
    retried = group.admit(first.stored, at(stated))
    halved = 1 / (rate * numbers.rate_after_pause)
    assert retried == Admitted(at(stated), at(stated + LONGEST).wall, 1 / halved)
    asked = at(stated + numbers.recent_window + 1.0)
    assert group.rate(asked) == rate
    assert (
        stored_time_in_force(retried.stored, asked.wall, numbers, 1 / rate)
        == retried.stored
    )
    assert group.admit(retried.stored, asked) == Wait(
        asked,
        retried.stored,
        stated + halved,
        stated + halved - asked.monotonic,
        WaitReason.RATE,
    )


def test_a_slow_run_writes_no_time_past_the_longest_pause() -> None:
    """Its admission and its holds write at most the longest pause past now."""
    group = GroupState(policy(0.001))
    capped = START + timedelta(seconds=LONGEST)
    assert group.admit(None, at(0.0)).stored == capped
    far = START + timedelta(seconds=LONGEST + 500)
    assert group.hold(far, START + timedelta(seconds=10), at(0.0)) == capped
    assert group.hold(None, far, at(0.0)) == capped


def test_an_open_breaker_refuses_every_admission() -> None:
    """The stored time is left as it is."""
    numbers = Numbers(breaker_threshold=1)
    group = GroupState(policy(numbers=numbers))
    assert group.record_failure(_error(ConnectFailedError))
    stored = START + timedelta(seconds=1)
    assert group.admit(stored, at(0.0)) == Refused(stored)
    assert group.admit(None, at(5.0)) == Refused(None)


# Feedback: the throttling statuses and the rate.


def test_green_and_yellow_keep_the_rate() -> None:
    """Yellow is not a reason to slow down (ADR 0060), and moves nothing."""
    group = GroupState(policy())
    for moment, indicators, status in (
        (0.0, ("Green", "Green", "Green"), GREEN),
        (1.0, ("Green", "Yellow", "Green"), YELLOW),
        (2.0, ("Yellow", "Yellow", "Yellow"), YELLOW),
    ):
        feedback = group.on_response(200, throttling(*indicators), at(moment))
        assert feedback == Feedback(
            reading=status,
            status=status,
            rate=4.0,
            pause=None,
            hold_until=None,
            retry_after_too_long=False,
            verdict=Verdict.SUCCESS,
            opened=False,
        )
    assert group.rate(at(2.0)) == 4.0


@pytest.mark.parametrize(
    "indicators",
    [("Red", "Green", "Green"), ("Green", "Red", "Green"), ("Green", "Green", "Red")],
)
def test_red_on_any_indicator_caps_the_rate(indicators: tuple[str, str, str]) -> None:
    """The rate drops to the rate at Red, and the stored time moves an interval on."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    feedback = group.on_response(200, throttling(*indicators), at(3.0))
    interval = 1 / numbers.rate_at_red
    assert feedback == Feedback(
        reading=RED,
        status=RED,
        rate=numbers.rate_at_red,
        pause=None,
        hold_until=at(3.0).wall + _span(interval),
        retry_after_too_long=False,
        verdict=Verdict.SUCCESS,
        opened=False,
    )
    assert group.rate(at(3.0)) == numbers.rate_at_red
    assert group.status(at(3.0)) is RED
    # The process holds the group for the new interval, whatever another
    # process left in the stored time.
    assert group.admit(None, at(3.5)) == Wait(
        at(3.5), None, 3.0 + interval, 0.5, WaitReason.RATE
    )


def test_red_never_raises_a_rate_set_below_it() -> None:
    """A user's rate below the rate at Red stays, and nothing moves."""
    numbers = Numbers()
    slow = numbers.rate_at_red / 2
    group = GroupState(policy(slow, numbers=numbers))
    feedback = group.on_response(200, throttling(service="Red"), at(0.0))
    assert (feedback.rate, feedback.hold_until) == (slow, None)


def test_red_again_while_red_moves_nothing() -> None:
    """Only a rate that becomes slower moves the stored time."""
    group = GroupState(policy())
    assert group.on_response(200, throttling("Red"), at(0.0)).hold_until is not None
    assert group.on_response(200, throttling("Red"), at(0.5)).hold_until is None
    assert group.on_response(200, throttling("Black"), at(0.8)).pause is not None


def test_a_status_stays_recent_for_the_recent_window() -> None:
    """Red holds until the window after it has passed, then the rate returns."""
    numbers = Numbers()
    window = numbers.recent_window
    group = GroupState(policy(numbers=numbers))
    group.on_response(200, throttling(time="Red"), at(10.0))
    group.on_response(200, throttling(), at(10.0 + window / 2))
    before = at(10.0 + window - 1e-6)
    assert (group.status(before), group.rate(before)) == (RED, numbers.rate_at_red)
    after = at(10.0 + window)
    assert (group.status(after), group.rate(after)) == (GREEN, 4.0)
    assert group.status(at(10.0 + 2 * window)) is None


def test_the_worst_recent_status_wins_over_a_newer_better_one() -> None:
    """A Green after a Red does not lift the cap within the window."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    group.on_response(200, throttling(service="Red"), at(0.0))
    feedback = group.on_response(200, throttling(), at(1.0))
    assert (feedback.reading, feedback.status) == (GREEN, RED)
    assert feedback.rate == numbers.rate_at_red


@pytest.mark.parametrize(
    ("earlier", "later", "worst"),
    [
        ("Red", "Yellow", RED),
        ("Yellow", "Red", RED),
        ("Black", "Green", BLACK),
        ("Black", "Yellow", BLACK),
        ("Yellow", "Green", YELLOW),
    ],
)
def test_recent_statuses_are_ranked_by_severity(
    earlier: str, later: str, worst: ThrottleStatus
) -> None:
    """The worst status wins by its rank, whatever its name or the order seen."""
    group = GroupState(policy())
    group.on_response(200, throttling(service=earlier), at(0.0))
    group.on_response(200, throttling(service=later), at(1.0))
    assert group.status(at(1.0)) is worst


@pytest.mark.parametrize(
    ("headers", "reading"),
    [
        (Headers(), HeaderState.MISSING),
        (Headers([("X-Throttling-Control", "Black")]), HeaderState.INVALID),
    ],
)
def test_a_missing_or_invalid_header_changes_nothing(
    headers: Headers, reading: HeaderState
) -> None:
    """It is reported, it is never read as Green, and the rate holds."""
    group = GroupState(policy())
    feedback = group.on_response(200, headers, at(0.0))
    assert feedback == Feedback(
        reading=reading,
        status=None,
        rate=4.0,
        pause=None,
        hold_until=None,
        retry_after_too_long=False,
        verdict=Verdict.SUCCESS,
        opened=False,
    )
    group.on_response(200, throttling(service="Red"), at(1.0))
    assert group.on_response(200, headers, at(2.0)).status is RED


def test_a_group_with_no_throttling_header_reads_none() -> None:
    """Its reading is `None`, even for a response that carries PubChem's header."""
    group = GroupState(policy(header=None))
    feedback = group.on_response(200, throttling(service="Black"), at(0.0))
    assert (feedback.reading, feedback.status, feedback.rate) == (None, None, 4.0)
    assert (feedback.pause, feedback.verdict) == (None, Verdict.SUCCESS)


# Feedback: pauses.


def test_a_503_pauses_the_group_and_halves_the_rate_after() -> None:
    """The group waits out the pause, then runs at half its rate for a window."""
    numbers = Numbers()
    pause = numbers.pause_after_503
    group = GroupState(policy(header=None, numbers=numbers))
    feedback = group.on_response(503, Headers(), at(2.0))
    halved = 4.0 * numbers.rate_after_pause
    assert feedback == Feedback(
        reading=None,
        status=None,
        rate=halved,
        pause=pause,
        hold_until=at(2.0).wall + _span(pause),
        retry_after_too_long=False,
        verdict=Verdict.FAILURE,
        opened=False,
    )
    assert group.admit(None, at(2.0)) == Wait(
        at(2.0), None, 2.0 + pause, pause, WaitReason.PAUSE
    )
    end = 2.0 + pause
    assert group.admit(None, at(end)) == Admitted(
        at(end), at(end).wall + _span(1 / halved), halved
    )
    last = at(end + numbers.recent_window - 1e-6)
    assert group.rate(last) == halved
    assert group.rate(at(end + numbers.recent_window)) == 4.0


def test_a_wait_after_the_pause_has_ended_is_a_rate_wait() -> None:
    """At the end of the pause, a later stored time is a rate slot."""
    numbers = Numbers()
    group = GroupState(policy(header=None, numbers=numbers))
    group.on_response(503, Headers(), at(0.0))
    end = numbers.pause_after_503
    stored = at(end + 0.5).wall
    assert group.admit(stored, at(end)) == Wait(
        at(end), stored, end + 0.5, 0.5, WaitReason.RATE
    )


def test_a_pause_that_another_process_drew_is_waited_for_as_a_rate_slot() -> None:
    """A stored time far ahead that this process did not draw is a rate slot."""
    group = GroupState(policy())
    stored = START + timedelta(seconds=40)
    assert group.admit(stored, at(0.0)) == Wait(
        at(0.0), stored, 40.0, 40.0, WaitReason.RATE
    )


def test_consecutive_503s_double_the_pause_up_to_its_bound() -> None:
    """Every 503 of the group in a row doubles the last pause."""
    numbers = Numbers()
    group = GroupState(policy(header=None, numbers=numbers))
    pauses = [group.on_response(503, Headers(), at(n)).pause for n in range(8)]
    expected = [
        min(numbers.pause_after_503_max, numbers.pause_after_503 * 2**n)
        for n in range(8)
    ]
    assert pauses == expected
    assert expected[:4] == [numbers.pause_after_503 * k for k in (1, 2, 4, 8)]
    assert expected[-1] == numbers.pause_after_503_max


def test_black_pauses_like_a_503_and_counts_with_it() -> None:
    """A Black status on any status pauses the group, and fails the attempt."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    first = group.on_response(200, throttling(count="Black"), at(0.0))
    second = group.on_response(503, Headers(), at(1.0))
    third = group.on_response(404, throttling(service="Black"), at(2.0))
    assert [first.pause, second.pause, third.pause] == [
        numbers.pause_after_503 * k for k in (1, 2, 4)
    ]
    assert [first.verdict, second.verdict, third.verdict] == [Verdict.FAILURE] * 3
    assert first.reading is BLACK
    assert first.status is BLACK
    # Black is worse than Red, so it caps the rate as Red does.
    assert first.rate == numbers.rate_at_red * numbers.rate_after_pause


def test_any_other_response_sets_the_pause_count_back() -> None:
    """A 200, a 404, or a 429 between them restarts the doubling."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    first = numbers.pause_after_503
    for between in (200, 404, 429, 500):
        assert group.on_response(503, Headers(), at(0.0)).pause == first
        assert group.on_response(503, Headers(), at(0.0)).pause == 2 * first
        group.on_response(between, throttling(), at(0.0))


def test_consecutive_429s_double_their_own_pause_up_to_its_bound() -> None:
    """A 429 pauses the group, from a shorter start and to a shorter bound."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    feedbacks = [group.on_response(429, Headers(), at(n)) for n in range(8)]
    expected = [
        min(numbers.pause_after_429_max, numbers.pause_after_429 * 2**n)
        for n in range(8)
    ]
    assert [feedback.pause for feedback in feedbacks] == expected
    assert expected[:4] == [numbers.pause_after_429 * k for k in (1, 2, 4, 8)]
    assert expected[-1] == numbers.pause_after_429_max
    assert {feedback.verdict for feedback in feedbacks} == {Verdict.FAILURE}


def test_any_other_response_sets_the_429_count_back() -> None:
    """A 503 between two responses of status 429 restarts their doubling."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    first = numbers.pause_after_429
    for between in (200, 503, 500):
        assert group.on_response(429, Headers(), at(0.0)).pause == first
        assert group.on_response(429, Headers(), at(0.0)).pause == 2 * first
        group.on_response(between, Headers(), at(0.0))


def test_a_429_that_reports_black_draws_the_longer_of_both_pauses() -> None:
    """It counts as a 429 and as a Black response, and each count doubles."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    black = throttling(service="Black")
    assert group.on_response(429, black, at(0.0)).pause == numbers.pause_after_503
    assert (
        group.on_response(429, Headers(), at(1.0)).pause == 2 * numbers.pause_after_429
    )
    short = Numbers(pause_after_503=1.0, pause_after_503_max=1.0)
    group = GroupState(policy(numbers=short))
    pauses = [group.on_response(429, black, at(n)).pause for n in range(3)]
    assert pauses == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("status", [429, 503, 301, 302, 303, 307, 308])
def test_a_stated_retry_after_pauses_for_the_longer_of_it_and_the_schedule(
    status: int,
) -> None:
    """The stated time wins where longer; a redirect has no schedule of its own."""
    numbers = Numbers()
    group = GroupState(policy(header=None, numbers=numbers))
    schedule = {
        429: numbers.pause_after_429,
        503: numbers.pause_after_503,
    }.get(status, numbers.shortest_pause)
    long = group.on_response(status, retry_after("45"), at(0.0))
    assert (long.pause, long.hold_until) == (45.0, at(0.0).wall + _span(45.0))
    group.on_response(200, Headers(), at(0.0))
    short = group.on_response(status, retry_after("0"), at(0.0))
    assert short.pause == schedule
    assert not long.retry_after_too_long
    assert not short.retry_after_too_long


def test_a_retry_after_on_a_redirect_of_zero_still_pauses_the_shortest_pause() -> None:
    """Every pause lasts at least the shortest, a stated zero included."""
    numbers = Numbers(shortest_pause=0.5, pause_after_429=0.5)
    group = GroupState(policy(numbers=numbers))
    feedback = group.on_response(302, retry_after("0"), at(0.0))
    assert feedback.pause == 0.5
    assert feedback.verdict is Verdict.SUCCESS


def test_a_retry_after_as_a_date_pauses_until_that_date() -> None:
    """The date form is set against the moment's wall-clock time."""
    group = GroupState(policy())
    feedback = group.on_response(
        503, retry_after("Tue, 01 Dec 2026 00:01:30 GMT"), at(30.0)
    )
    assert feedback.pause == 60.0


@pytest.mark.parametrize("status", [200, 204, 300, 404, 500, 502, 504])
def test_a_retry_after_on_any_other_status_is_not_acted_on(status: int) -> None:
    """A 200 or a 500 that asks for time draws no pause."""
    group = GroupState(policy(header=None))
    feedback = group.on_response(status, retry_after("45"), at(0.0))
    assert (feedback.pause, feedback.hold_until) == (None, None)
    assert not feedback.retry_after_too_long
    assert group.rate(at(1.0)) == 4.0
    assert group.admit(None, at(0.0)) == Admitted(
        at(0.0), START + timedelta(seconds=0.25), 4.0
    )


def test_a_retry_after_too_long_pauses_for_the_longest_and_says_so() -> None:
    """Above the longest, the request fails and the group pauses that long."""
    numbers = Numbers()
    longest = numbers.retry_after_max
    group = GroupState(policy(numbers=numbers))
    at_most = group.on_response(503, retry_after(f"{longest:.0f}"), at(0.0))
    assert (at_most.pause, at_most.retry_after_too_long) == (longest, False)
    group.on_response(200, Headers(), at(0.0))
    above = group.on_response(503, retry_after(f"{longest + 1:.0f}"), at(0.0))
    assert (above.pause, above.retry_after_too_long) == (longest, True)
    huge = group.on_response(429, retry_after("1000000000"), at(0.0))
    assert (huge.pause, huge.retry_after_too_long) == (longest, True)


def test_two_pauses_extend_each_other_and_never_halve_twice() -> None:
    """The later end holds, and the rate after them is half, not a quarter."""
    numbers = Numbers()
    group = GroupState(policy(header=None, numbers=numbers))
    group.on_response(503, Headers(), at(0.0))
    second = group.on_response(503, Headers(), at(1.0))
    end = 1.0 + 2 * numbers.pause_after_503
    assert second.hold_until == at(end).wall
    moment = at(end - 1e-3)
    assert group.admit(None, moment) == Wait(
        moment, None, end, end - moment.monotonic, WaitReason.PAUSE
    )
    assert group.rate(at(end)) == 4.0 * numbers.rate_after_pause
    assert group.rate(at(end + numbers.recent_window)) == 4.0


def test_a_short_pause_that_ends_first_does_not_cut_a_long_one() -> None:
    """A 429 during a long pause leaves the long pause's end in force."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    group.on_response(503, Headers(), at(0.0))
    short = group.on_response(429, Headers(), at(1.0))
    assert short.pause == numbers.pause_after_429
    assert group.admit(None, at(2.0)) == Wait(
        at(2.0),
        None,
        numbers.pause_after_503,
        numbers.pause_after_503 - 2.0,
        WaitReason.PAUSE,
    )
    long_end = numbers.pause_after_503 + numbers.recent_window
    assert group.rate(at(long_end - 1e-6)) == 4.0 * numbers.rate_after_pause


def test_a_red_pause_holds_for_the_longer_of_the_pause_and_the_slower_interval() -> (
    None
):
    """A new Red with a 429 moves the stored time by the longer of the two."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    feedback = group.on_response(429, throttling(count="Red"), at(0.0))
    rate = numbers.rate_at_red * numbers.rate_after_pause
    assert feedback.rate == rate
    assert feedback.pause == numbers.pause_after_429
    assert feedback.hold_until == START + _span(max(numbers.pause_after_429, 1 / rate))


# The circuit breaker.


def test_an_error_that_opens_the_breaker_is_named_by_every_later_refusal() -> None:
    """The opening error ends its own request; later requests name its code."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    threshold = numbers.breaker_threshold
    timeout = _error(PhaseTimeoutError)
    opened = [group.record_failure(timeout) for _ in range(threshold - 1)]
    group.check_breaker(url=URL, attempts_used=0)
    opened.append(group.record_failure(_error(ConnectFailedError)))
    assert opened == [False] * (threshold - 1) + [True]
    with raises_exactly(
        CircuitOpenError,
        f'the request to "{URL}" was not sent: the circuit breaker of the limit group'
        f" fault opened after {threshold} consecutive failed attempts, the last of"
        " which failed with net.connect_failed",
    ):
        group.check_breaker(url=URL, attempts_used=2)
    with pytest.raises(CircuitOpenError) as caught:
        group.check_breaker(url=URL, attempts_used=2)
    assert caught.value.opened_by == "net.connect_failed"
    assert (caught.value.url, caught.value.attempts_used) == (URL, 2)
    with raises_exactly(
        InternalError,
        "the circuit breaker of the limit group fault was not opened by a response",
    ):
        group.opened_error(url=URL, attempts_used=1)


def test_an_error_that_is_not_a_failed_attempt_counts_nothing() -> None:
    """Only the errors of a failing host count, a certificate failure among them."""
    group = GroupState(policy(numbers=Numbers(breaker_threshold=2)))
    for kind in (
        DeadlineExceededError,
        EncodingRefusedError,
        ResponseTooLargeError,
        RetriesExhaustedError,
        UrlNotAllowedError,
        CeilingExceededError,
    ):
        assert not group.record_failure(_error(kind))
    group.check_breaker(url=URL, attempts_used=0)
    assert not group.record_failure(_error(TlsFailedError))
    assert group.record_failure(_error(ProtocolError))
    with raises_exactly(
        CircuitOpenError,
        f'the request to "{URL}" was not sent: the circuit breaker of the limit group'
        " fault opened after 2 consecutive failed attempts, the last of which failed"
        " with net.protocol_error",
    ):
        group.check_breaker(url=URL, attempts_used=0)


@pytest.mark.parametrize(
    ("status", "headers", "failure"),
    [
        (503, Headers(), "was answered with status 503"),
        (429, Headers(), "was answered with status 429"),
        (500, Headers(), "was answered with status 500"),
        (
            200,
            throttling(service="Black"),
            "was answered with status 200 and a Black throttling status",
        ),
        (
            503,
            throttling(count="Black"),
            "was answered with status 503 and a Black throttling status",
        ),
    ],
)
def test_a_response_that_opens_the_breaker_ends_its_own_request(
    status: int, headers: Headers, failure: str
) -> None:
    """Its request ends with the error of an open breaker, which names its status.

    So does every later request, and the breaker keeps no code.
    """
    group = GroupState(policy(numbers=Numbers(breaker_threshold=3)))
    assert not group.record_failure(_error(PhaseTimeoutError))
    assert not group.on_response(502, Headers(), at(0.0)).opened
    feedback = group.on_response(status, headers, at(1.0))
    assert (feedback.verdict, feedback.opened) == (Verdict.FAILURE, True)
    error = group.opened_error(url=URL, attempts_used=4)
    assert type(error) is CircuitOpenError
    assert str(error) == (
        f'the request to "{URL}" {failure}, which opened the circuit breaker of the'
        " limit group fault after 3 consecutive failed attempts"
    )
    assert (error.opened_by, error.url, error.attempts_used) == (None, URL, 4)
    with raises_exactly(
        CircuitOpenError,
        f'the request to "{URL}" was not sent: the circuit breaker of the limit group'
        " fault opened after 3 consecutive failed attempts, the last of which"
        f" {failure}",
    ):
        group.check_breaker(url=URL, attempts_used=0)
    assert group.admit(None, at(2.0)) == Refused(None)
    assert not group.on_response(status, headers, at(3.0)).opened


def test_an_answer_carries_what_the_response_did_for_the_retry_rules() -> None:
    """Its pause, a stated wait too long, and, when it opened the breaker, the error."""
    group = GroupState(policy(numbers=Numbers(breaker_threshold=2)))
    attempt = Attempt(REQUEST, 2, URL)
    calm = group.on_response(200, Headers(), at(0.0))
    assert group.answer(200, calm, attempt) == Answer(200)
    long = group.on_response(503, retry_after("301"), at(0.0))
    assert not long.opened
    assert group.answer(503, long, attempt) == Answer(503, paused=True, too_long=True)
    opening = group.on_response(429, retry_after("301"), at(1.0))
    assert opening.opened
    answer = group.answer(429, opening, attempt)
    assert (answer.status, answer.paused, answer.too_long) == (429, True, True)
    assert type(answer.opened) is CircuitOpenError
    assert str(answer.opened) == (
        f'the request to "{URL}" was answered with status 429, which opened the'
        " circuit breaker of the limit group fault after 2 consecutive failed"
        " attempts"
    )
    assert (answer.opened.url, answer.opened.attempts_used) == (URL, 2)


def test_a_closed_breaker_has_no_opening_error() -> None:
    """Asking for the error of a breaker that no response opened is a defect."""
    group = GroupState(policy())
    with raises_exactly(
        InternalError,
        "the circuit breaker of the limit group fault was not opened by a response",
    ):
        group.opened_error(url=URL, attempts_used=1)


def test_only_a_failed_response_head_counts_toward_the_breaker() -> None:
    """A success or another 4xx counts nothing at its head, nor sets the count back.

    The caller counts a success once its body has arrived whole.
    """
    group = GroupState(policy(numbers=Numbers(breaker_threshold=2)))
    assert not group.on_response(503, Headers(), at(0.0)).opened
    for status in (200, 204, 302, 404, 428):
        feedback = group.on_response(status, Headers(), at(0.0))
        assert not feedback.opened
    assert group.on_response(429, Headers(), at(0.0)).opened


def test_a_success_sets_the_count_back() -> None:
    """Failures must be consecutive to open the breaker."""
    numbers = Numbers()
    group = GroupState(policy(numbers=numbers))
    for _ in range(3):
        for _ in range(numbers.breaker_threshold - 2):
            assert not group.record_failure(_error(PhaseTimeoutError))
        assert not group.on_response(503, Headers(), at(0.0)).opened
        group.record_success()
    group.check_breaker(url=URL, attempts_used=0)
    assert isinstance(group.admit(None, at(0.0)), Wait)
    assert isinstance(group.admit(None, at(1e3)), Admitted)


def test_an_open_breaker_never_closes() -> None:
    """There is no half-open state: a success changes nothing, nor does time."""
    group = GroupState(policy(numbers=Numbers(breaker_threshold=2)))
    assert not group.on_response(503, Headers(), at(0.0)).opened
    assert group.record_failure(_error(TlsFailedError))
    group.record_success()
    assert not group.record_failure(_error(PhaseTimeoutError))
    assert not group.on_response(503, Headers(), at(1.0)).opened
    with raises_exactly(
        CircuitOpenError,
        f'the request to "{URL}" was not sent: the circuit breaker of the limit group'
        " fault opened after 2 consecutive failed attempts, the last of which failed"
        " with net.tls_failed",
    ):
        group.check_breaker(url=URL, attempts_used=1)
    assert group.admit(None, at(1e6)) == Refused(None)


# The state of the process, and the stored time.


def test_the_process_keeps_one_state_for_each_group() -> None:
    """An equal policy gives the same state, and another group its own."""
    politeness = Politeness()
    fault = politeness.group(policy())
    assert politeness.group(policy()) is fault
    assert politeness.group(policy(name="other")) is not fault
    assert fault.name == "fault"
    assert fault.policy == policy()


def test_one_group_with_two_policies_is_a_defect() -> None:
    """A process gives each group one policy, its rate included."""
    politeness = Politeness()
    first = policy()
    politeness.group(first)
    with raises_exactly(
        InternalError, "the limit group fault was given two different policies"
    ):
        politeness.group(with_rate(first, 2.0))


def test_an_instant_reads_both_clocks() -> None:
    """The moment holds the monotonic and the wall-clock time together."""
    clock = FakeClock(monotonic=7.5, wall=START)
    assert Instant.read(clock) == Instant(7.5, START)


def test_try_admit_updates_the_stored_time_under_its_lock() -> None:
    """An admission stores its time; a wait, or a held lock, leaves it alone."""
    stored = InMemoryStoredTime()
    times: StoredTime = stored
    clock = FakeClock(wall=START)
    group = GroupState(policy())
    assert try_admit(times, group, clock) == Admitted(
        at(0.0), START + timedelta(seconds=0.25), 4.0
    )
    assert stored.read("fault") == START + timedelta(seconds=0.25)
    assert try_admit(times, group, clock) == Wait(
        at(0.0), START + timedelta(seconds=0.25), 0.25, 0.25, WaitReason.RATE
    )
    assert stored.read("fault") == START + timedelta(seconds=0.25)
    with stored.hold("fault"):
        assert try_admit(times, group, clock) is None
    assert stored.updates == 2


def test_try_hold_moves_the_stored_time_under_its_lock() -> None:
    """A hold stores the later time, and a held lock moves nothing."""
    stored = InMemoryStoredTime()
    clock = FakeClock(wall=START)
    group = GroupState(policy())
    until = START + timedelta(seconds=10)
    with stored.hold("fault"):
        assert not try_hold(stored, group, until, clock)
    assert stored.read("fault") is None
    assert try_hold(stored, group, until, clock)
    assert stored.read("fault") == until
    assert try_hold(stored, group, START + timedelta(seconds=5), clock)
    assert stored.read("fault") == until
    far = START + timedelta(days=1)
    stored.update("fault", lambda _: far)
    assert try_hold(stored, group, until, clock)
    assert stored.read("fault") == until

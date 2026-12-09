# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The polite client's retries, feedback, and circuit breaker, over the fake transport.

Each test runs a scenario on the fake clock, so an arrival's time in the
fake's log is the virtual time of its admission, and every number comes
from the policy that the test passes. The jitter of a backoff comes from a
source that always draws one half, so each backoff is half its bound.
"""

from collections.abc import Callable
from datetime import timedelta

import pytest

from fakes.clock import START_WALL
from fault.harness import (
    GROUP,
    Read,
    Rig,
    Spec,
    Wire,
    expect,
    fetch,
    get,
    open_fake,
    run_scenario,
    table,
)
from fault.scenarios import (
    DateAfter,
    Drop,
    End,
    OnConnect,
    Origin,
    OriginUrl,
    Reply,
    Route,
    Scenario,
    Stall,
    Step,
    Throttle,
    Tls,
    html_page,
    redirect,
    retry_after,
    throttling,
)
from provsnap._core.errors import ProvsnapError
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    NetworkError,
    ProtocolError,
    RetriesExhaustedError,
    RetryAfterTooLongError,
    TlsFailedError,
)
from provsnap._net.events import (
    AttemptEvent,
    ThrottleEvent,
    ThrottleStatus,
    WaitEvent,
    WaitReason,
)
from provsnap._net.policy import Numbers, Timeouts
from provsnap._net.retry import doubling
from provsnap._ports import MAX_ATTEMPTS, Method, Request

pytestmark = pytest.mark.anyio

NUMBERS = Numbers()
DRAW = 0.5
RATE = 4.0
INTERVAL = 1 / RATE
CALM = Numbers(breaker_threshold=50)
"""Numbers whose breaker does not open in these scenarios."""


def _scenario(*routes: Route, origin: Origin | None = None) -> Scenario:
    return Scenario(origins=(origin or Origin("main"),), routes=routes)


def _route(*steps: Step, method: str = "GET", path: str = "/x") -> Route:
    return Route("main", method, path, steps)


def _backoff(attempt: int, numbers: Numbers = NUMBERS) -> float:
    # The backoff after a call's attempt `attempt`, at the steady draw.
    return DRAW * doubling(numbers.backoff_base, numbers.backoff_cap, attempt)


def _times(wire: Wire) -> list[float]:
    return [arrival.time for arrival in wire.peer.arrivals]


async def _one(
    scenario: Scenario,
    request: Callable[[Wire], Request],
    *,
    spec: Spec | None = None,
    rig: Rig | None = None,
    raises: Callable[[Wire], tuple[type[ProvsnapError], str]] | None = None,
) -> tuple[Read | ProvsnapError, Wire, Rig]:
    # Sends one request in a scenario and returns what it read, or the error
    # that `raises` names exactly, with its whole message.
    chosen = rig or Rig()
    outcome: list[Read | ProvsnapError] = []
    async with (
        open_fake(
            scenario, policies=table(spec or Spec(("main",))), clock=chosen.clock
        ) as wire,
        chosen.client(wire) as client,
    ):

        async def work() -> None:
            if raises is None:
                outcome.append(await fetch(client, request(wire)))
                return
            error, message = raises(wire)
            outcome.append(
                await expect(error, message, lambda: fetch(client, request(wire)))
            )

        await run_scenario(chosen.clock, work)
    (result,) = outcome
    return result, wire, chosen


def _plain(wire: Wire) -> Request:
    return get(wire.url("main", "/x"))


# Which failures are retried, and after how long.


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_retried_status_is_sent_again_after_its_backoff(status: int) -> None:
    """The backoff is drawn with full jitter, and the retry passes the rate gate."""
    scenario = _scenario(_route(Reply(status, body=html_page(status)), Reply(200)))
    result, wire, rig = await _one(scenario, _plain)
    assert isinstance(result, Read)
    assert (result.status, result.attempts) == (200, 2)
    assert _times(wire) == [0.0, _backoff(1)]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.monotonic, wait.seconds, wait.attempt) == (
        WaitReason.RETRY,
        0.0,
        _backoff(1),
        2,
    )
    first, second = rig.sink.of_kind(AttemptEvent)
    assert (first.attempt, first.status, second.attempt, second.status) == (
        1,
        status,
        2,
        200,
    )


@pytest.mark.parametrize(
    ("status", "pause"),
    [(429, NUMBERS.pause_after_429), (503, NUMBERS.pause_after_503)],
)
async def test_a_status_that_pauses_is_sent_again_after_the_pause(
    status: int, pause: float
) -> None:
    """No backoff is drawn: the retry waits out the pause, as every request does."""
    scenario = _scenario(_route(Reply(status), Reply(200)))
    result, wire, rig = await _one(scenario, _plain)
    assert isinstance(result, Read)
    assert (result.status, result.attempts) == (200, 2)
    assert _times(wire) == [0.0, pause]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.seconds) == (WaitReason.PAUSE, pause)
    (throttle, *_) = rig.sink.of_kind(ThrottleEvent)
    assert (throttle.pause, throttle.rate) == (pause, RATE * NUMBERS.rate_after_pause)


@pytest.mark.parametrize("status", [400, 403, 404, 410, 501])
async def test_any_other_status_is_returned_as_it_is(status: int) -> None:
    """Without a retry, and with its HTML body as served."""
    page = html_page(status)
    result, wire, _ = await _one(
        _scenario(_route(Reply(status, body=page))),
        _plain,
        spec=Spec(("main",), numbers=CALM),
    )
    assert isinstance(result, Read)
    assert (result.status, result.body, result.attempts) == (status, page, 1)
    assert _times(wire) == [0.0]


async def test_a_204_is_returned_as_a_response() -> None:
    """A response with no content is a response, not an error."""
    result, _, _ = await _one(_scenario(_route(Reply(204))), _plain)
    assert isinstance(result, Read)
    assert (result.status, result.body) == (204, b"")


@pytest.mark.parametrize(
    ("origin", "steps"),
    [
        (Origin("main", connections=(OnConnect.RESET,)), (Reply(200),)),
        (Origin("main"), (Drop(), Reply(200))),
        (Origin("main"), (Stall(), Reply(200))),
    ],
)
async def test_a_failure_before_the_head_is_retried(
    origin: Origin, steps: tuple[Step, ...]
) -> None:
    """A connection that fails, a broken answer, and a read timeout are retried."""
    short = Numbers(timeouts=Timeouts(connect=0.05, read=0.05, write=0.05, pool=0.05))
    result, wire, rig = await _one(
        _scenario(_route(*steps), origin=origin),
        _plain,
        spec=Spec(("main",), numbers=short),
    )
    assert isinstance(result, Read)
    assert (result.status, result.attempts) == (200, 2)
    first, second = rig.sink.of_kind(AttemptEvent)
    assert first.status is None
    assert first.error in {"net.connect_failed", "net.protocol_error", "net.timeout"}
    assert (second.status, second.error) == (200, None)
    assert _times(wire)[-1] == _backoff(1)


async def test_a_certificate_that_does_not_verify_is_never_retried() -> None:
    """The request fails at once, after one connection, with the transport's error."""
    scenario = _scenario(_route(Reply(200)), origin=Origin("main", tls=Tls.UNTRUSTED))
    result, wire, rig = await _one(
        scenario,
        _plain,
        raises=lambda wire: (
            TlsFailedError,
            (
                f"the certificate of {wire.origins['main']} did not verify for"
                f' "{wire.url("main", "/x")}"'
            ),
        ),
    )
    assert isinstance(result, NetworkError)
    assert result.attempts_used == 1
    assert len(wire.peer.connections) == 1
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (None, "net.tls_failed")


async def test_a_call_makes_five_attempts_at_most() -> None:
    """The fifth retried status ends the call, and a sixth attempt is never sent."""
    scenario = _scenario(_route(Reply(500, body=html_page(500))))
    result, wire, _ = await _one(
        scenario,
        _plain,
        spec=Spec(("main",), numbers=CALM),
        raises=lambda wire: (
            RetriesExhaustedError,
            (
                f'the request to "{wire.url("main", "/x")}" was answered with status'
                " 500 on the last of its 5 attempts"
            ),
        ),
    )
    assert isinstance(result, NetworkError)
    assert result.attempts_used == 5
    times = [0.0]
    for attempt in range(1, 5):
        times.append(times[-1] + _backoff(attempt))
    assert _times(wire) == times


async def test_a_request_uses_only_the_attempts_it_states() -> None:
    """A repeat that states two attempts first waits out a backoff."""
    scenario = _scenario(_route(Reply(500)))
    result, wire, _ = await _one(
        scenario,
        lambda wire: get(wire.url("main", "/x"), attempts_left=2),
        spec=Spec(("main",), numbers=CALM),
        raises=lambda wire: (
            RetriesExhaustedError,
            (
                f'the request to "{wire.url("main", "/x")}" was answered with status'
                " 500 on the last of its 2 attempts"
            ),
        ),
    )
    assert isinstance(result, NetworkError)
    assert result.attempts_used == 2
    first = _backoff(3)
    assert _times(wire) == [first, first + _backoff(4)]


async def test_a_repeat_waits_the_backoff_of_the_calls_last_failed_attempt() -> None:
    """Two attempts used before it: the backoff after the second, before admission."""
    result, wire, rig = await _one(
        _scenario(_route(Reply(200))),
        lambda wire: get(wire.url("main", "/x"), attempts_left=3),
    )
    assert isinstance(result, Read)
    assert result.attempts == 1
    assert _times(wire) == [_backoff(2)]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.monotonic, wait.seconds, wait.attempt) == (
        WaitReason.RETRY,
        0.0,
        _backoff(2),
        3,
    )
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert attempt.attempt == 3


@pytest.mark.parametrize(
    ("status", "attempts_left"),
    [(503, 3), (429, 2)],
    ids=["pause-longer", "backoff-longer"],
)
async def test_a_repeat_waits_the_longer_of_its_backoff_and_a_pause(
    status: int, attempts_left: int
) -> None:
    """The backoff and a pause in force run at once; the request waits the longer.

    A POST that may change something draws the pause and is returned. A
    repeat then first waits out a backoff, and then for whatever is left of
    the pause, never the two one after the other.
    """
    pause = NUMBERS.pause_after_503 if status == 503 else NUMBERS.pause_after_429
    backoff = _backoff(MAX_ATTEMPTS - attempts_left)
    scenario = _scenario(
        _route(Reply(status), method="POST", path="/p"), _route(Reply(200))
    )
    rig = Rig()
    async with (
        open_fake(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            post = get(wire.url("main", "/p"), method=Method.POST)
            assert (await fetch(client, post)).status == status
            repeat = get(wire.url("main", "/x"), attempts_left=attempts_left)
            assert (await fetch(client, repeat)).status == 200

        await run_scenario(rig.clock, work)
    assert [(arrival.target, arrival.time) for arrival in wire.peer.arrivals] == [
        ("/p", 0.0),
        ("/x", max(pause, backoff)),
    ]


@pytest.mark.parametrize("reads_only", [False, True])
async def test_a_post_is_retried_only_when_it_only_reads(*, reads_only: bool) -> None:
    """A POST that may change something is returned with its retried status."""
    scenario = _scenario(_route(Reply(503), Reply(200), method="POST"))
    result, wire, _ = await _one(
        scenario,
        lambda wire: get(
            wire.url("main", "/x"),
            method=Method.POST,
            body=b"cid=2244",
            reads_only=reads_only,
        ),
    )
    assert isinstance(result, Read)
    if reads_only:
        assert (result.status, result.attempts) == (200, 2)
        assert _times(wire) == [0.0, NUMBERS.pause_after_503]
    else:
        assert (result.status, result.attempts) == (503, 1)
        assert _times(wire) == [0.0]


# Retry-After.


@pytest.mark.parametrize(
    ("status", "header", "pause"),
    [
        (429, retry_after(120), 120.0),
        (503, retry_after(DateAfter(30)), 30.0),
        (429, retry_after(0), NUMBERS.shortest_pause),
    ],
)
async def test_a_stated_wait_of_up_to_the_cap_is_waited_out(
    status: int, header: tuple[str, str | DateAfter], pause: float
) -> None:
    """The group pauses for it, and the same request is sent again and succeeds."""
    scenario = _scenario(_route(Reply(status, headers=(header,)), Reply(200)))
    result, wire, _ = await _one(scenario, _plain)
    assert isinstance(result, Read)
    assert (result.status, result.attempts) == (200, 2)
    assert _times(wire) == [0.0, pause]


async def test_a_stated_wait_above_the_cap_fails_its_request() -> None:
    """The group still pauses for the cap, which holds the next request."""
    too_long = int(NUMBERS.retry_after_max) + 1
    scenario = _scenario(
        _route(Reply(429, headers=(retry_after(too_long),))),
        Route("main", "GET", "/y", (Reply(200),)),
    )
    rig = Rig()
    async with (
        open_fake(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            message = (
                f'the request to "{wire.url("main", "/x")}" was answered with status'
                f" 429 and asked by Retry-After to wait more than"
                f" {NUMBERS.retry_after_max:g} s, which is never waited out"
            )
            error = await expect(
                RetryAfterTooLongError, message, lambda: fetch(client, _plain(wire))
            )
            assert error.attempts_used == 1
            await fetch(client, get(wire.url("main", "/y")))

        await run_scenario(rig.clock, work)
    assert _times(wire) == [0.0, NUMBERS.retry_after_max]


async def test_a_stated_wait_on_any_other_status_is_not_acted_on() -> None:
    """A 200 that states one pauses nothing: the next request keeps its interval."""
    scenario = _scenario(_route(Reply(200, headers=(retry_after(120),))))
    rig = Rig()
    async with (
        open_fake(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            for _ in range(2):
                await fetch(client, _plain(wire))

        await run_scenario(rig.clock, work)
    assert _times(wire) == [0.0, INTERVAL]
    assert rig.sink.of_kind(ThrottleEvent) == ()


# The count of attempts that every error states.


async def test_a_transport_error_states_the_attempts_the_request_used() -> None:
    """The transport's errors carry no count; the client's copy states every attempt."""
    result, wire, _ = await _one(
        _scenario(_route(Drop())),
        _plain,
        spec=Spec(("main",), numbers=CALM),
        raises=lambda wire: (
            ProtocolError,
            f'the response to "{wire.url("main", "/x")}" broke the HTTP protocol',
        ),
    )
    assert isinstance(result, NetworkError)
    assert result.attempts_used == 5
    assert len(wire.peer.arrivals) == 5


async def test_a_body_that_breaks_off_fails_with_the_attempts_used() -> None:
    """It is the caller's to repeat, and it counts toward the breaker."""
    numbers = Numbers(breaker_threshold=2)
    cut = Reply(200, body=b"0123456789", send=4, end=End.CLOSE)
    scenario = _scenario(
        _route(Reply(503), cut), Route("main", "GET", "/y", (Reply(200),))
    )
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            url, other = wire.url("main", "/x"), wire.url("main", "/y")
            broken = await expect(
                ProtocolError,
                f'the response to "{url}" broke the HTTP protocol',
                lambda: fetch(client, get(url)),
            )
            assert broken.attempts_used == 2
            refused = await expect(
                CircuitOpenError,
                f'the request to "{other}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after 2 consecutive failed attempts,"
                " the last of which failed with net.protocol_error",
                lambda: fetch(client, get(other)),
            )
            assert (refused.opened_by, refused.attempts_used) == (
                "net.protocol_error",
                0,
            )

        await run_scenario(rig.clock, work)
    _, attempt = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.body_bytes, attempt.error) == (
        200,
        4,
        "net.protocol_error",
    )
    assert len(wire.peer.arrivals) == 2


# The circuit breaker.


async def test_an_error_that_opens_the_breaker_ends_its_request_as_itself() -> None:
    """Later requests are refused before a connection, naming its code."""
    numbers = Numbers(breaker_threshold=3)
    scenario = _scenario(
        _route(Reply(200)),
        origin=Origin("main", connections=(OnConnect.RESET,) * 10),
    )
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            url = wire.url("main", "/x")
            opener = await expect(
                ConnectFailedError,
                f'could not connect to {wire.origins["main"]} for "{url}"',
                lambda: fetch(client, _plain(wire)),
            )
            assert opener.attempts_used == 3
            refused = await expect(
                CircuitOpenError,
                f'the request to "{url}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after 3 consecutive failed attempts,"
                " the last of which failed with net.connect_failed",
                lambda: fetch(client, _plain(wire)),
            )
            assert (refused.opened_by, refused.attempts_used) == (
                "net.connect_failed",
                0,
            )

        await run_scenario(rig.clock, work)
    assert len(wire.peer.connections) == 3


@pytest.mark.parametrize("read", [True, False])
async def test_a_success_resets_the_breaker_once_its_body_has_arrived(
    *, read: bool
) -> None:
    """A 200 whose body is never read whole leaves the count of failures as it was."""
    numbers = Numbers(breaker_threshold=2)
    scenario = _scenario(
        _route(Reply(503), Reply(200, body=b"whole")),
        Route("main", "GET", "/y", (Reply(503), Reply(200))),
    )
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            async with client.send(_plain(wire)) as response:
                if read:
                    assert [piece async for piece in response.body] == [b"whole"]
            other = wire.url("main", "/y")
            if read:
                assert (await fetch(client, get(other))).status == 200
                return
            await expect(
                CircuitOpenError,
                f'the request to "{other}" was answered with status 503, which'
                f" opened the circuit breaker of the limit group {GROUP} after 2"
                " consecutive failed attempts",
                lambda: fetch(client, get(other)),
            )

        await run_scenario(rig.clock, work)


async def test_a_response_with_no_content_resets_the_breaker_at_its_head() -> None:
    """A HEAD has no body to wait for."""
    numbers = Numbers(breaker_threshold=2)
    scenario = _scenario(_route(Reply(503), Reply(200), method="HEAD"))
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            for _ in range(2):
                request = get(wire.url("main", "/x"), method=Method.HEAD)
                async with client.send(request) as response:
                    assert response.status == 200

        await run_scenario(rig.clock, work)
    assert len(wire.peer.arrivals) == 3


async def test_a_request_waiting_to_retry_fails_once_the_breaker_opens() -> None:
    """It is refused when it asks again, and never sent again."""
    numbers = Numbers(breaker_threshold=2)
    scenario = _scenario(_route(Reply(500)), Route("main", "GET", "/y", (Reply(503),)))
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        waiting, opener = wire.url("main", "/x"), wire.url("main", "/y")

        async def first() -> None:
            error = await expect(
                CircuitOpenError,
                f'the request to "{waiting}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after 2 consecutive failed attempts,"
                " the last of which was answered with status 503",
                lambda: fetch(client, get(waiting)),
            )
            assert error.attempts_used == 1

        async def second() -> None:
            error = await expect(
                CircuitOpenError,
                f'the request to "{opener}" was answered with status 503, which'
                f" opened the circuit breaker of the limit group {GROUP} after 2"
                " consecutive failed attempts",
                lambda: fetch(client, get(opener)),
            )
            assert error.attempts_used == 1

        await run_scenario(rig.clock, first, second)
    assert [(arrival.target, arrival.time) for arrival in wire.peer.arrivals] == [
        ("/x", 0.0),
        ("/y", INTERVAL),
    ]


async def test_a_hop_neither_counts_toward_the_breaker_nor_resets_it() -> None:
    """A failure, a redirect, and a failure open the breaker at a threshold of two.

    Had the redirect reset the count, the second failure would be returned;
    had it counted, the redirect itself would open the breaker.
    """
    numbers = Numbers(breaker_threshold=2)
    scenario = _scenario(
        _route(Reply(501), path="/f"),
        _route(redirect(302, OriginUrl("main", "/s")), path="/r"),
        _route(Reply(501), path="/s"),
    )
    rig = Rig()
    spec = Spec(("main",), numbers=numbers)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            assert (await fetch(client, get(wire.url("main", "/f")))).status == 501
            await expect(
                CircuitOpenError,
                f'the request to "{wire.url("main", "/s")}" was answered with status'
                f" 501, which opened the circuit breaker of the limit group {GROUP}"
                " after 2 consecutive failed attempts",
                lambda: fetch(client, get(wire.url("main", "/r"))),
            )

        await run_scenario(rig.clock, work)
    assert [arrival.target for arrival in wire.peer.arrivals] == ["/f", "/r", "/s"]


# Throttling feedback.


async def test_a_black_status_pauses_the_group_and_counts_as_a_failure() -> None:
    """A Black 200 is returned below the threshold, and opens the breaker at it."""
    numbers = Numbers(breaker_threshold=2)
    black = Reply(200, headers=(throttling(service=Throttle.BLACK),))
    rig = Rig()
    spec = Spec(("main",), throttled=True, numbers=numbers)
    async with (
        open_fake(
            _scenario(_route(black)), policies=table(spec), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            assert (await fetch(client, _plain(wire))).status == 200
            await expect(
                CircuitOpenError,
                f'the request to "{wire.url("main", "/x")}" was answered with status'
                " 200 and a Black throttling status, which opened the circuit breaker"
                f" of the limit group {GROUP} after 2 consecutive failed attempts",
                lambda: fetch(client, _plain(wire)),
            )

        await run_scenario(rig.clock, work)
    assert _times(wire) == [0.0, numbers.pause_after_503]
    attempt, *_ = rig.sink.of_kind(AttemptEvent)
    assert attempt.throttling is ThrottleStatus.BLACK


@pytest.mark.parametrize(
    ("color", "gap"),
    [
        (Throttle.GREEN, INTERVAL),
        (Throttle.YELLOW, INTERVAL),
        (Throttle.RED, 1 / NUMBERS.rate_at_red),
    ],
)
async def test_the_rate_follows_the_worst_recent_status(
    color: Throttle, gap: float
) -> None:
    """Green and Yellow keep the rate; Red slows the group to its rate at Red."""
    scenario = _scenario(_route(Reply(200, headers=(throttling(color, color, color),))))
    rig = Rig()
    spec = Spec(("main",), throttled=True)
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            for _ in range(3):
                await fetch(client, _plain(wire))

        await run_scenario(rig.clock, work)
    assert _times(wire) == [0.0, gap, 2 * gap]
    statuses = [event.throttling for event in rig.sink.of_kind(AttemptEvent)]
    assert statuses == [ThrottleStatus(color.value.lower())] * 3


async def test_a_pause_is_written_to_the_stored_time_that_every_run_reads() -> None:
    """Another run of the user, which saw no 503, reads its end there."""
    scenario = _scenario(_route(Reply(503), method="POST"))
    result, _, rig = await _one(
        scenario, lambda wire: get(wire.url("main", "/x"), method=Method.POST)
    )
    assert isinstance(result, Read)
    assert result.status == 503
    pause = timedelta(seconds=NUMBERS.pause_after_503)
    assert rig.stored.read(GROUP) == START_WALL + pause

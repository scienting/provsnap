# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Storms of throttling and failure, through the polite client, at the fault server.

Each test runs over every implementation of the `Transport` port that
`fault.harness.TRANSPORTS` lists, on the fake clock, and reads the other
end's arrival log as the independent witness: its times are the virtual
times at which the requests were admitted. A host that answers only 503
pauses its group for 10, 20, 40, and 80 seconds and then ends the run at the
breaker; one that answers only 429 does so after 1, 2, 4, and 8 seconds.
Requests that were waiting when a pause began are not sent during it.
"""

import itertools
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest

from fakes.clock import START_WALL
from fault.harness import (
    GROUP,
    OpenWire,
    Rig,
    Spec,
    eventually,
    expect,
    fetch,
    get,
    most_in_window,
    run_scenario,
    table,
    wire_fixture,
)
from fault.scenarios import (
    DateAfter,
    Header,
    OnConnect,
    Origin,
    Reply,
    Route,
    Scenario,
    Step,
    Throttle,
    Tls,
    html_page,
    retry_after,
    throttling,
)
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    RetriesExhaustedError,
    RetryAfterTooLongError,
    TlsFailedError,
)
from provsnap._net.events import AttemptEvent, ThrottleEvent
from provsnap._net.policy import Numbers

pytestmark = pytest.mark.anyio

open_wire = wire_fixture()

NUMBERS = Numbers()
RATE = 4.0
INTERVAL = 1 / RATE
HALVED = 1 / (RATE * NUMBERS.rate_after_pause)


def _scenario(*routes: Route, origin: Origin | None = None) -> Scenario:
    return Scenario(origins=(origin or Origin("main"),), routes=routes)


def _route(path: str, *steps: Step) -> Route:
    return Route("main", "GET", path, steps)


@pytest.mark.parametrize(
    ("status", "first"),
    [(503, NUMBERS.pause_after_503), (429, NUMBERS.pause_after_429)],
)
async def test_a_storm_ends_at_the_breaker_after_four_doubling_pauses(
    open_wire: OpenWire, status: int, first: float
) -> None:
    """Five arrivals, at the end of each pause, and then nothing more."""
    rig = Rig()
    scenario = _scenario(_route("/x", Reply(status, body=html_page(status))))
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        threshold = NUMBERS.breaker_threshold

        async def work() -> None:
            opened = await expect(
                CircuitOpenError,
                f'the request to "{url}" was answered with status {status}, which'
                f" opened the circuit breaker of the limit group {GROUP} after"
                f" {threshold} consecutive failed attempts",
                lambda: fetch(client, get(url)),
            )
            assert opened.attempts_used == threshold
            await expect(
                CircuitOpenError,
                f'the request to "{url}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after {threshold} consecutive failed"
                f" attempts, the last of which was answered with status {status}",
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
    pauses = [first * 2**n for n in range(threshold - 1)]
    assert pauses == [first, 2 * first, 4 * first, 8 * first]
    starts = [sum(pauses[:n]) for n in range(threshold)]
    assert [arrival.time for arrival in wire.peer.arrivals] == starts
    assert [event.pause for event in rig.sink.of_kind(ThrottleEvent)][
        : threshold - 1
    ] == pauses
    assert [event.monotonic for event in rig.sink.of_kind(AttemptEvent)] == starts


@pytest.mark.parametrize(
    ("status", "pause"),
    [(503, NUMBERS.pause_after_503), (429, NUMBERS.pause_after_429)],
)
async def test_requests_waiting_when_a_pause_begins_are_not_sent_in_it(
    open_wire: OpenWire, status: int, pause: float
) -> None:
    """Four requests wait for their slots; the first draws a 503 or a 429.

    None of the others keeps the admission it would have had: each asks again
    when it wakes, finds the pause, and waits it out. After it, the group runs
    at half its rate.
    """
    rig = Rig()
    rig.stored.update(GROUP, lambda _: START_WALL + timedelta(seconds=1))
    paths = [f"/w{index}" for index in range(4)]
    scenario = _scenario(
        _route(paths[0], Reply(status), Reply(200)),
        *(_route(path, Reply(200)) for path in paths[1:]),
    )
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        def worker(path: str) -> Callable[[], Awaitable[None]]:
            async def work() -> None:
                assert (await fetch(client, get(wire.url("main", path)))).status == 200

            return work

        await run_scenario(rig.clock, *(worker(path) for path in paths))
    end = 1.0 + pause
    assert [(arrival.target, arrival.time) for arrival in wire.peer.arrivals] == [
        ("/w0", 1.0),
        ("/w0", end),
        ("/w1", end + HALVED),
        ("/w2", end + 2 * HALVED),
        ("/w3", end + 3 * HALVED),
    ]
    times = [arrival.time for arrival in wire.peer.arrivals]
    assert [time for time in times if 1.0 < time < end] == []
    assert most_in_window(times, within=(end, end + NUMBERS.recent_window)) <= 2


async def test_a_retry_waits_and_passes_the_rate_gate(open_wire: OpenWire) -> None:
    """A storm of 500 answers ends after five attempts, each after a backoff.

    The group's rate is so slow that one interval is longer than the backoff
    before the first retry, and shorter than the backoff before each of the
    other three. A retry is sent at the later of two times, the end of the
    backoff before it and the group's next slot: the rate gate holds the
    first retry, and the backoff holds each of the others. A retry that
    skipped the gate would change the first gap, and one that skipped the
    backoff before it any of the others.
    """
    rig = Rig()
    calm = Numbers(breaker_threshold=50)
    slow = 1.6
    interval = 1 / slow
    draw = rig.source.random()
    backoffs = [draw * calm.backoff_base * 2**n for n in range(4)]
    assert backoffs[0] < interval < backoffs[1]
    scenario = _scenario(_route("/x", Reply(500, body=html_page(500))))
    policies = table(Spec(("main",), rate=slow, numbers=calm))
    async with (
        open_wire(scenario, policies=policies, clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            await expect(
                RetriesExhaustedError,
                f'the request to "{url}" was answered with status 500 on the last of'
                " its 5 attempts",
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
    times = [arrival.time for arrival in wire.peer.arrivals]
    assert len(times) == 5
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert gaps == [max(backoff, interval) for backoff in backoffs]


@pytest.mark.parametrize(
    "header",
    [retry_after(120), retry_after(DateAfter(120))],
    ids=["delay", "date"],
)
async def test_a_stated_wait_holds_the_group_and_the_request_is_sent_again(
    open_wire: OpenWire, header: Header
) -> None:
    """After a 429 that states two minutes, nothing arrives for two minutes.

    The wait is stated as a delay, or as an HTTP date that the other end
    writes against the fake clock's wall time.
    """
    rig = Rig()
    scenario = _scenario(
        _route("/x", Reply(429, headers=(header,)), Reply(200)),
        _route("/y", Reply(200)),
    )
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def first() -> None:
            read = await fetch(client, get(wire.url("main", "/x")))
            assert (read.status, read.attempts) == (200, 2)

        async def second() -> None:
            await rig.clock.wait_until(1.0)
            await fetch(client, get(wire.url("main", "/y")))

        await run_scenario(rig.clock, first, second)
    assert [(arrival.target, arrival.time) for arrival in wire.peer.arrivals] == [
        ("/x", 0.0),
        ("/x", 120.0),
        ("/y", 120.0 + HALVED),
    ]


async def test_a_stated_wait_on_a_200_pauses_nothing(open_wire: OpenWire) -> None:
    """The header is acted on only on a 429, a 503, or a redirect."""
    rig = Rig()
    scenario = _scenario(_route("/x", Reply(200, headers=(retry_after(120),))))
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            for _ in range(3):
                await fetch(client, get(wire.url("main", "/x")))

        await run_scenario(rig.clock, work)
    times = [arrival.time for arrival in wire.peer.arrivals]
    assert times == [0.0, INTERVAL, 2 * INTERVAL]


async def test_a_stated_wait_above_the_cap_fails_its_request(
    open_wire: OpenWire,
) -> None:
    """With `net.retry_after_too_long`, after one arrival."""
    rig = Rig()
    too_long = int(NUMBERS.retry_after_max) + 1
    scenario = _scenario(_route("/x", Reply(503, headers=(retry_after(too_long),))))
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            await expect(
                RetryAfterTooLongError,
                f'the request to "{url}" was answered with status 503 and asked by'
                f" Retry-After to wait more than {NUMBERS.retry_after_max:g} s, which"
                " is never waited out",
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
    assert len(wire.peer.arrivals) == 1


async def test_an_untrusted_certificate_draws_one_connection_only(
    open_wire: OpenWire,
) -> None:
    """A certificate failure is never retried."""
    rig = Rig()
    scenario = _scenario(
        _route("/x", Reply(200)), origin=Origin("main", tls=Tls.UNTRUSTED)
    )
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            error = await expect(
                TlsFailedError,
                f'the certificate of {wire.origins["main"]} did not verify for "{url}"',
                lambda: fetch(client, get(url)),
            )
            assert error.attempts_used == 1

        await run_scenario(rig.clock, work)
        await eventually(lambda: len(wire.peer.connections) >= 1)
    assert len(wire.peer.connections) == 1
    assert wire.peer.arrivals == ()


async def test_connections_that_fail_open_the_breaker(open_wire: OpenWire) -> None:
    """The failure that opens it ends its own request; the next one names its code."""
    rig = Rig()
    threshold = NUMBERS.breaker_threshold
    resets = (OnConnect.RESET,) * threshold
    scenario = _scenario(
        _route("/x", Reply(200)), origin=Origin("main", connections=resets)
    )
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            opener = await expect(
                ConnectFailedError,
                f'could not connect to {wire.origins["main"]} for "{url}"',
                lambda: fetch(client, get(url)),
            )
            assert opener.attempts_used == threshold
            refused = await expect(
                CircuitOpenError,
                f'the request to "{url}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after {threshold} consecutive failed"
                " attempts, the last of which failed with net.connect_failed",
                lambda: fetch(client, get(url)),
            )
            assert refused.opened_by == "net.connect_failed"

        await run_scenario(rig.clock, work)
        await eventually(lambda: len(wire.peer.connections) >= threshold)
    assert len(wire.peer.connections) == threshold
    assert wire.peer.arrivals == ()


async def test_five_black_responses_open_the_breaker(open_wire: OpenWire) -> None:
    """Black counts as a failure, and pauses the group as a 503 does."""
    rig = Rig()
    black = Reply(200, headers=(throttling(service=Throttle.BLACK),))
    scenario = _scenario(_route("/x", black))
    spec = Spec(("main",), throttled=True)
    async with (
        open_wire(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        threshold = NUMBERS.breaker_threshold

        async def work() -> None:
            for _ in range(threshold - 1):
                assert (await fetch(client, get(url))).status == 200
            await expect(
                CircuitOpenError,
                f'the request to "{url}" was answered with status 200 and a Black'
                " throttling status, which opened the circuit breaker of the limit"
                f" group {GROUP} after {threshold} consecutive failed attempts",
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
    first = NUMBERS.pause_after_503
    pauses = [first * 2**n for n in range(threshold - 1)]
    starts = [sum(pauses[:n]) for n in range(threshold)]
    assert [arrival.time for arrival in wire.peer.arrivals] == starts

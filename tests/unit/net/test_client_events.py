# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The events that the polite client records, over the fake transport.

The client records `opened` with what the transport reports and the rates
in force, and `closed` on every way out of its context. Between them, it
records an event for each request sent, each wait, and each change of a
group's throttling. Each event has a sequence number that counts with no
gap, and every URL in one is redacted.
"""

from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
from typing import override

import anyio
import pytest

from fakes.clock import START_WALL
from fakes.sinks import ListSink
from fault.harness import (
    GROUP,
    Rig,
    Spec,
    fetch,
    get,
    info,
    open_fake,
    run_scenario,
    table,
)
from fault.scenarios import (
    Origin,
    Reply,
    Route,
    Scenario,
    Step,
    Throttle,
    throttling,
)
from provsnap._net.events import (
    AttemptEvent,
    ClosedEvent,
    GroupRate,
    HeaderState,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
    ThrottleStatus,
    WaitEvent,
)
from provsnap._net.policy import Numbers
from provsnap._ports import Method

pytestmark = pytest.mark.anyio

NUMBERS = Numbers()
RATE = 4.0


def _scenario(*routes: Route) -> Scenario:
    return Scenario(origins=(Origin("main"), Origin("other")), routes=routes)


def _route(*steps: Step, path: str = "/x", method: str = "GET") -> Route:
    return Route("main", method, path, steps)


def _sequence(events: tuple[NetEvent, ...]) -> list[int]:
    return [event.seq for event in events]


# Opened and closed.


@pytest.mark.parametrize("contact", [None, "lab@example.org"])
async def test_opened_records_what_the_transport_reports(contact: str | None) -> None:
    """The contact, whether it is the default, and the rate of each bound group."""
    rig = Rig()
    policies = table(Spec(("other",), name="second", rate=2.0), Spec(("main",)))
    async with (
        open_fake(
            _scenario(), policies=policies, clock=rig.clock, contact=contact
        ) as wire,
        rig.client(wire) as client,
    ):
        assert client.default_contact is (contact is None)
        assert client.origins == frozenset(wire.origins.values())
    opened, closed = rig.sink.events
    assert opened == OpenedEvent(
        seq=0,
        monotonic=0.0,
        wall=START_WALL,
        transport=info(contact),
        rates=(GroupRate(group=GROUP, rate=RATE), GroupRate(group="second", rate=2.0)),
    )
    assert isinstance(opened, OpenedEvent)
    assert opened.transport.default_contact is (contact is None)
    assert closed == ClosedEvent(seq=1, monotonic=0.0, wall=START_WALL)


async def test_opened_records_the_rate_in_force_in_the_process() -> None:
    """A rate that a pause halved for the process is the one in force."""
    rig = Rig()
    scenario = _scenario(_route(Reply(503), method="POST"))
    async with open_fake(
        scenario, policies=table(Spec(("main",))), clock=rig.clock
    ) as wire:
        async with rig.client(wire) as client:

            async def work() -> None:
                request = get(wire.url("main", "/x"), method=Method.POST)
                assert (await fetch(client, request)).status == 503

            await run_scenario(rig.clock, work)
        later = ListSink()
        rig.sink = later
        async with rig.client(wire, origins=("main",)):
            pass
    opened, _ = later.events
    assert isinstance(opened, OpenedEvent)
    assert opened.rates == (
        GroupRate(group=GROUP, rate=RATE * NUMBERS.rate_after_pause),
    )


class _CallerError(Exception):
    """An error of the caller's own, raised inside the client's context."""


@pytest.mark.parametrize("way", ["normal", "error", "cancel"])
async def test_closed_is_recorded_on_every_way_out(way: str) -> None:
    """After a request, whether the block ends, raises, or is canceled."""
    rig = Rig()
    async with open_fake(
        _scenario(_route(Reply(200))), policies=table(Spec(("main",))), clock=rig.clock
    ) as wire:

        async def work() -> None:
            caller: AbstractContextManager[object] = (
                pytest.raises(_CallerError) if way == "error" else nullcontext()
            )
            with anyio.CancelScope() as scope, caller:
                async with rig.client(wire) as client:
                    await fetch(client, get(wire.url("main", "/x")))
                    if way == "error":
                        raise _CallerError
                    if way == "cancel":
                        scope.cancel()
                        await anyio.lowlevel.checkpoint()

        await run_scenario(rig.clock, work)
    events = rig.sink.events
    assert [type(event) for event in events] == [OpenedEvent, AttemptEvent, ClosedEvent]
    assert _sequence(events) == [0, 1, 2]


# Requests, waits, and redaction.


async def test_every_event_holds_urls_redacted_but_for_safe_parameters() -> None:
    """A parameter that the policy marks safe is kept; any other value is not."""
    rig = Rig()
    target = "/x?key=canary-7f3a&page=2"
    async with (
        open_fake(
            _scenario(_route(Reply(500), Reply(200), path=target)),
            policies=table(Spec(("main",), safe=frozenset({"page"}))),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            await fetch(client, get(wire.url("main", target)))

        await run_scenario(rig.clock, work)
    attempts = rig.sink.of_kind(AttemptEvent)
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert {event.target for event in (*attempts, wait)} == {"/x?key=REDACTED&page=2"}
    assert all("canary" not in event.model_dump_json() for event in rig.sink.events)
    assert _sequence(rig.sink.events) == list(range(len(rig.sink.events)))


@pytest.mark.parametrize(
    ("header", "reading"),
    [
        (None, HeaderState.MISSING),
        (("X-Throttling-Control", "Request Count status: Red"), HeaderState.INVALID),
        (throttling(Throttle.GREEN, Throttle.YELLOW), ThrottleStatus.YELLOW),
    ],
)
async def test_an_attempt_records_the_throttling_its_response_reported(
    header: tuple[str, str] | None, reading: ThrottleStatus | HeaderState
) -> None:
    """A header that is missing or does not parse is recorded as such."""
    rig = Rig()
    reply = Reply(200, headers=() if header is None else (header,))
    async with (
        open_fake(
            _scenario(_route(reply)),
            policies=table(Spec(("main",), throttled=True)),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            await fetch(client, get(wire.url("main", "/x")))

        await run_scenario(rig.clock, work)
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert attempt.throttling == reading


# Throttling.


class _Reading(ListSink):
    """A list sink that reads the stored time when a pause is recorded."""

    def __init__(self, rig: Rig) -> None:
        """Start with no events.

        Args:
            rig: The rig whose stored times it reads.
        """
        super().__init__()
        self._rig = rig
        self.stored: list[object] = []

    @override
    def __call__(self, event: NetEvent) -> None:
        """Keep the event, and the stored time when it records a pause.

        Args:
            event: The event.
        """
        super().__call__(event)
        if isinstance(event, ThrottleEvent) and event.pause is not None:
            self.stored.append(self._rig.stored.read(GROUP))


async def test_a_pause_is_recorded_once_the_stored_time_holds_it() -> None:
    """Every run of the user can see the pause by the time it is recorded."""
    rig = Rig()
    sink = _Reading(rig)
    rig.sink = sink
    async with (
        open_fake(
            _scenario(_route(Reply(503), Reply(200))),
            policies=table(Spec(("main",))),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            await fetch(client, get(wire.url("main", "/x")))

        await run_scenario(rig.clock, work)
    pause = NUMBERS.pause_after_503
    (throttle,) = sink.of_kind(ThrottleEvent)
    assert throttle == ThrottleEvent(
        seq=throttle.seq,
        monotonic=0.0,
        wall=START_WALL,
        group=GROUP,
        status=None,
        rate=RATE * NUMBERS.rate_after_pause,
        pause=pause,
    )
    assert sink.stored == [START_WALL + timedelta(seconds=pause)]


async def test_a_change_of_status_or_rate_is_recorded_when_it_is_met() -> None:
    """Red when a response reports it, and the end of its window at an admission."""
    rig = Rig()
    red = Reply(200, headers=(throttling(service=Throttle.RED),))
    scenario = _scenario(_route(red), _route(Reply(200), path="/y"))
    later = NUMBERS.recent_window + 10
    async with (
        open_fake(
            scenario, policies=table(Spec(("main",), throttled=True)), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            await fetch(client, get(wire.url("main", "/x")))
            await rig.clock.wait_until(later)
            await fetch(client, get(wire.url("main", "/y")))

        await run_scenario(rig.clock, work)
    assert [
        (event.monotonic, event.status, event.rate, event.pause)
        for event in rig.sink.of_kind(ThrottleEvent)
    ] == [
        (0.0, ThrottleStatus.RED, NUMBERS.rate_at_red, None),
        (later, None, RATE, None),
    ]

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fault tests of a plain exchange through the polite client.

Each runs over every implementation of the `Transport` port that
`fault.harness.TRANSPORTS` lists, through the fixture `open_wire`, as every
fault module of the client does. The rig that the tests of the client build
on is in `fault.harness`.
"""

import anyio
import pytest

from fakes.clock import FakeClock
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fakes.transport import FakeTransport, fake_ports, user_agent
from fault.harness import (
    GROUP,
    HANG_GUARD,
    OpenWire,
    Read,
    Rig,
    Spec,
    Steady,
    fetch,
    get,
    info,
    origins_of,
    run_scenario,
    table,
    wire_fixture,
)
from fault.scenarios import Origin, Reply, Route, Scenario
from provsnap._net.client import PoliteClient
from provsnap._net.errors import RedactedUrl
from provsnap._net.events import AttemptEvent, ClosedEvent, GroupRate, OpenedEvent
from provsnap._net.limiter import Politeness
from provsnap._ports import Method, ResponseClass, Transport

open_wire = wire_fixture()


def _plain(*replies: Reply) -> Scenario:
    return Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", replies),),
    )


@pytest.mark.anyio
async def test_a_response_passes_through_the_client(open_wire: OpenWire) -> None:
    """The status, the headers, and the body as served, from one attempt."""
    rig = Rig()
    reply = Reply(200, headers=(("Content-Type", "text/plain"),), body=b"payload")
    policies = table(Spec(("main",)))
    async with (
        open_wire(_plain(reply), policies=policies, clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        read: list[Read] = []

        async def work() -> None:
            with anyio.fail_after(HANG_GUARD):
                read.append(await fetch(client, get(wire.url("main", "/x"))))

        await run_scenario(rig.clock, work)
    (result,) = read
    assert (result.status, result.body, result.attempts) == (200, b"payload", 1)
    assert result.headers.get("Content-Type") == "text/plain"
    (arrival,) = wire.peer.arrivals
    assert (arrival.method, arrival.target, arrival.time) == ("GET", "/x", 0.0)
    assert arrival.header("User-Agent") == user_agent()
    opened, attempt, closed = rig.sink.events
    assert isinstance(opened, OpenedEvent)
    assert opened.transport == wire.info
    assert opened.rates == (GroupRate(group=GROUP, rate=4.0),)
    assert attempt == AttemptEvent(
        seq=1,
        monotonic=0.0,
        wall=rig.clock.wall(),
        origin=str(wire.origins["main"]),
        method=Method.GET,
        target=RedactedUrl("/x"),
        attempt=1,
        status=200,
        body_bytes=len(b"payload"),
    )
    assert closed == ClosedEvent(seq=2, monotonic=0.0, wall=rig.clock.wall())


@pytest.mark.anyio
async def test_what_is_sent_is_the_url_as_parsed(open_wire: OpenWire) -> None:
    """Dot segments go and an escape of an unreserved character is decoded."""
    rig = Rig()
    async with (
        open_wire(_plain(Reply(204)), policies=table(), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            request = get(
                wire.url("main", "/a/../%78"),
                response_class=ResponseClass.FILE,
                deadline=10.0,
            )
            assert (await fetch(client, request)).status == 204

        await run_scenario(rig.clock, work)
    (arrival,) = wire.peer.arrivals
    assert arrival.target == "/x"


def test_the_client_is_a_transport() -> None:
    """It satisfies the port, so an adapter's context can hold it."""
    scenario = _plain(Reply(200))
    origins = origins_of(fake_ports(scenario))
    transport: Transport = PoliteClient(
        FakeTransport(scenario),
        origins=origins.values(),
        policies=table()(origins),
        politeness=Politeness(),
        stored=InMemoryStoredTime(),
        clock=FakeClock(),
        source=Steady(0.5),
        sink=ListSink(),
        info=info(),
    )
    assert callable(transport.send)

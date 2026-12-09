# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Redirects and ceilings, through the polite client, at the fault server.

Each test runs over every implementation of the `Transport` port that
`fault.harness.TRANSPORTS` lists, on the fake clock, and reads the other
end's arrival log as the independent witness. A redirect loop stops at the
hop cap, and every hop is in the events and in the arrival log, within the
rate. With a ceiling of N, the other end logs exactly N requests, with every
hop and retry counted. After a redirect to another origin, the second origin
receives no credential and no body, and a hop that breaks the URL rules
never reaches it. Nor does a hop to an origin that the request does not
name, as an adapter's context names the adapter's own hosts.
"""

import itertools
from dataclasses import replace

import pytest

from fakes.transport import user_agent
from fault.harness import (
    OpenWire,
    Rig,
    Spec,
    Wire,
    expect,
    fetch,
    get,
    most_in_window,
    run_scenario,
    table,
    wire_fixture,
)
from fault.scenarios import (
    Origin,
    OriginUrl,
    Reply,
    Route,
    Scenario,
    Step,
    redirect,
)
from provsnap._net.errors import (
    CeilingExceededError,
    RedirectRefusedError,
    TooManyRedirectsError,
)
from provsnap._net.events import AttemptEvent, HopEvent
from provsnap._net.policy import Numbers
from provsnap._ports import Credential, Method, Request

pytestmark = pytest.mark.anyio

open_wire = wire_fixture()

NUMBERS = Numbers()
RATE = 4.0
INTERVAL = 1 / RATE
KEY = "X-Api-Key"
CANARY = "canary-7f3a"


def _scenario(*routes: Route) -> Scenario:
    return Scenario(origins=(Origin("main"), Origin("other")), routes=routes)


def _route(path: str, *steps: Step, method: str = "GET", origin: str = "main") -> Route:
    return Route(origin, method, path, steps)


def _loop() -> Scenario:
    return _scenario(
        _route("/a", redirect(302, OriginUrl("main", "/b"))),
        _route("/b", redirect(302, OriginUrl("main", "/a"))),
    )


def _sent(rig: Rig) -> list[tuple[str, float]]:
    # Every request that the events say was sent, in the order it was sent.
    events = [*rig.sink.of_kind(AttemptEvent), *rig.sink.of_kind(HopEvent)]
    return [
        (event.target, event.monotonic)
        for event in sorted(events, key=lambda event: event.monotonic)
    ]


def _arrived(wire: Wire) -> list[tuple[str, float]]:
    return [(arrival.target, arrival.time) for arrival in wire.peer.arrivals]


async def test_a_redirect_loop_stops_at_the_hop_cap(open_wire: OpenWire) -> None:
    """Every hop is in the events and the arrival log, each within the rate."""
    rig = Rig()
    async with (
        open_wire(_loop(), policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/a")

        async def work() -> None:
            error = await expect(
                TooManyRedirectsError,
                f'the request to "{url}" was redirected more than'
                f" {NUMBERS.max_hops} times",
                lambda: fetch(client, get(url)),
            )
            assert error.attempts_used == 1

        await run_scenario(rig.clock, work)
    arrived = _arrived(wire)
    assert len(arrived) == 1 + NUMBERS.max_hops
    assert _sent(rig) == arrived
    assert [event.hop for event in rig.sink.of_kind(HopEvent)] == list(
        range(1, NUMBERS.max_hops + 1)
    )
    times = [time for _, time in arrived]
    assert all(
        later - earlier >= INTERVAL for earlier, later in itertools.pairwise(times)
    )
    assert most_in_window(times) <= RATE
    assert {arrival.header("User-Agent") for arrival in wire.peer.arrivals} == {
        user_agent()
    }


@pytest.mark.parametrize("ceiling", [1, 3])
async def test_with_a_ceiling_of_n_the_host_logs_exactly_n_requests(
    open_wire: OpenWire, ceiling: int
) -> None:
    """Hops count as every request does, and the one past the ceiling is not sent."""
    rig = Rig()
    async with (
        open_wire(_loop(), policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire, ceilings={"main": ceiling}) as client,
    ):
        url = wire.url("main", "/a")
        refused = wire.url("main", "/b" if ceiling % 2 else "/a")

        async def work() -> None:
            await expect(
                CeilingExceededError,
                f'the request to "{refused}" was not sent: it would pass the ceiling'
                f" of {ceiling} requests to {wire.origins['main']}",
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
        assert client.counted(wire.origins["main"]) == ceiling
    assert len(wire.peer.arrivals) == ceiling


async def test_with_a_ceiling_retries_count_too(open_wire: OpenWire) -> None:
    """A storm of 503 answers meets a ceiling of three after three arrivals."""
    rig = Rig()
    scenario = _scenario(_route("/x", Reply(503)))
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire, ceilings={"main": 3}) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            error = await expect(
                CeilingExceededError,
                f'the request to "{url}" was not sent: it would pass the ceiling of 3'
                f" requests to {wire.origins['main']}",
                lambda: fetch(client, get(url)),
            )
            assert error.attempts_used == 3

        await run_scenario(rig.clock, work)
    assert len(wire.peer.arrivals) == 3


def _keyed(wire: Wire, method: Method = Method.GET) -> Request:
    post = method is Method.POST
    return get(
        wire.url("main", f"/a?key={CANARY}"),
        method=method,
        headers=(("Content-Type", "text/plain"),) if post else (),
        body=CANARY.encode() if post else None,
        reads_only=post,
        credential=Credential(wire.origins["main"], KEY, CANARY),
    )


@pytest.mark.parametrize(
    ("method", "status"), [(Method.GET, 302), (Method.GET, 307), (Method.POST, 303)]
)
async def test_after_a_redirect_to_another_origin_it_gets_no_credential_or_body(
    open_wire: OpenWire, method: Method, status: int
) -> None:
    """The second origin's log shows no credential header and no body."""
    rig = Rig()
    scenario = _scenario(
        _route(
            f"/a?key={CANARY}",
            redirect(status, OriginUrl("other", "/b")),
            method=method,
        ),
        _route("/b", Reply(200), origin="other"),
    )
    async with (
        open_wire(
            scenario, policies=table(Spec(("main", "other"))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            assert (await fetch(client, _keyed(wire, method))).status == 200

        await run_scenario(rig.clock, work)
    first, hop = wire.peer.arrivals
    assert first.header(KEY) == CANARY
    assert (hop.origin, hop.method, hop.body) == ("other", "GET", b"")
    assert hop.header(KEY) is None
    assert hop.header("Content-Type") is None
    assert all(CANARY not in value for _, value in hop.headers)


async def test_a_body_is_never_carried_to_another_origin(open_wire: OpenWire) -> None:
    """A 307 that would resend a POST's body elsewhere is refused; nothing arrives."""
    rig = Rig()
    scenario = _scenario(
        _route(
            f"/a?key={CANARY}",
            redirect(307, OriginUrl("other", "/b")),
            method="POST",
        )
    )
    async with (
        open_wire(
            scenario, policies=table(Spec(("main", "other"))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            await expect(
                RedirectRefusedError,
                f'the redirect to "{wire.url("other", "/b")}" is refused: it would'
                " carry the request's body to another origin",
                lambda: fetch(client, _keyed(wire, Method.POST)),
            )

        await run_scenario(rig.clock, work)
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]
    assert [record.origin for record in wire.peer.connections] == ["main"]


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        (OriginUrl("other", "/b", scheme="http"), "its scheme is not https"),
        (OriginUrl("other", "/b"), "its origin is not one that this client may reach"),
    ],
)
async def test_a_hop_that_breaks_the_url_rules_never_reaches_the_second_origin(
    open_wire: OpenWire, location: OriginUrl, reason: str
) -> None:
    """It is refused before a connection: the second origin's log stays empty."""
    rig = Rig()
    scenario = _scenario(_route("/a", redirect(302, location)))
    async with (
        open_wire(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire, origins=("main",)) as client,
    ):
        url = wire.url("main", "/a")
        shown = wire.url("other", "/b").replace("https:", f"{location.scheme}:", 1)

        async def work() -> None:
            await expect(
                RedirectRefusedError,
                f'the redirect to "{shown}" is refused: {reason}',
                lambda: fetch(client, get(url)),
            )

        await run_scenario(rig.clock, work)
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]
    assert [record.origin for record in wire.peer.connections] == ["main"]


async def test_a_hop_to_another_adapter_s_host_never_reaches_it(
    open_wire: OpenWire,
) -> None:
    """The client may reach both origins, but the request names its own alone."""
    rig = Rig()
    scenario = _scenario(
        _route("/a", redirect(302, OriginUrl("other", "/secret.json"))),
        _route("/secret.json", Reply(200, body=b"canary"), origin="other"),
    )
    async with (
        open_wire(
            scenario, policies=table(Spec(("main", "other"))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):
        request = replace(
            get(wire.url("main", "/a")), origins=frozenset({wire.origins["main"]})
        )
        shown = wire.url("other", "/secret.json")

        async def work() -> None:
            await expect(
                RedirectRefusedError,
                f'the redirect to "{shown}" is refused: its origin is not one that'
                " this request may reach",
                lambda: fetch(client, request),
            )

        await run_scenario(rig.clock, work)
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]
    assert [record.origin for record in wire.peer.connections] == ["main"]


async def test_a_response_carries_the_url_that_answered(open_wire: OpenWire) -> None:
    """After hops, the URL of the last one followed; with none, the request's own.

    Each is the URL as it was parsed and sent, so a download resumes only
    where its file began.
    """
    rig = Rig()
    scenario = _scenario(
        _route("/a", redirect(302, OriginUrl("main", "/b?page=2"))),
        _route("/b?page=2", redirect(307, OriginUrl("other", "/c"))),
        _route("/c", Reply(200), origin="other"),
        _route("/e/f", Reply(200)),
    )
    async with (
        open_wire(
            scenario, policies=table(Spec(("main", "other"))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):
        urls: list[str] = []

        async def work() -> None:
            for target in ("/a", "/e/./g/../f"):
                async with client.send(get(wire.url("main", target))) as response:
                    urls.append(response.url)

        await run_scenario(rig.clock, work)
    assert urls == [wire.url("other", "/c"), wire.url("main", "/e/f")]

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the virtual-time harness of the fault tests, `fault.harness`.

The central one runs workers that wait on the fake clock and send requests
to the fault server over TLS. Every arrival is stamped with the virtual time
at which its worker sent it, because the clock cannot move while a worker
waits on the network. The others pin the harness's checks, its pool of
workers, the window count of the politeness checks, and the policies it
builds.
"""

import contextlib
import ssl

import anyio
import anyio.abc
import pytest

from fakes.clock import FakeClock, VirtualTimeError
from fakes.transport import FakeTransport
from fault.harness import (
    API_GROUP,
    Exchange,
    StartServer,
    Work,
    eventually,
    most_in_window,
    origins_of,
    policy_table,
    pool,
    run_pool,
    run_scenario,
)
from fault.scenarios import LOCALHOST, Origin, Reply, Route, Scenario
from fault.server import Certificates, FaultServer
from provsnap._net.policy import DEFAULT, HostKind, Numbers, Timeouts
from provsnap._net.urls import UrlOrigin

pytestmark = pytest.mark.anyio


async def _get(server: FaultServer, certificates: Certificates, target: str) -> bytes:
    context = ssl.create_default_context(cafile=certificates.authority)
    stream: anyio.abc.ByteStream
    async with await anyio.connect_tcp(
        LOCALHOST,
        server.port("main"),
        ssl_context=context,
        tls_standard_compatible=False,
    ) as stream:
        await stream.send(f"GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        data = b""
        while not data.endswith(b"done"):
            data += await stream.receive()
    return data


async def test_arrivals_are_stamped_with_the_virtual_time_of_their_sending(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The clock stands still while a worker waits on the server."""
    targets = [f"/{index}" for index in range(6)]
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=tuple(
            Route("main", "GET", target, (Reply(200, body=b"done"),))
            for target in targets
        ),
    )
    clock = FakeClock()
    server = fault_server(scenario, clock=clock)
    sent: list[tuple[str, float]] = []

    def worker(start: float, mine: list[str]) -> Work:
        async def work() -> None:
            for step, target in enumerate(mine):
                await clock.wait_until(start + step)
                sent.append((target, clock.monotonic()))
                await _get(server, fault_certificates, target)

        return work

    await run_scenario(clock, worker(0.5, targets[:3]), worker(0.25, targets[3:]))
    assert sent == [
        ("/3", 0.25),
        ("/0", 0.5),
        ("/4", 1.25),
        ("/1", 1.5),
        ("/5", 2.25),
        ("/2", 2.5),
    ]
    assert [(arrival.target, arrival.time) for arrival in server.arrivals] == sent


async def test_a_wait_outside_the_participants_fails_the_scenario() -> None:
    """Even when the code under test catches the clock's error."""
    clock = FakeClock()

    async def hidden() -> None:
        with contextlib.suppress(VirtualTimeError):
            await clock.wait_until(1.0)

    async def work() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(hidden)

    with pytest.raises(AssertionError) as caught:
        await run_scenario(clock, work)
    assert str(caught.value) == (
        "the virtual-time rule was broken: a task that is not a participant tried"
        " to wait on the clock"
    )


async def test_a_pool_takes_each_item_once_in_turn() -> None:
    """Each worker takes the next item when it is free, with no wait on another."""
    clock = FakeClock()
    handled: list[tuple[int, float]] = []

    async def handle(item: int) -> None:
        await clock.wait_until(clock.monotonic() + item)
        handled.append((item, clock.monotonic()))

    group = policy_table({"main": UrlOrigin(LOCALHOST, 1)}).group_for(
        UrlOrigin(LOCALHOST, 1)
    )
    await run_pool(clock, group, [3, 1, 1, 2, 1], handle, workers=2)
    # Equal waits wake in the order they began: the 2 began at 2.0, the last
    # 1 at 3.0.
    assert handled == [(1, 1.0), (1, 2.0), (3, 3.0), (2, 4.0), (1, 4.0)]
    assert clock.participants == 0


async def test_a_pool_has_no_more_workers_than_connections() -> None:
    """Else a worker could wait for a connection that another holds."""
    group = policy_table({"main": UrlOrigin(LOCALHOST, 1)}).group_for(
        UrlOrigin(LOCALHOST, 1)
    )

    async def handle(item: int) -> None:
        del item

    with pytest.raises(ValueError, match=r"^a scenario of 5 workers needs more"):
        await run_pool(FakeClock(), group, [1], handle, workers=group.connections + 1)
    with pytest.raises(ValueError, match=r"^a pool has at least one worker$"):
        pool([1], handle, 0)
    assert len(pool([1], handle, 3)) == 3


async def test_eventually_waits_for_a_condition_and_no_longer() -> None:
    """It returns once the condition holds, and fails at its guard."""
    seen: list[int] = []

    async def later() -> None:
        await anyio.sleep(0.01)
        seen.append(1)

    async with anyio.create_task_group() as group:
        group.start_soon(later)
        await eventually(lambda: bool(seen))
    with pytest.raises(TimeoutError):
        await eventually(lambda: False, guard=0.02)


@pytest.mark.parametrize(
    ("times", "width", "within", "most"),
    [
        ([], 1.0, None, 0),
        ([0.0, 0.5, 0.99, 1.0, 1.5], 1.0, None, 3),
        ([0.0, 1.0, 2.0], 1.0, None, 1),
        ([2.0, 0.0, 1.0, 0.5], 1.0, None, 2),
        ([0.0, 0.1, 0.2, 1.0, 1.5, 1.9, 2.0], 1.0, (1.0, 2.0), 3),
        ([0.0, 0.1, 0.2, 1.0, 1.5, 1.9, 2.0], 1.0, (1.0, 2.5), 3),
        ([0.0, 0.1, 0.2, 1.0], 1.0, (0.5, 1.4), 0),
        ([0.0, 0.1, 0.2, 1.0, 1.6, 1.7], 1.0, (0.5, 1.8), 3),
        ([0.0, 0.25, 0.5, 0.75], 0.5, None, 2),
    ],
)
def test_most_in_window_counts_half_open_windows(
    times: list[float], width: float, within: tuple[float, float] | None, most: int
) -> None:
    """A window holds its start and not its end; a stretch holds whole windows."""
    assert most_in_window(times, width, within=within) == most


def test_the_policy_table_puts_the_api_origins_in_one_group() -> None:
    """Every other origin is a file host of its own, and all share the numbers."""
    origins = origins_of({"api": 2001, "files": 2002})
    assert origins == {
        "api": UrlOrigin(LOCALHOST, 2001),
        "files": UrlOrigin(LOCALHOST, 2002),
    }
    numbers = Numbers(timeouts=Timeouts(read=0.5))
    table = policy_table(origins, api=("api",), numbers=numbers)
    api = table.group_for(origins["api"])
    files = table.group_for(origins["files"])
    assert (api.name, files.name) == (API_GROUP, "localhost_2002")
    assert table.host_for(origins["api"]).kind is HostKind.API
    assert table.host_for(origins["files"]).kind is HostKind.FILE
    assert (api.rate, api.connections) == (DEFAULT.rate, DEFAULT.connections)
    assert api.numbers == files.numbers == numbers
    assert policy_table(origins).groups == ()
    with pytest.raises(
        ValueError, match=r"^the API origins \['gone'\] are not origins"
    ):
        policy_table(origins, api=("gone",))


def test_an_exchange_builds_urls_on_its_origins() -> None:
    """The origin's text, then the target."""
    scenario = Scenario(origins=(Origin("main"),))
    fake = FakeTransport(scenario)
    exchange = Exchange(fake, fake, {"main": fake.origin("main")})
    assert exchange.url("main", "/a?b") == f"https://localhost:{fake.ports['main']}/a?b"
    assert exchange.url("main") == f"https://localhost:{fake.ports['main']}/"

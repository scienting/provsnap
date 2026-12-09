# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The overall deadline, through the polite client, at the fault server.

Each test runs over every implementation of the `Transport` port that
`fault.harness.TRANSPORTS` lists. A head that never comes and a body that
trickles without end each end in `DeadlineExceededError` with its whole
message, the attempt's event names the code, and the other end's log shows
the connection closed by the client. The phase timeouts are the policy's
defaults, far longer than the deadline, so only the deadline can end either
stall. No verdict rests on a measured duration.
"""

import anyio
import pytest
from exact_errors import raises_exactly

from fault.harness import (
    HANG_GUARD,
    OpenWire,
    Rig,
    Spec,
    eventually,
    expect,
    fetch,
    get,
    run_scenario,
    table,
    wire_fixture,
)
from fault.scenarios import Origin, Route, Scenario, Stall, Step, Trickle
from fault.server import Closer
from provsnap._net.errors import DeadlineExceededError
from provsnap._net.events import AttemptEvent
from provsnap._net.policy import Numbers

pytestmark = pytest.mark.anyio

open_wire = wire_fixture()

DEADLINE = 1.0
"""The call's deadline, in seconds: within it a head surely comes, if any."""


def _scenario(step: Step) -> Scenario:
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (step,)),)
    )


def _passed(url: str) -> str:
    return (
        f'the request to "{url}" did not end within its deadline of {DEADLINE:g} s'
        " from its admission"
    )


async def test_a_head_that_never_comes_ends_at_the_deadline(
    open_wire: OpenWire,
) -> None:
    """The request was read and is never answered; the read timeout is far off."""
    rig = Rig()
    assert Numbers().timeouts.read > DEADLINE
    async with (
        open_wire(
            _scenario(Stall()), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            with anyio.fail_after(HANG_GUARD):
                error = await expect(
                    DeadlineExceededError,
                    _passed(url),
                    lambda: fetch(client, get(url, deadline=DEADLINE)),
                )
            assert error.attempts_used == 1

        await run_scenario(rig.clock, work)
        await eventually(
            lambda: (
                [record.closed_by for record in wire.peer.connections]
                == [Closer.CLIENT]
            )
        )
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (None, "net.deadline_exceeded")
    assert len(wire.peer.arrivals) == 1


async def test_a_body_that_trickles_without_end_ends_at_the_deadline(
    open_wire: OpenWire,
) -> None:
    """A byte comes far more often than the read timeout, and the body never ends."""
    rig = Rig()
    trickle = Trickle(interval=0.01)
    assert Numbers().timeouts.read > trickle.interval
    async with (
        open_wire(
            _scenario(trickle), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        received = bytearray()

        async def work() -> None:
            with (
                anyio.fail_after(HANG_GUARD),
                raises_exactly(DeadlineExceededError, _passed(url)),
            ):
                async with client.send(get(url, deadline=DEADLINE)) as response:
                    async for piece in response.body:
                        received.extend(piece)

        await run_scenario(rig.clock, work)
        await eventually(
            lambda: (
                [record.closed_by for record in wire.peer.connections]
                == [Closer.CLIENT]
            )
        )
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (200, "net.deadline_exceeded")
    assert attempt.body_bytes == len(received) > 0
    assert set(received) == {ord(".")}

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The polite client's overall deadline, over the fake transport.

The deadline runs on the event loop's own time, which no fake replaces, so
a test of it scripts a stall or a trickle that never ends and asserts the
typed error, never an elapsed time. A backoff counts its own length against
the deadline, and so does the close of an exchange that is not final. The
waits for the host lock, a rate slot, or a pause do not count at all. Those
run on the fake clock, whose waits take no time of the event loop's, so a
test of them shows that a wait far longer than the deadline in virtual
time leaves the call alive.
"""

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

import anyio
import pytest
from exact_errors import raises_exactly

from fakes.clock import START_WALL
from fault.harness import (
    GROUP,
    HANG_GUARD,
    Rig,
    Spec,
    Steady,
    expect,
    fetch,
    get,
    open_fake,
    run_scenario,
    table,
)
from fault.scenarios import (
    Origin,
    OriginUrl,
    Reply,
    Route,
    Scenario,
    Stall,
    Step,
    Trickle,
    redirect,
)
from provsnap._net.errors import DeadlineExceededError
from provsnap._net.events import AttemptEvent, HopEvent
from provsnap._net.policy import Numbers
from provsnap._net.retry import REDIRECT_STATUSES
from provsnap._ports import Request, Response, Transport

pytestmark = pytest.mark.anyio

SHORT = 0.05
"""A deadline, in seconds, that a stall passes at once."""

TRICKLE = 1.0
"""A deadline, in seconds, within which a trickle's head surely comes."""


def _scenario(*steps: Step) -> Scenario:
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", "/x", steps),)
    )


def _passed(url: str, deadline: float) -> str:
    return (
        f'the request to "{url}" did not end within its deadline of {deadline:g} s'
        " from its admission"
    )


@pytest.mark.parametrize("from_policy", [False, True])
async def test_a_stall_ends_at_the_deadline(*, from_policy: bool) -> None:
    """The request's own deadline, or else the policy's for an API request."""
    rig = Rig()
    numbers = Numbers(api_deadline=SHORT) if from_policy else Numbers()
    async with (
        open_fake(
            _scenario(Stall()),
            policies=table(Spec(("main",), numbers=numbers)),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        request = get(url, deadline=None if from_policy else SHORT)

        async def work() -> None:
            with anyio.fail_after(HANG_GUARD):
                error = await expect(
                    DeadlineExceededError,
                    _passed(url, SHORT),
                    lambda: fetch(client, request),
                )
            assert error.attempts_used == 1

        await run_scenario(rig.clock, work)
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (None, "net.deadline_exceeded")
    assert len(wire.peer.arrivals) == 1


async def test_a_body_that_trickles_without_end_ends_at_the_deadline() -> None:
    """The deadline runs through the body that the caller reads."""
    rig = Rig()
    scenario = _scenario(Trickle(interval=0.005))
    async with (
        open_fake(scenario, policies=table(Spec(("main",))), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        received = bytearray()

        async def work() -> None:
            with (
                anyio.fail_after(HANG_GUARD),
                raises_exactly(DeadlineExceededError, _passed(url, TRICKLE)),
            ):
                async with client.send(get(url, deadline=TRICKLE)) as response:
                    async for piece in response.body:
                        received.extend(piece)

        await run_scenario(rig.clock, work)
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (200, "net.deadline_exceeded")
    assert attempt.body_bytes == len(received) > 0


async def test_a_backoff_longer_than_what_is_left_fails_at_once() -> None:
    """The first backoff fits and is counted; the second would not fit."""
    rig = Rig(source=Steady(1.0))
    # The first exchange may take up to nine tenths of a second of the event
    # loop's time and the first backoff still fits; the second never does.
    deadline = 1.9
    numbers = Numbers()
    assert numbers.backoff_base < deadline < 2 * numbers.backoff_base
    async with (
        open_fake(
            _scenario(Reply(500), Reply(500), Reply(200)),
            policies=table(Spec(("main",))),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")

        async def work() -> None:
            error = await expect(
                DeadlineExceededError,
                f'the request to "{url}" would pass its deadline of {deadline:g} s'
                " from its admission in the backoff before its next attempt",
                lambda: fetch(client, get(url, deadline=deadline)),
            )
            assert error.attempts_used == 2

        await run_scenario(rig.clock, work)
    assert [arrival.time for arrival in wire.peer.arrivals] == [
        0.0,
        numbers.backoff_base,
    ]


async def test_a_pause_does_not_count_toward_the_deadline() -> None:
    """A pause of ten virtual seconds leaves a deadline of one untouched."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(Reply(503), Reply(200)),
            policies=table(Spec(("main",))),
            clock=rig.clock,
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            read = await fetch(client, get(wire.url("main", "/x"), deadline=1.0))
            assert (read.status, read.attempts) == (200, 2)

        await run_scenario(rig.clock, work)
    assert [arrival.time for arrival in wire.peer.arrivals] == [
        0.0,
        Numbers().pause_after_503,
    ]


async def test_a_wait_for_a_rate_slot_or_the_lock_does_not_count() -> None:
    """Five virtual seconds of each, against a deadline of one."""
    rig = Rig()
    rig.stored.update(GROUP, lambda _: START_WALL + timedelta(seconds=5))
    async with (
        open_fake(
            _scenario(Reply(200)), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def holder() -> None:
            with rig.stored.hold(GROUP):
                await rig.clock.wait_until(5.0)

        async def sender() -> None:
            await fetch(client, get(wire.url("main", "/x"), deadline=1.0))

        await run_scenario(rig.clock, holder, sender)
    (arrival,) = wire.peer.arrivals
    assert arrival.time >= 5.0


async def test_a_repeat_has_a_deadline_of_its_own() -> None:
    """A backoff before the admission of a repeat does not count toward it."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(Reply(200)), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            request = get(wire.url("main", "/x"), attempts_left=4, deadline=0.4)
            assert (await fetch(client, request)).status == 200

        await run_scenario(rig.clock, work)
    (arrival,) = wire.peer.arrivals
    assert arrival.time == 0.5 * Numbers().backoff_base


class SlowClose:
    """A transport whose close of a redirect never ends, as a stalled server's."""

    def __init__(self, inner: Transport) -> None:
        """Wrap a transport.

        Args:
            inner: The transport.
        """
        self._inner = inner

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send through the wrapped transport.

        Args:
            request: The request.

        Returns:
            The wrapped transport's context, whose close of a redirect stalls.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as response:
            try:
                yield response
            finally:
                if response.status in REDIRECT_STATUSES:
                    await anyio.sleep_forever()


async def test_the_close_of_an_exchange_that_is_not_final_counts() -> None:
    """A redirect whose close takes the whole deadline is not followed.

    The close is cut off at the policy's cleanup time, longer than the
    deadline, so nothing of the deadline is left for the hop.
    """
    rig = Rig()
    deadline = 0.25
    numbers = Numbers(close_grace=2 * deadline)
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/x", (redirect(302, OriginUrl("main", "/y")),)),
            Route("main", "GET", "/y", (Reply(200),)),
        ),
    )
    async with open_fake(
        scenario, policies=table(Spec(("main",), numbers=numbers)), clock=rig.clock
    ) as wire:
        url = wire.url("main", "/x")
        async with rig.client(wire, transport=SlowClose(wire.transport)) as client:

            async def work() -> None:
                with anyio.fail_after(HANG_GUARD):
                    error = await expect(
                        DeadlineExceededError,
                        _passed(url, deadline),
                        lambda: fetch(client, get(url, deadline=deadline)),
                    )
                assert error.attempts_used == 1

            await run_scenario(rig.clock, work)
    assert [arrival.target for arrival in wire.peer.arrivals] == ["/x"]
    assert rig.sink.of_kind(HopEvent) == ()

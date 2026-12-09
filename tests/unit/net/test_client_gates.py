# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The polite client's gates, in their order, over the fake transport.

Every request passes the URL rules, the rule for hosts that serve named
files only, the count against its host's ceiling, a concurrency slot of its
limit group, and a rate slot, in that order, before it is sent. Most tests
run on the fake clock, whose time moves only when every participant waits
on it. A test of the concurrency slot cannot, since a request that waits
for a slot waits on another request and not on the clock. So it runs on a
clock whose waits end at once instead. Its verdict rests on what the
transport saw open at once. Some tests hold an admission's worker thread
at a fixed point: for an admission that comes back late, and for a call
canceled meanwhile. Each so fixes one interleaving that the event loop is
free to choose on its own.
"""

import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timedelta
from typing import override

import anyio
import anyio.lowlevel
import pytest
from anyio import to_thread
from exact_errors import raises_exactly, untyped

from fakes.clock import START_WALL
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fault.harness import (
    GROUP,
    HANG_GUARD,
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
from fault.scenarios import Origin, Reply, Route, Scenario, Stall
from provsnap._core.errors import InternalError
from provsnap._net.client import PoliteClient
from provsnap._net.errors import (
    CeilingExceededError,
    CircuitOpenError,
    ListingRefusedError,
    UrlNotAllowedError,
)
from provsnap._net.events import (
    AttemptEvent,
    ClosedEvent,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
    WaitEvent,
    WaitReason,
)
from provsnap._net.limiter import Politeness
from provsnap._net.policy import HostKind, Numbers
from provsnap._ports import Credential, Request, Response, ResponseClass, Transport

pytestmark = pytest.mark.anyio

SECOND = timedelta(seconds=1)


def _scenario(*routes: Route) -> Scenario:
    return Scenario(origins=(Origin("main"), Origin("other")), routes=routes)


def _get(path: str, *steps: Reply | Stall) -> Route:
    return Route("main", "GET", path, steps or (Reply(200),))


class JumpClock:
    """A `Clock` whose every wait ends at once, moving its time to the wait's end."""

    def __init__(self) -> None:
        """Start at zero, at the fake clock's starting wall time."""
        self._now = 0.0

    def monotonic(self) -> float:
        """Return the time.

        Returns:
            The time, in seconds.
        """
        return self._now

    def wall(self) -> datetime:
        """Return the wall-clock time.

        Returns:
            The starting wall time plus the time.
        """
        return START_WALL + timedelta(seconds=self._now)

    async def wait_until(self, when: float) -> None:
        """Move the time to `when`, if it is later, at a checkpoint.

        Args:
            when: The time.
        """
        self._now = max(self._now, when)
        await anyio.lowlevel.checkpoint()


class StuckClock(JumpClock):
    """A `Clock` whose waits never end, so a test can cancel a waiting request."""

    @override
    async def wait_until(self, when: float) -> None:
        """Wait for ever.

        Args:
            when: The time, which never comes.
        """
        del when
        await anyio.sleep_forever()


class Counting:
    """A transport that counts the exchanges it holds open at once."""

    def __init__(self, inner: Transport) -> None:
        """Wrap a transport.

        Args:
            inner: The transport.
        """
        self._inner = inner
        self.open = 0
        self.most = 0

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send through the wrapped transport, counting the open exchange.

        Args:
            request: The request.

        Returns:
            The wrapped transport's context.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        async with self._inner.send(request) as response:
            self.open += 1
            self.most = max(self.most, self.open)
            try:
                yield response
            finally:
                self.open -= 1


class Exclusive:
    """Stored times whose lock shuts out a second update of a group at once.

    A host-lock file does this between threads of one process too, since
    each update opens the file anew. Each update holds the lock for a moment,
    so that two updates that the client let run at once would overlap.
    """

    def __init__(self) -> None:
        """Start with no update running."""
        self._inner = InMemoryStoredTime()
        self._guard = threading.Lock()
        self._busy: set[str] = set()
        self.refused = 0

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Update a group's time, unless another update of it is running.

        Args:
            group: The group's name.
            change: The change.

        Returns:
            Whether the change ran.
        """
        with self._guard:
            if group in self._busy:
                self.refused += 1
                return False
            self._busy.add(group)
        try:
            time.sleep(0.002)
            return self._inner.update(group, change)
        finally:
            with self._guard:
                self._busy.discard(group)


class Signaling(ListSink):
    """A list sink that also signals when a wait for a rate slot begins."""

    def __init__(self) -> None:
        """Start with no events and no signal."""
        super().__init__()
        self.waiting = anyio.Event()

    @override
    def __call__(self, event: NetEvent) -> None:
        """Keep the event, and signal a wait for a rate slot.

        Args:
            event: The event.
        """
        super().__call__(event)
        if isinstance(event, WaitEvent) and event.reason is WaitReason.RATE:
            self.waiting.set()


# Gate 1: the URL rules, against the origins the client is bound to.


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (
            lambda wire: wire.url("other", "/x"),
            "its origin is not one that this client may reach",
        ),
        (
            lambda wire: wire.url("main", "/x").replace("https:", "http:", 1),
            "its scheme is not https",
        ),
        (
            lambda _wire: "https://evil.example/x",
            "its origin is not one that this client may reach",
        ),
    ],
)
async def test_a_url_that_breaks_the_rules_is_refused_before_any_other_gate(
    make: Callable[[Wire], str], reason: str
) -> None:
    """Nothing is counted, waited for, or sent, and only open and close are recorded."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire, origins=("main",)) as client,
    ):
        url = make(wire)
        with raises_exactly(
            UrlNotAllowedError, f'the URL "{url}" is not allowed: {reason}'
        ):
            await fetch(client, get(url))
        assert client.counted(wire.origins["main"]) == 0
    assert wire.peer.arrivals == ()
    assert [type(event) for event in rig.sink.events] == [OpenedEvent, ClosedEvent]


async def test_user_info_is_refused_and_not_shown() -> None:
    """The error shows the URL without the user-info."""
    rig = Rig()
    async with (
        open_fake(_scenario(), policies=table(), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x")
        secret = url.replace("https://", "https://user:canary@", 1)
        with raises_exactly(
            UrlNotAllowedError, f'the URL "{url}" is not allowed: it holds user-info'
        ):
            await fetch(client, get(secret))
    assert wire.peer.arrivals == ()


async def test_a_credential_for_another_origin_is_refused_before_it_is_sent() -> None:
    """The client never hands the transport a credential for another origin."""
    rig = Rig()
    async with (
        open_fake(_scenario(), policies=table(), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        url = wire.url("main", "/x?key=canary")
        credential = Credential(wire.origins["other"], "X-Api-Key", "canary")
        message = (
            f"the credential for {wire.origins['other']} may not be sent to"
            f' "{wire.url("main", "/x?key=REDACTED")}"'
        )
        with raises_exactly(UrlNotAllowedError, message):
            await fetch(client, get(url, credential=credential))
        assert client.counted(wire.origins["main"]) == 0
    assert wire.peer.arrivals == ()


# Gate 2: hosts that serve named files only.


@pytest.mark.parametrize("path", ["/pub/", "/pub/.", "/pub/%2E", "/"])
async def test_a_host_of_named_files_is_never_asked_for_a_directory(path: str) -> None:
    """The URL as parsed names a directory, so it is refused before it is counted."""
    rig = Rig()
    spec = Spec(("main",), kind=HostKind.FILE, named_files_only=True)
    async with (
        open_fake(_scenario(), policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        shown = wire.url("main", "/pub/" if path != "/" else "/")
        request = get(
            wire.url("main", path), response_class=ResponseClass.FILE, deadline=60.0
        )
        with raises_exactly(
            ListingRefusedError,
            f'the URL "{shown}" names a directory, and its host serves named files'
            " only",
        ):
            await fetch(client, request)
        assert client.counted(wire.origins["main"]) == 0
    assert wire.peer.arrivals == ()


async def test_a_named_file_of_such_a_host_is_sent() -> None:
    """The rule refuses directories only."""
    rig = Rig()
    spec = Spec(("main",), kind=HostKind.FILE, named_files_only=True)
    scenario = _scenario(_get("/pub/a.gz", Reply(200, body=b"gz")))
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        request = get(
            wire.url("main", "/pub/a.gz"),
            response_class=ResponseClass.FILE,
            deadline=60.0,
        )

        async def work() -> None:
            assert (await fetch(client, request)).body == b"gz"

        await run_scenario(rig.clock, work)


# Gate 3: the count against the host's ceiling.


def _ceiling(url: str, ceiling: int, origin: object) -> str:
    return (
        f'the request to "{url}" was not sent: it would pass the ceiling of'
        f" {ceiling} requests to {origin}"
    )


async def test_the_request_that_would_pass_the_ceiling_is_not_sent() -> None:
    """With a ceiling of two, the third request fails and the host sees two."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire, ceilings={"main": 2}) as client,
    ):
        url = wire.url("main", "/x")
        origin = wire.origins["main"]

        async def work() -> None:
            for _ in range(2):
                await fetch(client, get(url))
            error = await expect(
                CeilingExceededError,
                _ceiling(url, 2, origin),
                lambda: fetch(client, get(url)),
            )
            assert (error.url, error.attempts_used) == (url, 0)

        await run_scenario(rig.clock, work)
        assert client.counted(origin) == 2
    assert len(wire.peer.arrivals) == 2


async def test_a_ceiling_of_none_sends_nothing() -> None:
    """A ceiling of zero refuses the first request."""
    rig = Rig()
    async with (
        open_fake(_scenario(), policies=table(), clock=rig.clock) as wire,
        rig.client(wire, ceilings={"main": 0}) as client,
    ):
        url = wire.url("main", "/x")
        with raises_exactly(
            CeilingExceededError, _ceiling(url, 0, wire.origins["main"])
        ):
            await fetch(client, get(url))
    assert wire.peer.arrivals == ()


async def test_requests_that_wait_at_once_reserve_their_count_at_the_gate() -> None:
    """Of four requests that would all wait for a slot, two pass a ceiling of two.

    The other two fail at once, before they wait, and the two that passed
    are sent when their slots come.
    """
    rig = Rig()
    rig.stored.update(GROUP, lambda _: START_WALL + SECOND)
    outcomes: list[tuple[int, float]] = []
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire, ceilings={"main": 2}) as client,
    ):
        url = wire.url("main", "/x")

        def worker(index: int, *, sent: bool) -> Callable[[], Awaitable[None]]:
            async def work() -> None:
                if sent:
                    await fetch(client, get(url))
                else:
                    await expect(
                        CeilingExceededError,
                        _ceiling(url, 2, wire.origins["main"]),
                        lambda: fetch(client, get(url)),
                    )
                outcomes.append((index, rig.clock.monotonic()))

            return work

        await run_scenario(
            rig.clock, *(worker(index, sent=index < 2) for index in range(4))
        )
    interval = 1 / 4.0
    assert sorted(outcomes) == [(0, 1.0), (1, 1.0 + interval), (2, 0.0), (3, 0.0)]
    assert [arrival.time for arrival in wire.peer.arrivals] == [1.0, 1.0 + interval]


async def test_a_request_the_breaker_refuses_gives_its_count_back() -> None:
    """A request that was waiting when the breaker opened is never sent."""
    rig = Rig()
    numbers = Numbers(breaker_threshold=1)
    scenario = _scenario(_get("/a", Reply(503)), _get("/b"))
    async with (
        open_fake(
            scenario, policies=table(Spec(("main",), numbers=numbers)), clock=rig.clock
        ) as wire,
        rig.client(wire, ceilings={"main": 5}) as client,
    ):
        opener, waiting = wire.url("main", "/a"), wire.url("main", "/b")

        async def first() -> None:
            await expect(
                CircuitOpenError,
                f'the request to "{opener}" was answered with status 503, which'
                f" opened the circuit breaker of the limit group {GROUP} after 1"
                " consecutive failed attempts",
                lambda: fetch(client, get(opener)),
            )

        async def second() -> None:
            error = await expect(
                CircuitOpenError,
                f'the request to "{waiting}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after 1 consecutive failed attempts,"
                " the last of which was answered with status 503",
                lambda: fetch(client, get(waiting)),
            )
            assert (error.attempts_used, error.opened_by) == (0, None)

        await run_scenario(rig.clock, first, second)
        assert client.counted(wire.origins["main"]) == 1
    assert [arrival.target for arrival in wire.peer.arrivals] == ["/a"]


async def test_a_request_canceled_before_it_is_sent_gives_its_count_back() -> None:
    """Canceled while it waits for its rate slot, it no longer counts."""
    sink = Signaling()
    rig = Rig(sink=sink)
    rig.stored.update(GROUP, lambda _: START_WALL + SECOND)
    clock = StuckClock()
    async with (
        open_fake(_scenario(), policies=table(Spec(("main",))), clock=clock) as wire,
        rig.client(wire, clock=clock) as client,
    ):
        origin = wire.origins["main"]
        with anyio.fail_after(HANG_GUARD):
            async with anyio.create_task_group() as group:

                async def send() -> None:
                    await fetch(client, get(wire.url("main", "/x")))

                group.start_soon(send)
                await sink.waiting.wait()
                assert client.counted(origin) == 1
                group.cancel_scope.cancel()
        assert client.counted(origin) == 0
    assert wire.peer.arrivals == ()


# Gate 4: one concurrency slot of the group, for the whole call.


async def test_the_ceiling_is_checked_before_a_slot_is_waited_for() -> None:
    """A request past the ceiling fails at once while another holds the one slot."""
    rig = Rig()
    clock = JumpClock()
    spec = Spec(("main",), connections=1)
    async with (
        open_fake(_scenario(_get("/x")), policies=table(spec), clock=clock) as wire,
        rig.client(wire, ceilings={"main": 1}, clock=clock) as client,
    ):
        url = wire.url("main", "/x")
        with anyio.fail_after(HANG_GUARD):
            async with client.send(get(url)):
                with raises_exactly(
                    CeilingExceededError, _ceiling(url, 1, wire.origins["main"])
                ):
                    await fetch(client, get(url))
    assert len(wire.peer.arrivals) == 1


async def test_a_call_holds_one_slot_until_its_response_is_closed() -> None:
    """With one connection, a second call is not sent while the first is open."""
    rig = Rig()
    clock = JumpClock()
    spec = Spec(("main",), connections=1)
    async with open_fake(
        _scenario(_get("/x")), policies=table(spec), clock=clock
    ) as wire:
        counting = Counting(wire.transport)
        async with rig.client(wire, transport=counting, clock=clock) as client:
            origin = wire.origins["main"]
            url = wire.url("main", "/x")
            with anyio.fail_after(HANG_GUARD):
                async with anyio.create_task_group() as group, client.send(get(url)):

                    async def second() -> None:
                        await fetch(client, get(url))

                    group.start_soon(second)
                    # The second call has passed the ceiling's gate, which
                    # comes just before the slot's.
                    while client.counted(origin) < 2:
                        await anyio.lowlevel.checkpoint()
                    for _ in range(10):
                        await anyio.wait_all_tasks_blocked()
                    assert len(wire.peer.arrivals) == 1
    assert len(wire.peer.arrivals) == 2
    assert counting.most == 1


# Gate 5: the rate slot, the last gate before the send.


async def test_a_request_is_sent_at_the_time_of_its_admission() -> None:
    """The second request waits one interval, and each arrives as it is admitted."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            for _ in range(2):
                await fetch(client, get(wire.url("main", "/x")))

        await run_scenario(rig.clock, work)
    interval = 1 / 4.0
    assert [arrival.time for arrival in wire.peer.arrivals] == [0.0, interval]
    attempts = rig.sink.of_kind(AttemptEvent)
    assert [event.monotonic for event in attempts] == [0.0, interval]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.monotonic, wait.seconds, wait.group) == (
        WaitReason.RATE,
        0.0,
        interval,
        GROUP,
    )


async def test_a_lock_held_elsewhere_is_tried_again_and_its_wait_recorded_once() -> (
    None
):
    """The client tries every `lock_retry` until the lock is free, then is admitted."""
    rig = Rig()
    retry = Numbers().lock_retry
    held_for = 2.5 * retry
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def holder() -> None:
            with rig.stored.hold(GROUP):
                await rig.clock.wait_until(held_for)

        async def sender() -> None:
            await fetch(client, get(wire.url("main", "/x")))

        await run_scenario(rig.clock, holder, sender)
    tried = retry + retry + retry
    assert [arrival.time for arrival in wire.peer.arrivals] == [tried]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.monotonic, wait.seconds, wait.group) == (
        WaitReason.HOST_LOCK,
        0.0,
        tried,
        GROUP,
    )


async def test_the_client_lets_one_of_its_own_updates_of_a_group_run_at_a_time() -> (
    None
):
    """Its requests never find the lock held by one another."""
    rig = Rig()
    clock = JumpClock()
    stored = Exclusive()
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=clock
        ) as wire,
        rig.client(wire, clock=clock, stored=stored) as client,
    ):
        with anyio.fail_after(HANG_GUARD):
            async with anyio.create_task_group() as group:
                for _ in range(4):

                    async def work() -> None:
                        for _ in range(3):
                            await fetch(client, get(wire.url("main", "/x")))

                    group.start_soon(work)
    assert len(wire.peer.arrivals) == 12
    assert stored.refused == 0
    assert not [
        event
        for event in rig.sink.of_kind(WaitEvent)
        if event.reason is WaitReason.HOST_LOCK
    ]


class Holding:
    """Stored times that hold one admission, once decided, in its worker thread.

    Each update that moves a group's stored time is an admission that was
    just decided, and the one numbered `which` is held. Its thread signals
    `decided`, then waits for `release` before it hands the decision back.
    So a test can run other code on the event loop between the decision and
    its hand-back, as the event loop is free to do on its own.
    """

    def __init__(self, which: int) -> None:
        """Hold nothing yet.

        Args:
            which: The number of the admission to hold, from 1.
        """
        self._inner = InMemoryStoredTime()
        self._guard = threading.Lock()
        self._which = which
        self.admissions = 0
        self.decided = threading.Event()
        self.release = threading.Event()

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Update a group's time, holding the chosen admission once it is decided.

        Args:
            group: The group's name.
            change: The change.

        Returns:
            Whether the change ran.
        """
        moved: list[bool] = []

        def watched(current: datetime | None) -> datetime | None:
            new = change(current)
            moved.append(new != current)
            return new

        done = self._inner.update(group, watched)
        if done and moved[0]:
            with self._guard:
                self.admissions += 1
                held = self.admissions == self._which
            if held:
                self.decided.set()
                self.release.wait(HANG_GUARD)
        return done


class HeldBack:
    """A transport that holds one target's exchanges until an event is set."""

    def __init__(self, inner: Transport, target: str, event: threading.Event) -> None:
        """Wrap a transport.

        Args:
            inner: The transport.
            target: The end of the URLs whose exchanges wait.
            event: What they wait for.
        """
        self._inner = inner
        self._target = target
        self._event = event

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send through the wrapped transport, once the event is set.

        Args:
            request: The request.

        Returns:
            The wrapped transport's context.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        if request.url.endswith(self._target):
            await to_thread.run_sync(lambda: self._event.wait(HANG_GUARD))
        async with self._inner.send(request) as response:
            yield response


class Refusing:
    """Stored times that refuse every update after the first until set free.

    The first update is the request's admission; the next, the write of the
    pause that its response drew, finds the lock held as if by another run.
    """

    def __init__(self) -> None:
        """Refuse nothing yet."""
        self._inner = InMemoryStoredTime()
        self._updates = 0
        self.free = False

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Update a group's time, unless the lock is held elsewhere.

        Args:
            group: The group's name.
            change: The change.

        Returns:
            Whether the change ran.
        """
        self._updates += 1
        if self._updates > 1 and not self.free:
            return False
        return self._inner.update(group, change)

    def read(self, group: str) -> datetime | None:
        """Return a group's stored time.

        Args:
            group: The group's name.

        Returns:
            The time, or `None`.
        """
        return self._inner.read(group)


class GateClock(JumpClock):
    """A clock whose waits end only once the test lets them, then at their end."""

    def __init__(self) -> None:
        """Start at zero, with no wait begun and none let through."""
        super().__init__()
        self.waiting = anyio.Event()
        self.tick = anyio.Event()

    @override
    async def wait_until(self, when: float) -> None:
        """Signal the wait, and end it once the test lets it.

        Args:
            when: The time to move to.
        """
        self.waiting.set()
        await self.tick.wait()
        await super().wait_until(when)


async def _until(condition: Callable[[], bool]) -> None:
    # Waits for a condition that another task or thread brings about; the
    # verdict never rests on how long that took.
    with anyio.fail_after(HANG_GUARD):
        while not condition():  # noqa: ASYNC110 - a worker thread changes it, and no anyio event reaches it
            await anyio.sleep(0.001)


# An admission decided in a worker thread, and handed back later.


@pytest.mark.parametrize("threshold", [1, Numbers().breaker_threshold])
async def test_an_admission_handed_back_after_a_change_is_asked_for_again(
    threshold: int,
) -> None:
    """A response handled while it came back from its thread binds it.

    The request for `/a` is admitted while the 503 for `/b` is on its way;
    the decision is held in its thread until the 503 has paused the group,
    or at a threshold of one opened its breaker. Then the request for `/a`
    is not sent in the pause, or not at all.
    """
    rig = Rig()
    clock = JumpClock()
    stored = Holding(2)
    scenario = _scenario(_get("/b", Reply(503), Reply(200)), _get("/a"))
    spec = Spec(("main",), numbers=Numbers(breaker_threshold=threshold))
    async with open_fake(scenario, policies=table(spec), clock=clock) as wire:
        held = HeldBack(wire.transport, "/b", stored.decided)
        client = rig.client(wire, transport=held, clock=clock, stored=stored)
        state = rig.politeness.group(wire.policies.group_for(wire.origins["main"]))
        a, b = wire.url("main", "/a"), wire.url("main", "/b")
        opened = threshold == 1

        async def first() -> None:
            if not opened:
                assert (await fetch(client, get(b))).status == 200
                return
            await expect(
                CircuitOpenError,
                f'the request to "{b}" was answered with status 503, which opened'
                f" the circuit breaker of the limit group {GROUP} after 1"
                " consecutive failed attempts",
                lambda: fetch(client, get(b)),
            )

        async def second() -> None:
            if not opened:
                assert (await fetch(client, get(a))).status == 200
                return
            error = await expect(
                CircuitOpenError,
                f'the request to "{a}" was not sent: the circuit breaker of the'
                f" limit group {GROUP} opened after 1 consecutive failed attempts,"
                " the last of which was answered with status 503",
                lambda: fetch(client, get(a)),
            )
            assert error.attempts_used == 0

        async with client:
            with anyio.fail_after(HANG_GUARD):
                async with anyio.create_task_group() as group:
                    group.start_soon(first)
                    await _until(lambda: stored.admissions >= 1)
                    group.start_soon(second)
                    await _until(lambda: state.changes > 0)
                    stored.release.set()
            assert client.counted(wire.origins["main"]) == len(wire.peer.arrivals)
    if opened:
        assert [arrival.target for arrival in wire.peer.arrivals] == ["/b"]
        return
    (pause,) = [
        event for event in rig.sink.of_kind(ThrottleEvent) if event.pause is not None
    ]
    assert pause.pause is not None
    end = pause.monotonic + pause.pause
    admitted = [
        event.monotonic
        for event in rig.sink.of_kind(AttemptEvent)
        if event.target == "/a"
    ]
    assert len(admitted) == 1
    assert admitted[0] >= end


async def test_a_request_canceled_as_its_admission_comes_back_is_not_sent() -> None:
    """It gives its count back and records no attempt, since nothing was sent."""
    rig = Rig()
    clock = JumpClock()
    stored = Holding(1)
    async with open_fake(
        _scenario(_get("/x")), policies=table(Spec(("main",))), clock=clock
    ) as wire:
        async with rig.client(wire, clock=clock, stored=stored) as client:
            with anyio.fail_after(HANG_GUARD):
                async with anyio.create_task_group() as group:

                    async def send() -> None:
                        await fetch(client, get(wire.url("main", "/x")))

                    group.start_soon(send)
                    await to_thread.run_sync(lambda: stored.decided.wait(HANG_GUARD))
                    group.cancel_scope.cancel()
                    stored.release.set()
            assert client.counted(wire.origins["main"]) == 0
        assert (wire.peer.arrivals, wire.peer.connections) == ((), ())
    assert rig.sink.of_kind(AttemptEvent) == ()


async def test_a_pause_reaches_the_stored_time_though_its_call_is_canceled() -> None:
    """The write waits out a lock held elsewhere, shielded from the cancellation.

    So every other run of the user waits out the pause, though the call that
    drew it ended.
    """
    rig = Rig()
    clock = GateClock()
    stored = Refusing()
    async with (
        open_fake(
            _scenario(_get("/x", Reply(503))),
            policies=table(Spec(("main",))),
            clock=clock,
        ) as wire,
        rig.client(wire, clock=clock, stored=stored) as client,
    ):
        with anyio.fail_after(HANG_GUARD):
            async with anyio.create_task_group() as group:

                async def send() -> None:
                    await fetch(client, get(wire.url("main", "/x")))

                group.start_soon(send)
                # The write of the pause found the lock held, and waits to
                # try it again.
                await clock.waiting.wait()
                group.cancel_scope.cancel()
                stored.free = True
                clock.tick.set()
    pause = timedelta(seconds=Numbers().pause_after_503)
    assert stored.read(GROUP) == START_WALL + pause
    assert len(wire.peer.arrivals) == 1


# Misuse.


async def test_a_file_request_must_state_its_deadline() -> None:
    """No policy gives a download a deadline, so its caller must."""
    rig = Rig()
    async with (
        open_fake(_scenario(), policies=table(), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        request = get(wire.url("main", "/x"), response_class=ResponseClass.FILE)
        with raises_exactly(
            InternalError,
            "a file request states its own deadline, since no policy gives one",
        ):
            await fetch(client, request)
    assert wire.peer.arrivals == ()


async def test_a_client_sends_only_while_it_is_open() -> None:
    """Before it opens and after it closes, a send is misuse."""
    rig = Rig()
    message = "a polite client sends only while it is open, inside its context"
    async with open_fake(_scenario(), policies=table(), clock=rig.clock) as wire:
        client = rig.client(wire)
        request = get(wire.url("main", "/x"))
        with raises_exactly(InternalError, message):
            await fetch(client, request)
        async with client:
            pass
        with raises_exactly(InternalError, message):
            await fetch(client, request)
        with raises_exactly(InternalError, "a polite client is opened once"):
            async with client:
                pass
    assert wire.peer.arrivals == ()


async def test_counts_are_kept_for_the_client_s_own_origins() -> None:
    """Asking for the count of another origin is misuse."""
    rig = Rig()
    async with open_fake(_scenario(), policies=table(), clock=rig.clock) as wire:
        client = rig.client(wire, origins=("main",))
        with raises_exactly(
            InternalError, f"the polite client is not bound to {wire.origins['other']}"
        ):
            client.counted(wire.origins["other"])


@pytest.mark.parametrize(
    "ceilings",
    [{"other": 1}, {"main": -1}, {"main": untyped(1.5)}, {"main": untyped(value=True)}],
)
async def test_a_ceiling_is_a_count_for_a_bound_origin(
    ceilings: dict[str, int],
) -> None:
    """A ceiling for an origin outside the binding, or not a count, is misuse."""
    rig = Rig()
    async with open_fake(_scenario(), policies=table(), clock=rig.clock) as wire:
        with raises_exactly(
            InternalError,
            "a ceiling is a count, zero or more, of the requests to an origin that"
            " the client is bound to",
        ):
            rig.client(wire, origins=("main",), ceilings=ceilings)


async def test_a_client_is_bound_to_url_origins() -> None:
    """Something that is not a `UrlOrigin` is misuse; empty origins are allowed."""
    rig = Rig()
    async with open_fake(_scenario(), policies=table(), clock=rig.clock) as wire:
        empty = PoliteClient(
            wire.transport,
            origins=(),
            policies=wire.policies,
            politeness=Politeness(),
            stored=rig.stored,
            clock=rig.clock,
            source=rig.source,
            sink=rig.sink,
            info=wire.info,
        )
        assert empty.origins == frozenset()
        with raises_exactly(InternalError, "a polite client's origins are UrlOrigin"):
            PoliteClient(
                wire.transport,
                origins=untyped([str(wire.origins["main"])]),
                policies=wire.policies,
                politeness=Politeness(),
                stored=rig.stored,
                clock=rig.clock,
                source=rig.source,
                sink=rig.sink,
                info=wire.info,
            )


async def test_a_request_canceled_while_its_response_is_open_is_recorded() -> None:
    """The exchange was sent, so it keeps its count and its event."""
    rig = Rig()
    async with (
        open_fake(
            _scenario(_get("/x")), policies=table(Spec(("main",))), clock=rig.clock
        ) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            with anyio.CancelScope() as scope:
                async with client.send(get(wire.url("main", "/x"))):
                    scope.cancel()
                    await anyio.lowlevel.checkpoint()

        await run_scenario(rig.clock, work)
        assert client.counted(wire.origins["main"]) == 1
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error, attempt.body_bytes) == (200, None, 0)

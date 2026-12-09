# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fault tests' harness: virtual time, checks on logs, and shared parts.

The virtual-time rule is the fake clock's own (`fakes.clock`). The clock
moves, to the earliest pending wait, only when every participant waits on it
or has finished. So time stands still from a request's admission until its
response has been handled and its task waits on the clock again. The harness
makes each worker of a scenario a participant and runs the scenario to its
end, and then fails on any misuse that the clock recorded and on any wait
that was left pending. It needs nothing from the product: no count of
admissions, which would hang on a request that fails before the server reads
it.

A scenario uses no more workers than its limit group has connections, so a
worker waits on nothing but the clock and the server; `run_pool` checks that
against the group's policy.

Also here:

- `eventually`, which waits for a condition on a log without making the
  verdict depend on how long it took;
- `most_in_window`, the count that the politeness checks read off the
  events and off the server's log: the most requests in any half-open
  window of a given width, optionally only among the windows that lie wholly
  inside a stretch;
- `policy_table`, the policies that a fault test passes for the server's
  origins, whose numbers it can shorten;
- `Peer`, the log that a test reads arrivals and connections from, whether
  the server's or the fake transport's, and the fixtures' factory types;
- `Exchange`, what the contract suite opens for each implementation of the
  `Transport` port, through an `OpenTransport`.

The rest is what several test modules build on, kept here so that no test
module imports another.

The polite client's rig comes first. `TRANSPORTS` lists each implementation
that the client's fault tests run over, by name: a function of the session's
certificates that returns an `OpenWire`. Given a scenario, the policies of
its origins, and the test's fake clock, that opens a transport and yields a
`Wire`: the transport, what it reports of itself, the log of the other end,
and the scenario's origins and policies. The other end's log is stamped with
the fake clock, so an arrival's time is the virtual time of its admission.
Two are listed: the in-memory fake, and the real transport on a fault server
that runs the scenario, whose log is then the independent witness. Each
fault module of the client declares the fixture that gives its tests the
list, `open_wire`, with `wire_fixture`. The unit tests of the client open
the fake alone, with `open_fake`. `Rig` holds the parts of a run that a
client shares with the test: the fake clock, the stored times, the process's
politeness state, the event sink, and the random source. `table` builds the
policies of a scenario's origins from one `Spec` for each listed group, with
numbers that a test can shorten.

`surviving_threads` lists the threads that a test left running, but trio's
idle cached workers, which trio keeps for its next call. `let_workers_end`
first waits for anyio's worker threads, which end a moment after their event
loop. A module declares the fixture that checks both, `no_thread_outlives`,
with `thread_fixture`.

`exit_script` scripts the network edge's exit scenario from one seed: its
1,000 files, with the faults and the stretches of Yellow and Red that the
exit criterion lists, for a group with PubChem's policy on the fault
server's hosts (`pubchem_shaped`). The store's exit scenario and its process
tests fetch the same files.
"""

import bisect
import functools
import hashlib
import itertools
import os
import random
import stat
import threading
from collections import deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Protocol

import anyio
import pytest
from exact_errors import raises_exactly
from trio._core._thread_cache import THREAD_CACHE

from fakes.clock import FakeClock
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fakes.transport import DEFAULT_CONTACT, FakeTransport, fake_ports
from fault.scenarios import (
    LOCALHOST,
    DateAfter,
    Drop,
    End,
    File,
    Header,
    Origin,
    OriginUrl,
    RangeMode,
    Reply,
    Route,
    Scenario,
    Step,
    Throttle,
    html_page,
    redirect,
    retry_after,
    seeded_bytes,
    strong_etag,
    throttling,
)
from fault.server import (
    Arrival,
    Certificates,
    ChildServer,
    ConnectionRecord,
    FaultServer,
    Stamps,
)
from provsnap._core.errors import ProvsnapError
from provsnap._net.client import PoliteClient
from provsnap._net.events import TransportInfo, TrustSource
from provsnap._net.limiter import Politeness, StoredTime
from provsnap._net.policy import (
    DEFAULT,
    MIB,
    PUBCHEM,
    DefaultPolicy,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    PolicyTable,
    ResumeRule,
    ThrottleHeader,
)
from provsnap._net.retry import RandomSource
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin
from provsnap._ports import (
    Clock,
    Credential,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
    Transport,
)

HANG_GUARD = 60.0
"""The seconds after which a scenario that has not ended fails.

It only keeps a defect from hanging the suite: a scenario on virtual time
ends in a fraction of it, and no verdict rests on how long it took."""

POLL_SECONDS = 0.005
"""How often `eventually` looks at its condition again."""

API_GROUP = "fault-api"
"""The name of the group that `policy_table` puts the API origins in."""

type Work = Callable[[], Awaitable[None]]
"""A worker of a scenario: a function with no arguments."""


class Peer(Protocol):
    """What a test reads of the other end: the server's log, or the fake's."""

    @property
    def arrivals(self) -> tuple[Arrival, ...]:
        """Every request so far."""
        ...

    @property
    def connections(self) -> tuple[ConnectionRecord, ...]:
        """Every connection so far."""
        ...


@dataclass(frozen=True, slots=True)
class Exchange:
    """A transport opened for a scenario, and the log of the other end.

    Attributes:
        transport: The transport under test.
        peer: The log of what arrived: the server's, or the fake's.
        origins: Each origin of the scenario, by name.
    """

    transport: Transport
    peer: Peer
    origins: Mapping[str, UrlOrigin]

    def url(self, name: str, target: str = "/") -> str:
        """Return a URL on one of the scenario's origins.

        Args:
            name: The origin's name.
            target: The path and query.

        Returns:
            The URL.
        """
        return f"{self.origins[name]}{target}"


class OpenTransport(Protocol):
    """Opens one implementation of the `Transport` port for a scenario."""

    def __call__(
        self,
        scenario: Scenario,
        *,
        api: Collection[str] = (),
        allowed: Collection[str] | None = None,
        contact: str | None = None,
        numbers: Numbers | None = None,
    ) -> AbstractAsyncContextManager[Exchange]:
        """Open the transport, and check the other end's log when it closes.

        Args:
            scenario: What the other end answers.
            api: The names of the origins that the policy marks as API hosts;
                every other origin is a file host.
            allowed: The names of the origins the transport is built for;
                every origin of the scenario when `None`.
            contact: The contact of the identifying header; the default when
                `None`.
            numbers: The politeness numbers, such as short timeouts; the
                defaults when `None`.

        Returns:
            A context that yields the opened exchange.
        """
        ...


class StartServer(Protocol):
    """What the `fault_server` fixture gives: a function that starts a server."""

    def __call__(
        self, scenario: Scenario, *, clock: Stamps | None = None
    ) -> FaultServer:
        """Start a server in the test's process, closed and checked after it.

        Args:
            scenario: What it answers.
            clock: What stamps its log, such as the test's fake clock.

        Returns:
            The running server.
        """
        ...


class StartChildServer(Protocol):
    """What the `fault_child_server` fixture gives."""

    def __call__(self, scenario: Scenario) -> ChildServer:
        """Start a server in a child process, closed and checked after the test.

        Args:
            scenario: What it answers.

        Returns:
            The running server.
        """
        ...


async def eventually(
    predicate: Callable[[], bool], *, guard: float = HANG_GUARD
) -> None:
    """Wait until a condition holds, such as one on a server's log.

    It looks again every `POLL_SECONDS`, so it suits a condition that holds
    once some other thread has done its part, such as a server that has seen
    a connection close.

    Args:
        predicate: The condition.
        guard: The most seconds to wait, which only keeps a defect from
            hanging the suite.

    Raises:
        TimeoutError: If the condition does not hold within `guard`.
    """
    with anyio.fail_after(guard):
        while not predicate():  # noqa: ASYNC110 - the server's threads change the condition, and no anyio event reaches them
            await anyio.sleep(POLL_SECONDS)


async def run_scenario(
    clock: FakeClock, *workers: Work, guard: float = HANG_GUARD
) -> None:
    """Run a scenario's workers as the clock's participants, to the end.

    Args:
        clock: The scenario's fake clock.
        *workers: The workers.
        guard: The most seconds of the system's time that the scenario may
            take, which only keeps a defect from hanging the suite.

    Raises:
        AssertionError: If the clock recorded a misuse, such as a wait by a
            task that is not a participant, or a wait is left pending.
    """
    with anyio.fail_after(guard):
        await clock.run_participants(*workers)
    if clock.violations:
        msg = "the virtual-time rule was broken: " + "; ".join(clock.violations)
        raise AssertionError(msg)
    if clock.waiting:
        msg = f"{clock.waiting} waits on the clock were left pending"
        raise AssertionError(msg)


def pool[T](
    items: Iterable[T], handle: Callable[[T], Awaitable[None]], workers: int
) -> tuple[Work, ...]:
    """Make workers that share a list of items, each taking the next in turn.

    A worker takes its next item without waiting on another, so the workers
    wait on nothing but what `handle` waits on.

    Args:
        items: The items, in order.
        handle: What a worker does with one item.
        workers: How many workers.

    Returns:
        The workers.

    Raises:
        ValueError: If there is not at least one worker.
    """
    if workers < 1:
        msg = "a pool has at least one worker"
        raise ValueError(msg)
    queue = deque(items)

    async def work() -> None:
        while queue:
            await handle(queue.popleft())

    return tuple(work for _ in range(workers))


async def run_pool[T](
    clock: FakeClock,
    group: GroupPolicy,
    items: Iterable[T],
    handle: Callable[[T], Awaitable[None]],
    *,
    workers: int | None = None,
) -> None:
    """Run a pool of workers over a list of items, as one scenario.

    Args:
        clock: The scenario's fake clock.
        group: The policy of the limit group the items are sent to.
        items: The items, in order.
        handle: What a worker does with one item.
        workers: How many workers; the group's connections when `None`.

    Raises:
        ValueError: If there are more workers than the group has connections,
            since a worker could then wait for a connection that another holds.
    """
    count = group.connections if workers is None else workers
    if count > group.connections:
        msg = (
            f"a scenario of {count} workers needs more connections than"
            f" {group.name} has, {group.connections}"
        )
        raise ValueError(msg)
    await run_scenario(clock, *pool(items, handle, count))


def most_in_window(
    times: Iterable[float],
    width: float = 1.0,
    *,
    within: tuple[float, float] | None = None,
) -> int:
    """Count the most times in any half-open window `[start, start + width)`.

    Args:
        times: The times, in any order, such as the arrival times of a log.
        width: The window's width, in seconds.
        within: A stretch `(first, last)`: only the windows that lie wholly
            inside it count. `None` counts every window.

    Returns:
        The largest count, 0 when there is no time or no window fits.
    """
    ordered = sorted(times)
    if within is None:
        starts = ordered
    else:
        first, last = within
        if last - first < width:
            return 0
        # The most is reached at a window that starts at a time, or at the
        # last window that fits.
        starts = [time for time in ordered if first <= time <= last - width]
        starts.append(last - width)
    return max(
        (
            bisect.bisect_left(ordered, start + width)
            - bisect.bisect_left(ordered, start)
            for start in starts
        ),
        default=0,
    )


def origins_of(ports: Mapping[str, int]) -> dict[str, UrlOrigin]:
    """Return the origin of each name, from its port.

    Args:
        ports: The port of each origin, by name.

    Returns:
        `https://localhost:<port>` for each name, as an origin.
    """
    return {name: UrlOrigin(LOCALHOST, port) for name, port in ports.items()}


def policy_table(
    origins: Mapping[str, UrlOrigin],
    *,
    api: Collection[str] = (),
    numbers: Numbers | None = None,
) -> PolicyTable:
    """Return the policies of a scenario's origins.

    The origins named in `api` form one group of API hosts; every other is a
    group of its own, a file host under the default policy. Every group has
    the default rate and connections, and the given numbers.

    Args:
        origins: The scenario's origins, by name.
        api: The names of the origins that are API hosts.
        numbers: The politeness numbers of every group, such as shorter
            timeouts; the defaults when `None`.

    Returns:
        The policies.

    Raises:
        ValueError: If `api` names an origin that `origins` lacks.
    """
    chosen = numbers or Numbers()
    unknown = set(api) - set(origins)
    if unknown:
        msg = f"the API origins {sorted(unknown)} are not origins of the scenario"
        raise ValueError(msg)
    groups = ()
    if api:
        hosts = tuple(
            Host(host=origins[name].host, port=origins[name].port, kind=HostKind.API)
            for name in sorted(api)
        )
        groups = (
            GroupPolicy(
                name=API_GROUP,
                hosts=hosts,
                rate=DEFAULT.rate,
                connections=DEFAULT.connections,
                numbers=chosen,
            ),
        )
    default = DefaultPolicy(
        rate=DEFAULT.rate, connections=DEFAULT.connections, numbers=chosen
    )
    return PolicyTable(groups=groups, default=default)


# The polite client's rig, which every test of the client builds on.


GROUP = "fault"
"""The name of the first listed group of a test's policies."""

type Policies = Callable[[Mapping[str, UrlOrigin]], PolicyTable]
"""The policies of a scenario, from its origins by name."""


class Steady:
    """A random source that always draws the same number."""

    def __init__(self, draw: float) -> None:
        """Hold the number.

        Args:
            draw: The number, from 0 to 1.
        """
        self._draw = draw

    def random(self) -> float:
        """Draw the number.

        Returns:
            The number.
        """
        return self._draw


def info(contact: str | None = None) -> TransportInfo:
    """Return what the fake transport reports about itself.

    Args:
        contact: The contact it sends, or `None` for the default.

    Returns:
        The report: the contact, and fixed values for the rest.
    """
    return TransportInfo(
        contact=DEFAULT_CONTACT if contact is None else contact,
        default_contact=contact is None,
        trust_source=TrustSource.OPENSSL_DEFAULT,
        ca_bundle_added=True,
        library="fake-transport",
        library_version="1",
    )


@dataclass(frozen=True)
class Spec:
    """One listed limit group of a test's policies.

    Attributes:
        origins: The names of the scenario's origins that it holds.
        name: The group's name.
        rate: Its rate, in requests a second.
        connections: Its connection cap.
        kind: Whether its origins are API hosts or file hosts.
        throttled: Whether it reads PubChem's throttling header.
        named_files_only: Whether its file hosts serve named files only.
        safe: The query parameters that may be written unredacted.
        numbers: Its politeness numbers; the table's when `None`.
    """

    origins: tuple[str, ...]
    name: str = GROUP
    rate: float = 4.0
    connections: int = 4
    kind: HostKind = HostKind.API
    throttled: bool = False
    named_files_only: bool = False
    safe: frozenset[str] = frozenset()
    numbers: Numbers | None = None

    def policy(self, origins: Mapping[str, UrlOrigin], numbers: Numbers) -> GroupPolicy:
        """Return the group's policy.

        Args:
            origins: The scenario's origins, by name.
            numbers: The numbers to use when the spec sets none.

        Returns:
            The policy.
        """
        file = self.kind is HostKind.FILE
        return GroupPolicy(
            name=self.name,
            hosts=tuple(
                Host(
                    host=origins[name].host,
                    port=origins[name].port,
                    kind=self.kind,
                    resume=ResumeRule.STRONG_ETAG if file else None,
                    named_files_only=self.named_files_only,
                )
                for name in self.origins
            ),
            rate=self.rate,
            connections=self.connections,
            throttle_header=(
                ThrottleHeader.X_THROTTLING_CONTROL if self.throttled else None
            ),
            safe_params=self.safe,
            numbers=self.numbers or numbers,
        )


def table(*specs: Spec, numbers: Numbers | None = None) -> Policies:
    """Return the policies of a scenario: the listed groups, and the default.

    An origin that no spec holds is a file host of its own group, under the
    default policy.

    Args:
        *specs: The listed groups.
        numbers: The numbers of every group that sets none, and of the
            default; the defaults when `None`.

    Returns:
        The function that builds the policies from the scenario's origins.
    """
    chosen = numbers or Numbers()

    def build(origins: Mapping[str, UrlOrigin]) -> PolicyTable:
        return PolicyTable(
            groups=tuple(spec.policy(origins, chosen) for spec in specs),
            default=DefaultPolicy(
                rate=DEFAULT.rate, connections=DEFAULT.connections, numbers=chosen
            ),
        )

    return build


@dataclass(frozen=True)
class Wire:
    """A transport opened for a scenario, with what a client needs of it.

    Attributes:
        transport: The transport under the client.
        info: What it reports about itself.
        peer: The log of what arrived at the other end.
        origins: The scenario's origins, by name.
        policies: The policies of the scenario's origins.
    """

    transport: Transport
    info: TransportInfo
    peer: Peer
    origins: Mapping[str, UrlOrigin]
    policies: PolicyTable

    def url(self, name: str, target: str = "/") -> str:
        """Return a URL on one of the scenario's origins.

        Args:
            name: The origin's name.
            target: The path and query.

        Returns:
            The URL.
        """
        return f"{self.origins[name]}{target}"


class OpenWire(Protocol):
    """Opens one implementation of the `Transport` port for a scenario."""

    def __call__(
        self,
        scenario: Scenario,
        *,
        policies: Policies,
        clock: Clock,
        contact: str | None = None,
    ) -> AbstractAsyncContextManager[Wire]:
        """Open the transport, and check the other end's log when it closes.

        Args:
            scenario: What the other end answers.
            policies: The policies of the scenario's origins.
            clock: The test's clock, which stamps the other end's log.
            contact: The contact of the identifying header, or `None` for
                the default.

        Returns:
            A context that yields the wire.
        """
        ...


@asynccontextmanager
async def open_fake(
    scenario: Scenario,
    *,
    policies: Policies,
    clock: Clock,
    contact: str | None = None,
) -> AsyncGenerator[Wire]:
    """Open the in-memory fake transport for a scenario.

    Args:
        scenario: What it answers.
        policies: The policies of the scenario's origins.
        clock: The test's clock, which stamps the fake's log.
        contact: The contact of the identifying header, or `None` for the
            default.

    Yields:
        The wire. The fake's log is checked for unscripted requests when
        the block ends without an error.
    """
    ports = fake_ports(scenario)
    origins = origins_of(
        {origin.name: ports[origin.name] for origin in scenario.origins}
    )
    built = policies(origins)
    fake = FakeTransport(
        scenario, ports=ports, policies=built, contact=contact, clock=clock
    )
    yield Wire(
        transport=fake, info=info(contact), peer=fake, origins=origins, policies=built
    )
    fake.check()


def _fake(certificates: Certificates) -> OpenWire:
    del certificates
    return open_fake


def _real(certificates: Certificates) -> OpenWire:
    # The real transport trusts the session's test authority through the
    # added CA bundle, and is given an empty environment, so nothing of the
    # process's own reaches it.

    @asynccontextmanager
    async def open_real(
        scenario: Scenario,
        *,
        policies: Policies,
        clock: Clock,
        contact: str | None = None,
    ) -> AsyncGenerator[Wire]:
        with FaultServer(scenario, certificates, clock=clock) as server:
            origins = origins_of(
                {origin.name: server.port(origin.name) for origin in scenario.origins}
            )
            built = policies(origins)
            async with HttpTransport(
                origins.values(),
                environ={},
                policies=built,
                contact=contact,
                ca_bundle=certificates.authority,
            ) as real:
                yield Wire(
                    transport=real,
                    info=real.info,
                    peer=server,
                    origins=origins,
                    policies=built,
                )

    return open_real


TRANSPORTS: dict[str, Callable[[Certificates], OpenWire]] = {
    "fake": _fake,
    "real": _real,
}
"""Every implementation of the port that the client's fault tests run over."""


@dataclass
class Rig:
    """The parts of a run that a client shares with the test.

    Attributes:
        clock: The fake clock.
        stored: The stored times of the limit groups.
        politeness: The process's politeness state.
        sink: The sink that keeps the events.
        source: The random source of each backoff.
    """

    clock: FakeClock = field(default_factory=FakeClock)
    stored: InMemoryStoredTime = field(default_factory=InMemoryStoredTime)
    politeness: Politeness = field(default_factory=Politeness)
    sink: ListSink = field(default_factory=ListSink)
    source: RandomSource = field(default_factory=lambda: Steady(0.5))

    def client(  # noqa: PLR0913 - each part a test may swap, as a keyword
        self,
        wire: Wire,
        *,
        origins: Collection[str] | None = None,
        ceilings: Mapping[str, int] | None = None,
        transport: Transport | None = None,
        stored: StoredTime | None = None,
        clock: Clock | None = None,
    ) -> PoliteClient:
        """Return a client over a wire, not yet open.

        Args:
            wire: The wire.
            origins: The names of the origins the client is bound to; every
                origin of the scenario when `None`.
            ceilings: The ceiling of each origin that has one, by name.
            transport: The transport under the client, in place of the
                wire's, such as one that wraps it.
            stored: The stored times, in place of the rig's.
            clock: The clock, in place of the rig's.

        Returns:
            The client.
        """
        names = wire.origins if origins is None else origins
        return PoliteClient(
            wire.transport if transport is None else transport,
            origins=[wire.origins[name] for name in names],
            policies=wire.policies,
            politeness=self.politeness,
            stored=self.stored if stored is None else stored,
            clock=self.clock if clock is None else clock,
            source=self.source,
            sink=self.sink,
            info=wire.info,
            ceilings={
                wire.origins[name]: ceiling
                for name, ceiling in (ceilings or {}).items()
            },
        )


def get(  # noqa: PLR0913 - one keyword for each field of a request
    url: str,
    *,
    method: Method = Method.GET,
    response_class: ResponseClass = ResponseClass.API,
    headers: Iterable[tuple[str, str]] = (),
    body: bytes | None = None,
    reads_only: bool = False,
    credential: Credential | None = None,
    attempts_left: int = 5,
    deadline: float | None = None,
) -> Request:
    """Return a request, an API GET unless the arguments say otherwise.

    Args:
        url: The URL.
        method: The method.
        response_class: The response class.
        headers: The caller's headers.
        body: The body of a POST.
        reads_only: Whether a POST only reads.
        credential: A credential, or `None`.
        attempts_left: The attempts the call may still use.
        deadline: The call's deadline, or `None`.

    Returns:
        The request.
    """
    return Request(
        method=method,
        url=url,
        response_class=response_class,
        reads_only=reads_only,
        headers=Headers(headers),
        body=body,
        credential=credential,
        attempts_left=attempts_left,
        deadline=deadline,
    )


@dataclass(frozen=True)
class Read:
    """A response read whole through the client.

    Attributes:
        status: Its status.
        headers: Its header fields.
        body: Its body, as served.
        attempts: The attempts it used.
    """

    status: int
    headers: Headers
    body: bytes
    attempts: int


async def fetch(transport: Transport, request: Request) -> Read:
    """Send a request and read its whole body.

    Args:
        transport: The client, or any transport.
        request: The request.

    Returns:
        What was read.
    """
    async with transport.send(request) as response:
        body = b"".join([piece async for piece in response.body])
    return _read(response, body)


def _read(response: Response, body: bytes) -> Read:
    return Read(response.status, response.headers, body, response.attempts_used)


async def expect[E: ProvsnapError](
    error: type[E], message: str, action: Callable[[], Awaitable[object]]
) -> E:
    """Run an action that must raise exactly one error, and return the error.

    Args:
        error: The class of the error; a subclass does not count.
        message: Its whole message.
        action: The action, a function with no arguments.

    Returns:
        The error, for a test to read its attributes.
    """
    caught: list[E] = []
    with raises_exactly(error, message):
        try:
            await action()
        except error as raised:
            caught.append(raised)
            raise
    (raised,) = caught
    return raised


def wire_fixture() -> Callable[..., OpenWire]:
    """Return the `open_wire` fixture, for a fault module of the client to hold.

    A module declares it as `open_wire = wire_fixture()`, and each of its
    tests that takes `open_wire` then runs once for each implementation in
    `TRANSPORTS`.

    Returns:
        The fixture.
    """

    @pytest.fixture(name="open_wire", params=sorted(TRANSPORTS))
    def fixture(
        request: pytest.FixtureRequest, fault_certificates: Certificates
    ) -> OpenWire:
        """Give each test one implementation of the port in turn.

        Args:
            request: The requesting test's context, which names the
                implementation.
            fault_certificates: The session's certificates.

        Returns:
            The implementation's opener.
        """
        return TRANSPORTS[str(request.param)](fault_certificates)

    return fixture


# The threads that outlive a test.


ANYIO_WORKER = "AnyIO worker thread"
"""The name of anyio's worker threads on asyncio, which end on their own once
the event loop that started them has ended."""


def surviving_threads(before: Collection[threading.Thread]) -> list[threading.Thread]:
    """Return the threads that were not running before, but trio's idle workers.

    Trio keeps an idle worker thread for some seconds, for its next call, so
    such a thread is no leak; it is told apart by its identity, through
    trio's own cache of idle workers.

    Args:
        before: The threads that were running before.

    Returns:
        The other threads that are running now.
    """
    idle = {worker._thread for worker in THREAD_CACHE._idle_workers}  # noqa: SLF001 - trio offers no public view of its idle workers
    return [
        thread
        for thread in threading.enumerate()
        if thread not in before and thread not in idle
    ]


def let_workers_end(before: Collection[threading.Thread]) -> None:
    """Wait for anyio's worker threads to end, with a hang guard.

    Anyio stops its worker threads on asyncio as their event loop ends, and
    they end on their own a moment later.

    Args:
        before: The threads that were running before, which are not waited for.
    """
    for thread in threading.enumerate():
        if thread not in before and thread.name == ANYIO_WORKER:
            thread.join(HANG_GUARD)


def thread_fixture() -> Callable[..., Iterator[None]]:
    """Return the `no_thread_outlives` fixture, for a test module to hold.

    A module declares it as `no_thread_outlives = thread_fixture()`, and
    each of its tests that uses `no_thread_outlives` then fails if a thread
    that it started is still running after it.

    Returns:
        The fixture.
    """

    @pytest.fixture(name="no_thread_outlives")
    def fixture() -> Iterator[None]:
        """Fail the test if a thread that it started is still running after it.

        The check runs after the test's event loop has ended, and waits first
        for anyio's worker threads, which end on their own a moment after
        their loop, with a hang guard. Trio's idle workers are left out, as
        trio keeps them for its next call.

        Yields:
            Nothing; the test runs inside.
        """
        before = set(threading.enumerate())
        yield
        let_workers_end(before)
        assert [thread.name for thread in surviving_threads(before)] == []

    return fixture


# The network edge's exit scenario, which the store's tests fetch too.


SEED = "provsnap exit scenario"
"""The one seed of the exit scenario's run."""

FILE_COUNT = 1000
"""How many files the run fetches."""

MEAN_SIZE = 50 * MIB // FILE_COUNT
"""The mean size of a file, so that the files hold about 50 MiB in all."""

SMALLEST = MEAN_SIZE // 2
LARGEST = MEAN_SIZE * 3 // 2
"""The sizes are drawn evenly from `SMALLEST` to `LARGEST`, whose mean is
`MEAN_SIZE`."""

DEADLINE = 120.0
"""The deadline that the request of each download states, since no policy
gives a download one."""

GRID = 64
"""The jitter draws a whole number of sixty-fourths of its bound."""

FILES = "files"
MIRROR = "mirror"
"""The fault server's two origins, both file hosts of the one limit group."""

STATED_DELAY = 3
"""The seconds that the 429 with a `Retry-After` in seconds states."""

STATED_DATE = 4
"""The seconds after the answer's time of the date that the 429 with a
`Retry-After` date states, which the date rounds down to the second."""


class Kind(Enum):
    """What the server does with one file."""

    PLAIN = auto()
    """It serves the file whole, Green."""

    YELLOW = auto()
    """It serves the file whole, Yellow."""

    RED = auto()
    """It serves the file whole, Red."""

    CUT = auto()
    """It cuts the body short, and then honors the range that resumes it."""

    RANGE_IGNORED = auto()
    """It cuts the body short, and then answers the range with the whole file."""

    ETAG_CHANGED = auto()
    """It cuts the body short, and then the file's ETag changes, so the range
    is answered with the whole file."""

    RESET = auto()
    """It resets the connection once the request is read, and then serves."""

    THROTTLED_DELAY = auto()
    """It answers 429 with a `Retry-After` in seconds, and then serves."""

    THROTTLED_DATE = auto()
    """It answers 429 with a `Retry-After` date, and then serves."""

    THROTTLED = auto()
    """It answers 429 with no `Retry-After`, and then serves."""

    UNAVAILABLE = auto()
    """It answers 503 with an HTML page, and then serves."""

    HOPS = auto()
    """It sends the request through one chain of hops, which ends at the file."""


PLACES: Mapping[int, Kind] = {
    20: Kind.RESET,
    50: Kind.CUT,
    **dict.fromkeys(range(100, 140), Kind.YELLOW),
    170: Kind.CUT,
    210: Kind.RANGE_IGNORED,
    240: Kind.CUT,
    260: Kind.RESET,
    300: Kind.THROTTLED_DELAY,
    330: Kind.CUT,
    400: Kind.THROTTLED_DATE,
    430: Kind.RESET,
    470: Kind.CUT,
    500: Kind.THROTTLED,
    540: Kind.CUT,
    580: Kind.RESET,
    600: Kind.UNAVAILABLE,
    620: Kind.CUT,
    **dict.fromkeys(range(720, 730), Kind.RED),
    790: Kind.CUT,
    820: Kind.RESET,
    850: Kind.HOPS,
    880: Kind.CUT,
    910: Kind.ETAG_CHANGED,
    940: Kind.RESET,
    960: Kind.CUT,
}
"""Where each fault and each stretch lies, by the index of the file; every
other file is `Kind.PLAIN`. The forty requests before the Yellow stretch hold
no fault, and no pause comes before it."""

CUT_SHORT = frozenset({Kind.CUT, Kind.RANGE_IGNORED, Kind.ETAG_CHANGED})
"""The kinds whose first body is cut short."""

PAUSING = frozenset(
    {Kind.THROTTLED_DELAY, Kind.THROTTLED_DATE, Kind.THROTTLED, Kind.UNAVAILABLE}
)
"""The kinds whose first answer pauses the group."""

HOP_STATUSES = (302, 307, 303)
"""The statuses of the chain of hops, in order."""


@dataclass(frozen=True, slots=True)
class Planned:
    """One file of the scenario.

    Attributes:
        index: Its place among the files.
        kind: What the server does with it.
        target: Its path at the `FILES` origin.
        content: Its bytes.
        etag: The strong ETag that the server first serves it with.
        cut: Where its first body breaks off, for a kind in `CUT_SHORT`.
    """

    index: int
    kind: Kind
    target: str
    content: bytes
    etag: str
    cut: int | None

    @property
    def digest(self) -> str:
        """The digest of its bytes, as a download reports it."""
        return f"sha256:{hashlib.sha256(self.content).hexdigest()}"


@dataclass(frozen=True, slots=True)
class Script:
    """The files, and the scenario that serves them.

    Attributes:
        files: The files, in the order the workers take them.
        scenario: The server's scenario.
        owners: The index of the file that each route of the scenario serves.
    """

    files: tuple[Planned, ...]
    scenario: Scenario
    owners: tuple[int, ...]

    def file_of(self, arrival: Arrival) -> Planned:
        """Return the file that an arrival was a request for.

        Args:
            arrival: A scripted arrival.

        Returns:
            The file.
        """
        return self.files[self.owners[_route(arrival)]]

    def step_of(self, arrival: Arrival) -> Step:
        """Return the step that answered an arrival.

        Args:
            arrival: A scripted arrival.

        Returns:
            The step.
        """
        route = self.scenario.routes[_route(arrival)]
        if arrival.step is None:
            msg = f"the arrival {arrival.seq} was answered by no step"
            raise AssertionError(msg)
        return route.steps[arrival.step]


def _route(arrival: Arrival) -> int:
    if arrival.route is None:
        msg = f"the arrival {arrival.seq} was not scripted"
        raise AssertionError(msg)
    return arrival.route


class Draws:
    """A random source from one seed, whose draws are whole sixty-fourths."""

    def __init__(self, seed: str) -> None:
        """Seed the source.

        Args:
            seed: The seed.
        """
        self._random = random.Random(seed)  # noqa: S311 - the jitter of a test, not a secret

    def random(self) -> float:
        """Draw a number.

        Returns:
            A whole number of sixty-fourths, from 0 to 1.
        """
        return self._random.randrange(GRID + 1) / GRID


def _file_steps(planned: Planned, status: Header) -> tuple[Step, ...]:
    whole = File(planned.content, etag=planned.etag, headers=(status,))
    cut = File(
        planned.content,
        etag=planned.etag,
        headers=(status,),
        send=planned.cut,
        end=End.CLOSE,
    )
    ignored = File(
        planned.content, etag=planned.etag, headers=(status,), ranges=RangeMode.IGNORE
    )
    changed = File(
        planned.content,
        etag=strong_etag(f"{planned.index:04d}-changed"),
        headers=(status,),
    )
    html = ("Content-Type", "text/html; charset=utf-8")
    faults: dict[Kind, tuple[Step, ...]] = {
        Kind.CUT: (cut, whole),
        Kind.RANGE_IGNORED: (cut, ignored),
        Kind.ETAG_CHANGED: (cut, changed),
        Kind.RESET: (Drop(reset=True), whole),
        Kind.THROTTLED_DELAY: (
            Reply(
                429,
                headers=(retry_after(STATED_DELAY), html),
                body=html_page(429),
            ),
            whole,
        ),
        Kind.THROTTLED_DATE: (
            Reply(
                429,
                headers=(retry_after(DateAfter(STATED_DATE)), html),
                body=html_page(429),
            ),
            whole,
        ),
        Kind.THROTTLED: (Reply(429, headers=(html,), body=html_page(429)), whole),
        Kind.UNAVAILABLE: (Reply(503, headers=(html,), body=html_page(503)), whole),
    }
    return faults.get(planned.kind, (whole,))


def _status_of(kind: Kind) -> Header:
    match kind:
        case Kind.YELLOW:
            return throttling(count=Throttle.YELLOW)
        case Kind.RED:
            return throttling(time=Throttle.RED)
        case _:
            return throttling()


def build_script(seed: str = SEED) -> Script:
    """Script the run from one seed.

    Args:
        seed: The seed of the sizes, the bytes, and where bodies break off.

    Returns:
        The files and the scenario.
    """
    draws = random.Random(seed)  # noqa: S311 - the sizes of a test's files, not a secret
    files: list[Planned] = []
    routes: list[Route] = []
    owners: list[int] = []
    for index in range(FILE_COUNT):
        kind = PLACES.get(index, Kind.PLAIN)
        size = draws.randint(SMALLEST, LARGEST)
        cut = draws.randint(1, size - 1) if kind in CUT_SHORT else None
        planned = Planned(
            index=index,
            kind=kind,
            target=f"/files/{index:04d}.bin",
            content=seeded_bytes(f"{seed}/{index}", size),
            etag=strong_etag(f"{index:04d}"),
            cut=cut,
        )
        files.append(planned)
        steps = _file_steps(planned, _status_of(kind))
        if kind is Kind.HOPS:
            chain = [
                (FILES, planned.target),
                *(
                    (MIRROR if hop % 2 else FILES, f"/hops/{index:04d}/{hop}")
                    for hop in range(1, len(HOP_STATUSES) + 1)
                ),
            ]
            for ((origin, target), (onward, onward_target)), status in zip(
                itertools.pairwise(chain), HOP_STATUSES, strict=True
            ):
                hop = redirect(status, OriginUrl(onward, onward_target))
                routes.append(Route(origin, "GET", target, (hop,), repeat=False))
                owners.append(index)
            origin, target = chain[-1]
            routes.append(Route(origin, "GET", target, steps, repeat=False))
        else:
            routes.append(Route(FILES, "GET", planned.target, steps, repeat=False))
        owners.append(index)
    scenario = Scenario(origins=(Origin(FILES), Origin(MIRROR)), routes=tuple(routes))
    return Script(files=tuple(files), scenario=scenario, owners=tuple(owners))


@functools.cache
def exit_script() -> Script:
    """Return the scripted run, built once from `SEED` for every test that runs it.

    Returns:
        The files and the scenario.
    """
    return build_script()


def pubchem_shaped(hosts: Iterable[Host]) -> GroupPolicy:
    """Return PubChem's policy, for other hosts.

    Args:
        hosts: The hosts.

    Returns:
        A policy with PubChem's name, rate, maximum, connections, throttling
        header, note, and numbers, for the hosts given.
    """
    return GroupPolicy.model_validate({**dict(PUBCHEM), "hosts": tuple(hosts)})


def open_sockets() -> int:
    """Count the sockets that the process holds open.

    Returns:
        The count of descriptors that are sockets.
    """
    count = 0
    for entry in Path("/dev/fd").iterdir():
        try:
            mode = os.fstat(int(entry.name)).st_mode
        except OSError:
            continue  # The descriptor that listed the entries, closed since.
        count += stat.S_ISSOCK(mode)
    return count

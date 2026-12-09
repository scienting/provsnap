# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The download through the polite client, as the engine runs it.

The client enters a scope of its own, for the call's deadline, when it hands
a response over, and leaves it when the response's context exits. So the
download must exit each context it entered in the scope nesting it entered
it in. A context exited from inside a scope opened after it would close an
outer scope from an inner one, which anyio and trio both refuse.

These tests run `download` through a real `PoliteClient` over the fake
transport, on asyncio and on trio, under the fake clock's virtual-time rule.
They fetch a whole file, and a file resumed after its body broke off,
revalidate a file directly and through a redirect, and cancel a download
midway, which its cancellation must unwind.
"""

import hashlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.partial import InMemoryPartial
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fakes.transport import DEFAULT_CONTACT, FakeTransport, fake_ports
from fault.harness import eventually, origins_of, policy_table, run_scenario
from fault.scenarios import (
    End,
    File,
    Origin,
    OriginUrl,
    RangeMode,
    Reply,
    Route,
    Scenario,
    Step,
    redirect,
    seeded_bytes,
    strong_etag,
)
from fault.server import Closer
from provsnap._net.client import PoliteClient
from provsnap._net.download import Downloaded, download, url_sha256
from provsnap._net.errors import DeadlineExceededError, NetworkError
from provsnap._net.events import AttemptEvent, TransportInfo, TrustSource
from provsnap._net.limiter import Politeness
from provsnap._net.policy import GroupPolicy
from provsnap._ports import Method, NotModified, Request, ResponseClass

pytestmark = pytest.mark.anyio

TARGET = "/files/f.bin"
MOVED = "/files/moved/f.bin"
"""Where a redirect from `TARGET` leads."""

CONTENT = seeded_bytes("a file through the client", 5000)
ETAG = strong_etag("c1")
CUT = 1700
LIMIT = 1 << 20
DEADLINE = 120.0
SHORT_DEADLINE = 0.25
"""A deadline that a held body meets, which the download's caller chooses."""


class _Steady:
    """A random source that always draws the middle of its range."""

    def random(self) -> float:
        return 0.5


@dataclass
class _Run:
    """A client over the fake transport, and what the test reads of it.

    Attributes:
        fake: The fake transport, whose log the test reads.
        client: The polite client over it, open.
        policy: The policy of the file's limit group.
        clock: The fake clock that the client waits on.
        sink: The client's events.
    """

    fake: FakeTransport
    client: PoliteClient
    policy: GroupPolicy
    clock: FakeClock
    sink: ListSink

    @property
    def url(self) -> str:
        return f"{self.fake.origin('main')}{TARGET}"

    def request(self, deadline: float = DEADLINE) -> Request:
        return Request(
            method=Method.GET,
            url=self.url,
            response_class=ResponseClass.FILE,
            deadline=deadline,
        )

    async def run(self, work: Callable[[], Awaitable[None]]) -> None:
        # The download is the scenario's one participant of the clock.
        await run_scenario(self.clock, work)


@asynccontextmanager
async def _client(*steps: Step, more: tuple[Route, ...] = ()) -> AsyncGenerator[_Run]:
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", TARGET, steps), *more),
    )
    ports = fake_ports(scenario)
    origins = origins_of({"main": ports["main"]})
    table = policy_table(origins)
    clock = FakeClock()
    fake = FakeTransport(scenario, ports=ports, policies=table, clock=clock)
    sink = ListSink()
    info = TransportInfo(
        contact=DEFAULT_CONTACT,
        default_contact=True,
        trust_source=TrustSource.OPENSSL_DEFAULT,
        ca_bundle_added=True,
        library="fake-transport",
        library_version="1",
    )
    client = PoliteClient(
        fake,
        origins=list(origins.values()),
        policies=table,
        politeness=Politeness(),
        stored=InMemoryStoredTime(),
        clock=clock,
        source=_Steady(),
        sink=sink,
        info=info,
    )
    async with client:
        yield _Run(fake, client, table.group_for(origins["main"]), clock, sink)
    fake.check()


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


async def test_a_whole_file_downloads_through_the_client() -> None:
    """One request, through every gate of the client, fetches the file whole."""
    async with _client(File(CONTENT, etag=ETAG)) as run:
        sink = InMemoryPartial()
        results: list[Downloaded] = []

        async def work() -> None:
            results.append(
                await download(
                    run.client,
                    run.request(),
                    policy=run.policy,
                    sink=sink,
                    limit=LIMIT,
                )
            )

        await run.run(work)
        assert [arrival.header("Range") for arrival in run.fake.arrivals] == [None]
    (result,) = results
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        1,
        0,
    )
    assert len(run.sink.of_kind(AttemptEvent)) == 1
    assert sink.promote(result) == CONTENT


async def test_a_file_whose_body_broke_off_resumes_through_the_client() -> None:
    """The resume is a request of its own through the client, from the byte held."""
    cut = File(CONTENT, etag=ETAG, send=CUT, end=End.CLOSE)
    async with _client(cut, File(CONTENT, etag=ETAG)) as run:
        sink = InMemoryPartial()
        results: list[Downloaded] = []

        async def work() -> None:
            results.append(
                await download(
                    run.client,
                    run.request(),
                    policy=run.policy,
                    sink=sink,
                    limit=LIMIT,
                )
            )

        await run.run(work)
        assert [
            (arrival.header("Range"), arrival.header("If-Range"))
            for arrival in run.fake.arrivals
        ] == [(None, None), (f"bytes={CUT}-", ETAG)]
    (result,) = results
    assert (result.raw_sha256, result.attempts, result.restarts) == (
        _digest(CONTENT),
        2,
        0,
    )
    assert len(run.sink.of_kind(AttemptEvent)) == 2
    assert sink.promote(result) == CONTENT


async def test_a_revalidation_that_a_304_confirms_through_the_client() -> None:
    """The client hands the 304 on as the answer, and the download writes nothing."""
    async with _client(Reply(304, headers=(("ETag", ETAG),))) as run:
        sink = InMemoryPartial()
        results: list[Downloaded | NotModified] = []

        async def work() -> None:
            results.append(
                await download(
                    run.client,
                    run.request(),
                    policy=run.policy,
                    sink=sink,
                    limit=LIMIT,
                    revalidate=ETAG,
                )
            )

        await run.run(work)
        assert [arrival.header("If-None-Match") for arrival in run.fake.arrivals] == [
            ETAG
        ]
    assert results == [NotModified(etag=ETAG, attempts=1)]
    (attempt,) = run.sink.of_kind(AttemptEvent)
    assert attempt.status == 304
    assert sink.calls == ()


async def test_a_redirected_revalidation_fetches_the_file_whole() -> None:
    """The hop asks without the ETag, and the head's key is the final URL's.

    So the head tells its caller that the file was not served by the URL that
    the ETag was sent to.
    """
    moved = Route("main", "GET", MOVED, (File(CONTENT, etag=ETAG),))
    async with _client(redirect(302, OriginUrl("main", MOVED)), more=(moved,)) as run:
        sink = InMemoryPartial()
        results: list[Downloaded | NotModified] = []

        async def work() -> None:
            results.append(
                await download(
                    run.client,
                    run.request(),
                    policy=run.policy,
                    sink=sink,
                    limit=LIMIT,
                    revalidate=ETAG,
                )
            )

        await run.run(work)
        assert [
            (arrival.target, arrival.header("If-None-Match"))
            for arrival in run.fake.arrivals
        ] == [(TARGET, ETAG), (MOVED, None)]
        final = f"{run.fake.origin('main')}{MOVED}"
    (result,) = results
    assert isinstance(result, Downloaded)
    assert result.head.url_sha256 == url_sha256(final)
    assert result.head.url_sha256 != url_sha256(run.url)
    assert sink.promote(result) == CONTENT


async def test_a_deadline_that_passes_mid_body_states_the_downloads_attempts() -> None:
    """The client's deadline error gains the attempts counted before its send.

    The client cancels the read when the deadline passes and raises its error
    as the response's context exits, so the download never reads the error
    from the body. A range answered with no bytes cost one attempt before
    the held body that the deadline ends, so the error states two. The held
    body never ends, so the verdict does not wait on how long anything took.
    """
    empty = File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY)
    held = File(CONTENT, etag=ETAG, send=0, end=End.HOLD)
    cut = File(CONTENT, etag=ETAG, send=CUT, end=End.CLOSE)
    async with _client(cut, empty, held) as run:
        sink = InMemoryPartial()
        deadline = SHORT_DEADLINE
        message = (
            f'the request to "{run.url}" did not end within its deadline of'
            f" {deadline:g} s from its admission"
        )
        seen: list[NetworkError] = []

        async def work() -> None:
            with raises_exactly(DeadlineExceededError, message):
                try:
                    await download(
                        run.client,
                        run.request(deadline=deadline),
                        policy=run.policy,
                        sink=sink,
                        limit=LIMIT,
                    )
                except NetworkError as error:
                    seen.append(error)
                    raise

        await run.run(work)
        resume = (f"bytes={CUT}-", ETAG)
        assert [
            (arrival.header("Range"), arrival.header("If-Range"))
            for arrival in run.fake.arrivals
        ] == [(None, None), resume, resume]
    (error,) = seen
    # The empty range's attempt, and the held body's own.
    assert error.attempts_used == 2
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None


async def test_a_canceled_download_through_the_client_is_unwound_by_it() -> None:
    """The cancellation, and nothing else, ends the download and its exchange."""
    held = File(CONTENT, etag=ETAG, send=CUT, end=End.HOLD)
    async with _client(held) as run:
        sink = InMemoryPartial()
        seen: list[type[BaseException]] = []
        caught: list[bool] = []

        async def work() -> None:
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as group:

                    async def cancel_once_bytes_came() -> None:
                        await eventually(lambda: sink.held() == CUT)
                        scope.cancel()

                    group.start_soon(cancel_once_bytes_came)
                    try:
                        await download(
                            run.client,
                            run.request(),
                            policy=run.policy,
                            sink=sink,
                            limit=LIMIT,
                        )
                    except BaseException as error:
                        seen.append(type(error))
                        raise
            caught.append(scope.cancelled_caught)

        await run.run(work)
        await eventually(
            lambda: (
                [record.closed_by for record in run.fake.connections] == [Closer.CLIENT]
            )
        )
    assert seen == [anyio.get_cancelled_exc_class()]
    assert caught == [True]
    assert sink.data == CONTENT[:CUT]
    assert sink.promoted is None

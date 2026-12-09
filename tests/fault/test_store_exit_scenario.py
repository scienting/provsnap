# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The exit scenario of the store: a thousand files stored, reused, and revalidated.

The network edge's exit scenario (`fault.test_exit_scenario`, from
`fault.harness.exit_script`) scripts 1,000 files of about 50 MiB in all,
with its faults, its stretches of Yellow and of Red, and its PubChem-shaped
policy, under the fake clock (ADR 0052). Here the same files go into a fresh
store, in three runs that one fault server answers. Each run is composed as
the engine will compose it. The store is opened for the run, and its
journal's file is the sink of the run's one network client. The download,
through the real transport, writes into the partial file that the store
keeps and promotes (ADR 0037, ADR 0079).

1. The first run fetches every file, through a pool of the group's
   connections, as the network's exit scenario does.
2. The second run is given each file's `content_sha256`, as a rebuild from
   a lock would have them. It finds every blob by that digest and reads it
   back through the hashing reader (ADR 0072), and sends no request.
3. The third run is given no digest, as a repeated `lock` would be. It
   revalidates each stored file with `If-None-Match` and the ETag that the
   file was served with, which the scenario answers with a 304 (ADR 0077).
   One file was served through a chain of hops, so the store kept no
   revalidation row for it. The run sends no `If-None-Match` for it,
   follows the hops again, and receives the file whole; it keeps the blob
   it holds, which the promotion's read finds valid.

For every run, the test asserts that the journal's file holds a first line
that names its format, its run, and provsnap's version, then the list sink's
events, event for event, the last of them `closed`. The journal agrees with
the server's arrival log request for request. No half-open second of either
holds more requests than the group's rate, nor, in the first run, does any
second inside the Red stretch hold more than the rate at Red. As in the
network's exit scenario, the busiest second of the first and the third run
holds the rate exactly, and the busiest second inside the Red stretch the
rate at Red. So no check can pass on a stretch too short to hold a second.
The store checker of `tests/storecheck/` finds nothing wrong with the store
after each run, `tmp/` holds nothing, and the store holds one blob for each
file, whose digest and size are the server's own. No task, thread, or socket
outlives a run. Anyio's worker threads and asyncio's default executor are
left out of each run's check, since the loop keeps them for later calls, and
are checked once the loop has ended. Trio's idle workers are left out
throughout, as trio keeps them for its next call.

One seed scripts the files, the faults, and the jitter, and a seeded source
draws the store's names, so the scenario gives one timeline and one answer
on asyncio and on trio, in every run.
"""

import functools
import hashlib
import os
import random
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from pathlib import Path

import anyio
import pytest

import provsnap
from fakes.clock import FakeClock
from fakes.sinks import ListSink
from fault.harness import (
    ANYIO_WORKER,
    DEADLINE,
    FILE_COUNT,
    FILES,
    HANG_GUARD,
    HOP_STATUSES,
    LARGEST,
    SEED,
    Draws,
    Kind,
    Planned,
    Script,
    eventually,
    exit_script,
    most_in_window,
    open_sockets,
    origins_of,
    pool,
    pubchem_shaped,
    run_scenario,
    surviving_threads,
    thread_fixture,
)
from fault.scenarios import File, Reply, Step, throttling
from fault.server import Arrival, Certificates, FaultServer
from provsnap._net.client import PoliteClient
from provsnap._net.download import Downloaded, download
from provsnap._net.events import (
    EVENTS,
    AttemptEvent,
    ClosedEvent,
    HopEvent,
    NetEvent,
    OpenedEvent,
    WaitEvent,
)
from provsnap._net.hostlock import HostLockFiles
from provsnap._net.limiter import Politeness
from provsnap._net.policy import (
    DEFAULT,
    GroupPolicy,
    Host,
    HostKind,
    PolicyTable,
    ResumeRule,
)
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    BlobRecord,
    Method,
    NotModified,
    Promoted,
    Request,
    ResponseClass,
)
from provsnap._store.disk import Access
from provsnap._store.journal import FORMAT_VERSION, JournalHeader
from provsnap._store.layout import BLOBS, HOME_VARIABLE, RUNS, TMP, journal_path
from provsnap._store.store import RunStore, open_run
from storecheck import check_store

pytestmark = pytest.mark.anyio

NAMES_SEED = 20261203
"""The seed of the source that draws the store's run IDs and temporary names."""

NOT_MODIFIED = 304
"""The status of the third run's answers to a revalidation."""

HOPS = Kind.HOPS
"""The kind of the scenario's one redirected file, file 850."""

LOOP_EXECUTOR = re.compile(r"asyncio_[0-9]+")
"""The names of the threads of asyncio's default executor."""

SCENARIO_GUARD = 5 * HANG_GUARD
"""The most seconds of the system's time that one run's pool may take.

On a machine running several gates at once, the first run's thousand
downloads through the real disk have taken longer than the harness's default
guard, which catches only a hang; so this scenario gets five times as long.
"""

type Work = Callable[[RunStore, PoliteClient], Awaitable[None]]
"""What a run does with its open store and its network client."""


def served_etag(steps: Iterable[Step]) -> str:
    """Return the ETag that a route's last whole file is served with.

    Args:
        steps: The route's steps.

    Returns:
        The ETag of its last `File` step, the server's ETag for the file once
        the steps have been answered.

    Raises:
        AssertionError: If the route serves no file with an ETag.
    """
    etags = [step.etag for step in steps if isinstance(step, File)]
    if not etags or etags[-1] is None:
        msg = "a route of the scenario serves no file with an ETag"
        raise AssertionError(msg)
    return etags[-1]


@functools.cache
def store_script() -> Script:
    """Return the network's exit scenario with the third run's answers, built once.

    Returns:
        The files and the scenario.
    """
    return revalidated(exit_script())


def revalidated(script: Script) -> Script:
    """Script a second round of answers after the network's exit scenario.

    Each file's route answers once more, for the third run, with a 304 that
    states the file's ETag and PubChem's Green throttling status. The
    redirected file's routes answer once more as they answered the first
    time: the same hop from each, and the file whole at the end.

    Args:
        script: The network's exit scenario.

    Returns:
        The same files, whose routes answer the first run and then the third.
    """
    routes = []
    for route, owner in zip(script.scenario.routes, script.owners, strict=True):
        if script.files[owner].kind is HOPS:
            again = route.steps
        else:
            etag = served_etag(route.steps)
            again = (Reply(NOT_MODIFIED, headers=(("ETag", etag), throttling())),)
        routes.append(replace(route, steps=(*route.steps, *again)))
    return Script(
        files=script.files,
        scenario=replace(script.scenario, routes=tuple(routes)),
        owners=script.owners,
    )


@dataclass(frozen=True, slots=True)
class Scene:
    """What the three runs share.

    Attributes:
        script: The files, and the scenario that answers all three runs.
        server: The fault server.
        clock: The fake clock of every run, which stamps the server's log.
        certificates: The session's certificates.
        base: The test's own directory, which holds the store and the
            host-lock files and stands for the user's home directory.
        source: The source of the store's random names, shared by the runs.
        origins: The server's origins, by name.
        group: The policy of the limit group of both origins.
    """

    script: Script
    server: FaultServer
    clock: FakeClock
    certificates: Certificates
    base: Path
    source: random.Random
    origins: Mapping[str, UrlOrigin]
    group: GroupPolicy

    @property
    def location(self) -> Path:
        """The store's root, which the first run creates."""
        return self.base / "store"

    @property
    def locks(self) -> Path:
        """The directory of the host-lock files."""
        return self.base / "host-locks"


@dataclass(frozen=True, slots=True)
class Kept:
    """What one download returned, and what the store did with it.

    Attributes:
        answer: What the download returned.
        stored: The promotion, or the stored blob that a 304 took.
    """

    answer: Downloaded | NotModified
    stored: Promoted | BlobRecord


@dataclass(frozen=True, slots=True)
class Ran:
    """What one run left behind.

    Attributes:
        run_id: The run's ID.
        events: Every event of the client, as the list sink kept them.
        journal: The lines of the run's journal file.
        arrivals: The server's arrivals during the run.
        notices: The notices that the store's lock gave the run.
        tasks: The tasks that were running before the run and after it.
        sockets: The sockets that the process held before the run and after
            it, once the server had closed its end of each connection.
        threads: The names of the threads that outlived the run, but the
            event loop's pool workers and trio's idle workers.
    """

    run_id: str
    events: tuple[NetEvent, ...]
    journal: tuple[bytes, ...]
    arrivals: tuple[Arrival, ...]
    notices: tuple[str, ...]
    tasks: tuple[frozenset[int], frozenset[int]]
    sockets: tuple[int, int]
    threads: tuple[str, ...]

    @property
    def header(self) -> JournalHeader:
        """The journal's first line."""
        return JournalHeader.model_validate_json(self.journal[0])

    @property
    def logged(self) -> tuple[NetEvent, ...]:
        """The events of the journal's other lines."""
        return tuple(EVENTS.validate_json(line) for line in self.journal[1:])


def _tasks() -> frozenset[int]:
    return frozenset(task.id for task in anyio.get_running_tasks())


def _outliving(before: frozenset[threading.Thread]) -> tuple[str, ...]:
    # The event loop's own workers outlive a run by design: anyio's, and on
    # asyncio the loop's default executor, which resolves names for the
    # transport. The fixture `no_thread_outlives` checks that they end with
    # the loop.
    return tuple(
        sorted(
            thread.name
            for thread in surviving_threads(before)
            if thread.name != ANYIO_WORKER
            and LOOP_EXECUTOR.fullmatch(thread.name) is None
        )
    )


async def run_once(scene: Scene, work: Work) -> Ran:
    """Compose one run, as the engine will compose it, and let `work` use it.

    The store opens first, and the transport and the client inside it, so
    that the client's `closed` event is the journal's last line.

    Args:
        scene: What the runs share.
        work: What the run does with its store and its client.

    Returns:
        What the run left behind.
    """
    tasks = _tasks()
    threads = frozenset(threading.enumerate())
    sockets = open_sockets()
    arrived = len(scene.server.arrivals)
    sink = ListSink()
    notices: list[str] = []
    origins = scene.origins.values()
    policies = PolicyTable(groups=(scene.group,), default=DEFAULT)
    async with (
        open_run(
            {HOME_VARIABLE: str(scene.location)},
            platform="linux",
            home=scene.base,
            access=Access(user=os.geteuid()),
            clock=scene.clock,
            source=scene.source,
            notice=notices.append,
        ) as run,
        HttpTransport(
            origins,
            environ={},
            policies=policies,
            ca_bundle=scene.certificates.authority,
        ) as transport,
    ):

        def both(event: NetEvent) -> None:
            sink(event)
            run.journal.sink(event)

        client = PoliteClient(
            transport,
            origins=origins,
            policies=policies,
            politeness=Politeness(),
            stored=HostLockFiles(scene.locks),
            clock=scene.clock,
            source=Draws(SEED),
            sink=both,
            info=transport.info,
        )
        async with client:
            await work(run, client)
        run_id = run.run_id
    journal = (scene.location / journal_path(run_id)).read_bytes()

    # The server closes its side of a connection, and its thread ends, a
    # moment after the client has closed it; no verdict rests on how long.
    def settled() -> bool:
        connections = scene.server.connections
        return all(record.closed_by is not None for record in connections) and (
            not _outliving(threads)
        )

    with suppress(TimeoutError):
        await eventually(settled)
    return Ran(
        run_id=run_id,
        events=sink.events,
        journal=tuple(journal.splitlines()),
        arrivals=scene.server.arrivals[arrived:],
        notices=tuple(notices),
        tasks=(tasks, _tasks()),
        sockets=(sockets, open_sockets()),
        threads=_outliving(threads),
    )


def fetching(scene: Scene, kept: dict[int, Kept]) -> Work:
    """Return a run's work that fetches every file into the store, as the engine will.

    Args:
        scene: What the runs share.
        kept: Where each download's outcome goes, by the file's index.

    Returns:
        The work.
    """
    group = scene.group

    async def work(run: RunStore, client: PoliteClient) -> None:
        async def fetch(planned: Planned) -> None:
            request = Request(
                method=Method.GET,
                url=f"{scene.origins[FILES]}{planned.target}",
                response_class=ResponseClass.FILE,
                deadline=DEADLINE,
            )
            url = parse_url(request.url, group.origins)
            async with run.blobs.open_download(url, policy=group) as opened:
                answer = await download(
                    client,
                    request,
                    policy=group,
                    sink=opened.sink,
                    limit=LARGEST,
                    partial=opened.partial,
                    revalidate=opened.etag,
                )
                if isinstance(answer, NotModified):
                    stored: Promoted | BlobRecord = await opened.take_stored(answer)
                else:
                    stored = await opened.promote(answer)
            kept[planned.index] = Kept(answer, stored)

        workers = pool(scene.script.files, fetch, group.connections)
        await run_scenario(scene.clock, *workers, guard=SCENARIO_GUARD)

    return work


@dataclass(frozen=True, slots=True)
class ReadBack:
    """A blob that the second run found by its content digest and read back.

    Attributes:
        found: The blob that the lookup found, or `None`.
        digest: The digest string of the bytes that the hashing reader gave.
        size: How many bytes it gave.
    """

    found: BlobRecord | None
    digest: str | None
    size: int


def reading(
    scene: Scene, contents: Mapping[int, str], read: dict[int, ReadBack]
) -> Work:
    """Return a run's work that finds each file by its content digest and reads it.

    Args:
        scene: What the runs share.
        contents: Each file's `content_sha256`, by its index, as a lock gives it.
        read: Where each blob read back goes, by the file's index.

    Returns:
        The work, which sends no request.
    """

    async def work(run: RunStore, _client: PoliteClient) -> None:
        async def read_all() -> None:
            for index, content in contents.items():
                found = await run.blobs.find_blob(content)
                if found is None:
                    read[index] = ReadBack(found=None, digest=None, size=0)
                    continue
                hashed = hashlib.sha256()
                size = 0
                async with aclosing(run.blobs.read_blob(found.raw_sha256)) as chunks:
                    async for chunk in chunks:
                        hashed.update(chunk)
                        size += len(chunk)
                digest = f"sha256:{hashed.hexdigest()}"
                read[index] = ReadBack(found=found, digest=digest, size=size)

        await run_scenario(scene.clock, read_all)

    return work


def record(planned: Planned) -> BlobRecord:
    """Return the record of a file as the server holds it.

    Args:
        planned: The file; no file of the scenario is gzip.

    Returns:
        Its record.
    """
    return BlobRecord(
        raw_sha256=planned.digest,
        size=len(planned.content),
        content_sha256=planned.digest,
    )


type Sent = tuple[float, str, str, str, str | None]
"""A request as the checks compare it: its time, origin, method, target, and
range, if it asked for one."""


def sent(events: Iterable[NetEvent]) -> list[Sent]:
    """Return each request that a run's events record, in order.

    Args:
        events: The events.

    Returns:
        The time of each request's admission, its origin, method, target, and
        range, sorted.
    """
    return sorted(
        (
            (
                event.monotonic,
                event.origin,
                str(event.method),
                str(event.target),
                event.byte_range,
            )
            for event in events
            if isinstance(event, AttemptEvent | HopEvent)
        ),
        key=lambda found: (*found[:4], found[4] or ""),
    )


def arrived(
    arrivals: Iterable[Arrival], origins: Mapping[str, UrlOrigin]
) -> list[Sent]:
    """Return each request of the server's log, in order.

    Args:
        arrivals: The arrivals.
        origins: The server's origins, by name.

    Returns:
        The time of each arrival, its origin, method, target, and range,
        sorted.
    """
    return sorted(
        (
            (
                arrival.time,
                str(origins[arrival.origin]),
                arrival.method,
                arrival.target,
                arrival.header("Range"),
            )
            for arrival in arrivals
        ),
        key=lambda found: (*found[:4], found[4] or ""),
    )


def red_stretch(script: Script, arrivals: Iterable[Arrival]) -> tuple[float, float]:
    """Return the server's interval from its first Red answer to its last.

    Args:
        script: The scenario.
        arrivals: A run's arrivals.

    Returns:
        The times of the first and the last arrival answered Red.
    """
    times = [
        arrival.time for arrival in arrivals if script.file_of(arrival).kind is Kind.RED
    ]
    return min(times), max(times)


def status_of(step: Step) -> int | None:
    """Return the status that a step answers with.

    Args:
        step: The step.

    Returns:
        A reply's status, 200 for a file, and `None` for a step that answers
        with no status, such as a reset.
    """
    if isinstance(step, Reply):
        return step.status
    if isinstance(step, File):
        return 200
    return None


@dataclass(frozen=True, slots=True)
class Asked:
    """A request as the server's log shows it, with what answered it.

    Attributes:
        origin: The name of the origin that it arrived at.
        target: Its target.
        if_none_match: Its `If-None-Match` header, or `None`.
        byte_range: Its `Range` header, or `None`.
        status: The status that the scenario answered it with, or `None`.
        body_sent: How many body bytes the server sent.
    """

    origin: str
    target: str
    if_none_match: str | None
    byte_range: str | None
    status: int | None
    body_sent: int


def asked_by_file(
    script: Script, arrivals: Iterable[Arrival]
) -> dict[int, list[Asked]]:
    """Return what a run asked the server for each file, in order.

    Args:
        script: The scenario.
        arrivals: The run's arrivals.

    Returns:
        Each file's requests, by its index.
    """
    asked: dict[int, list[Asked]] = {planned.index: [] for planned in script.files}
    for arrival in arrivals:
        asked[script.file_of(arrival).index].append(
            Asked(
                origin=arrival.origin,
                target=arrival.target,
                if_none_match=arrival.header("If-None-Match"),
                byte_range=arrival.header("Range"),
                status=status_of(script.step_of(arrival)),
                body_sent=arrival.body_sent,
            )
        )
    return asked


def stored_blobs(location: Path) -> list[str]:
    """Return the name of every file under the store's blobs.

    Args:
        location: The store's root.

    Returns:
        The names, sorted.
    """
    return sorted(path.name for path in (location / BLOBS).glob("*/*/*"))


def check_journal(ran: Ran) -> None:
    """Check a run's journal file against its run and its list sink.

    Args:
        ran: The run.
    """
    assert ran.header == JournalHeader(
        format_version=FORMAT_VERSION,
        run_id=ran.run_id,
        provsnap_version=provsnap.__version__,
    )
    assert ran.logged == ran.events
    assert isinstance(ran.events[0], OpenedEvent)
    assert isinstance(ran.events[-1], ClosedEvent)


def check_at_rest(scene: Scene, ran: Ran) -> None:
    """Check the store once a run has closed, and that nothing of the run lives on.

    Args:
        scene: What the runs share.
        ran: The run.
    """
    assert check_store(scene.location, root_created=True) == []
    assert list((scene.location / TMP).iterdir()) == []
    assert ran.notices == ()
    before_tasks, after_tasks = ran.tasks
    assert after_tasks <= before_tasks
    before_sockets, after_sockets = ran.sockets
    assert after_sockets == before_sockets
    assert ran.threads == ()


def check_rate(
    scene: Scene,
    ran: Ran,
    *,
    busiest: float,
    red: tuple[float, float] | None = None,
) -> None:
    """Check that the journal and the server's log agree, and that the rate held.

    Args:
        scene: What the runs share.
        ran: The run.
        busiest: The requests in the run's busiest second: the group's rate
            for a run that reaches it, which no second may exceed.
        red: The run's Red stretch, if it had one, whose busiest second holds
            the rate at Red.
    """
    requests = sent(ran.logged)
    assert requests == arrived(ran.arrivals, scene.origins)
    assert busiest <= scene.group.rate
    at_red = min(scene.group.rate, scene.group.numbers.rate_at_red)
    for times in (
        [request[0] for request in requests],
        [arrival.time for arrival in ran.arrivals],
    ):
        assert most_in_window(times) == busiest
        if red is not None:
            assert most_in_window(times, within=red) == at_red


no_thread_outlives = thread_fixture()


def check_blobs(scene: Scene) -> None:
    """Check that the store holds one blob for each file, named by its digest.

    Args:
        scene: What the runs share.
    """
    files = scene.script.files
    assert len({planned.digest for planned in files}) == FILE_COUNT
    assert stored_blobs(scene.location) == sorted(
        planned.digest.removeprefix("sha256:") for planned in files
    )


def check_first(scene: Scene, first: Ran, fetched: Mapping[int, Kept]) -> None:
    """Check the first run, which fetched every file into a fresh store.

    Args:
        scene: What the runs share.
        first: The run.
        fetched: Each download's outcome, by the file's index.
    """
    files = scene.script.files
    assert {index: kept.stored for index, kept in fetched.items()} == {
        planned.index: Promoted(blob=record(planned), healed=False) for planned in files
    }
    assert all(isinstance(kept.answer, Downloaded) for kept in fetched.values())
    check_blobs(scene)
    check_journal(first)
    check_rate(
        scene,
        first,
        busiest=scene.group.rate,
        red=red_stretch(scene.script, first.arrivals),
    )
    check_at_rest(scene, first)


def check_second(scene: Scene, second: Ran, read: Mapping[int, ReadBack]) -> None:
    """Check the second run, which read every blob back and sent nothing.

    Args:
        scene: What the runs share.
        second: The run.
        read: Each blob read back, by the file's index.
    """
    assert read == {
        planned.index: ReadBack(
            found=record(planned), digest=planned.digest, size=len(planned.content)
        )
        for planned in scene.script.files
    }
    assert second.arrivals == ()
    assert [
        event
        for event in second.events
        if isinstance(event, AttemptEvent | HopEvent | WaitEvent)
    ] == []
    check_blobs(scene)
    check_journal(second)
    check_rate(scene, second, busiest=0)
    check_at_rest(scene, second)


def check_third(
    scene: Scene, first: Ran, third: Ran, revalidations: Mapping[int, Kept]
) -> None:
    """Check the third run, which revalidated every stored file.

    Each file but the redirected one is revalidated with its ETag and
    answered 304 with no body byte. The redirected file is sent no
    `If-None-Match`: it follows its hops as in the first run, receives its
    body once and whole, and keeps its blob.

    Args:
        scene: What the runs share.
        first: The first run.
        third: The third run.
        revalidations: Each download's outcome in the third run, by the
            file's index.
    """
    script = scene.script
    files = script.files
    hopped = next(planned for planned in files if planned.kind is HOPS)
    etags = {
        index: served_etag(route.steps)
        for route, index in zip(script.scenario.routes, script.owners, strict=True)
        if files[index].kind is not HOPS
    }
    others = {
        index: kept for index, kept in revalidations.items() if index != hopped.index
    }
    assert others == {
        index: Kept(NotModified(etag=etag, attempts=1), record(files[index]))
        for index, etag in etags.items()
    }
    asked = asked_by_file(script, third.arrivals)
    assert {
        index: found for index, found in asked.items() if index != hopped.index
    } == {
        index: [Asked(FILES, files[index].target, etag, None, NOT_MODIFIED, 0)]
        for index, etag in etags.items()
    }
    assert len(third.arrivals) == FILE_COUNT + len(HOP_STATUSES)
    responses = [
        (event.status, event.body_bytes)
        for event in third.events
        if isinstance(event, AttemptEvent | HopEvent)
    ]
    assert sum(status == NOT_MODIFIED for status, _ in responses) == len(etags)
    assert sum(count for _, count in responses) == len(hopped.content)

    hops = asked_by_file(script, first.arrivals)[hopped.index]
    assert [found.status for found in hops] == [*HOP_STATUSES, 200]
    assert hops[-1].body_sent == len(hopped.content)
    assert {(found.if_none_match, found.byte_range) for found in hops} == {(None, None)}
    assert asked[hopped.index] == hops
    again = revalidations[hopped.index]
    assert isinstance(again.answer, Downloaded)
    assert (again.answer.raw_sha256, again.answer.restarts) == (hopped.digest, 0)
    assert again.stored == Promoted(blob=record(hopped), healed=False)
    check_blobs(scene)
    check_journal(third)
    check_rate(scene, third, busiest=scene.group.rate)
    check_at_rest(scene, third)


@pytest.mark.usefixtures("no_thread_outlives")
async def test_a_thousand_files_are_stored_reused_and_revalidated(
    fault_certificates: Certificates, tmp_path: Path
) -> None:
    """Every check of the store's exit scenario, on its three runs."""
    script = store_script()
    clock = FakeClock()
    with FaultServer(script.scenario, fault_certificates, clock=clock) as server:
        origins = origins_of(
            {name: server.port(name) for name in script.scenario.names}
        )
        group = pubchem_shaped(
            Host(
                host=origin.host,
                port=origin.port,
                kind=HostKind.FILE,
                resume=ResumeRule.STRONG_ETAG,
            )
            for origin in origins.values()
        )
        scene = Scene(
            script=script,
            server=server,
            clock=clock,
            certificates=fault_certificates,
            base=tmp_path,
            source=random.Random(NAMES_SEED),  # noqa: S311 - names of a test's store, not secrets
            origins=origins,
            group=group,
        )

        # The first run fetches every file whole into a fresh store.
        fetched: dict[int, Kept] = {}
        first = await run_once(scene, fetching(scene, fetched))
        check_first(scene, first, fetched)

        # The second run finds each file by the content digest that the first
        # run stored, reads it back through the hashing reader, and sends
        # nothing.
        contents = {
            index: kept.stored.blob.content_sha256
            for index, kept in fetched.items()
            if isinstance(kept.stored, Promoted)
        }
        read: dict[int, ReadBack] = {}
        second = await run_once(scene, reading(scene, contents, read))
        check_second(scene, second, read)

        # The third run, given no digest, revalidates each stored file.
        revalidations: dict[int, Kept] = {}
        third = await run_once(scene, fetching(scene, revalidations))
        check_third(scene, first, third, revalidations)

    # Each run kept its own journal.
    assert sorted(path.name for path in (scene.location / RUNS).iterdir()) == sorted(
        ran.run_id for ran in (first, second, third)
    )

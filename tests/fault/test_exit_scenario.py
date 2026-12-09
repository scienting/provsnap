# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The exit scenario of the network edge: a thousand files from the fault server.

The real transport, the polite client, and the download fetch 1,000 files of
about 50 MiB in all from the fault server, through a pool of 4 workers, under
the fake clock (ADR 0052). The policy is shaped as PubChem's: its rate of 4
requests a second, its connections, its throttling header, and its numbers,
for two file hosts of the fault server that resume with a strong ETag
(ADR 0033, ADR 0060, ADR 0064). The stored time is kept in a host-lock file
of a directory of the test's own (ADR 0063).

One seed scripts the run: the size and the bytes of each file, where each
body that is cut short breaks off, and the jitter of every backoff. The
faults are those that the exit criterion lists: a 429 with each form of
`Retry-After` and one without, a 503 with an HTML body, bodies cut short,
connections reset once the request is read, and one chain of hops. A stretch
of Yellow and a stretch of Red come too, and two restarts that the server
causes by answering a range with the whole file. The faults lie far apart,
so no five failed attempts of the group come without a success between them,
and the breaker stays shut. The script is `fault.harness.exit_script`, since
the store's tests fetch the same files.

The server's arrival log is the independent witness. The fake clock stamps
it, and time stands still from a request's admission until its response has
been handled, so each arrival's time is the virtual time of its admission.
The test asserts, from that log and from the client's events alike:

- Every file's digest and size are the server's own.
- No half-open window of one second holds more than the group's rate, and
  none that lies wholly inside the Red stretch, the server's interval from
  its first Red answer to its last, more than the rate at Red.
- The requests of the Yellow stretch are admitted at the same interval as
  those before it, and the stretch lies outside the window after any pause.
- No request arrives during a pause, and in the window after each pause no
  half-open second holds more than the halved rate.
- The events and the log agree request for request: the same times,
  origins, methods, targets, and ranges.
- Each body cut short is continued by a range from the byte that the sink
  held, and the server serves no byte of a file twice, except after a
  restart that it caused.
- The last event is `closed`, and no task, thread, or socket outlives the
  run. Anyio's worker threads are waited for, and trio's idle cached workers
  are left out, since trio keeps them for later calls.

The jitter draws whole sixty-fourths of its bound, so every time of the run is
exact in binary and in microseconds, and no window's count turns on how a
float was rounded. One scenario gives one timeline, on asyncio and on trio, in
every run.
"""

import itertools
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import anyio
import pytest

from fakes.clock import START_WALL, FakeClock
from fakes.partial import InMemoryPartial, ReadBack
from fakes.sinks import ListSink
from fault.harness import (
    CUT_SHORT,
    DEADLINE,
    FILE_COUNT,
    FILES,
    HOP_STATUSES,
    LARGEST,
    PAUSING,
    PLACES,
    SEED,
    STATED_DATE,
    STATED_DELAY,
    Draws,
    Kind,
    Planned,
    Script,
    exit_script,
    most_in_window,
    open_sockets,
    origins_of,
    pubchem_shaped,
    run_pool,
    thread_fixture,
)
from fault.scenarios import File, RangeMode, Reply
from fault.server import Arrival, Certificates, FaultServer
from provsnap._net.client import PoliteClient
from provsnap._net.download import download
from provsnap._net.events import (
    AttemptEvent,
    ClosedEvent,
    HopEvent,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
    ThrottleStatus,
)
from provsnap._net.hostlock import HostLockFiles
from provsnap._net.limiter import Politeness
from provsnap._net.policy import (
    DEFAULT,
    MIB,
    GroupPolicy,
    Host,
    HostKind,
    PolicyTable,
    ResumeRule,
)
from provsnap._net.transport import HttpTransport
from provsnap._ports import Method, Request, ResponseClass

pytestmark = pytest.mark.anyio

BEFORE_YELLOW = 40
"""How many requests before the Yellow stretch show the interval it keeps."""

EXTRA_REQUESTS: Mapping[Kind, int] = {
    **dict.fromkeys(CUT_SHORT, 1),
    Kind.RESET: 1,
    **dict.fromkeys(PAUSING, 1),
    Kind.HOPS: len(HOP_STATUSES),
}
"""How many requests each kind sends beyond the one for its file."""


@dataclass(frozen=True, slots=True)
class Fetched:
    """What one download returned, and what its sink saw.

    Attributes:
        digest: The digest it reported.
        size: The size it reported.
        restarts: How many times it started the file over.
        resumed_from: The byte count that the sink held at each resume.
    """

    digest: str
    size: int
    restarts: int
    resumed_from: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Run:
    """What one run of the scenario left behind.

    Attributes:
        group: The policy of the limit group.
        origins: The origin of each of the server's origins, by name, as an
            event writes it.
        fetched: What each download returned, by the file's index.
        events: Every event of the client, in order.
        arrivals: The server's arrival log, in order.
        tasks: The tasks that were running before the run and after it.
        sockets: The sockets that the process held before the run and after
            it.
    """

    group: GroupPolicy
    origins: Mapping[str, str]
    fetched: Mapping[int, Fetched]
    events: tuple[NetEvent, ...]
    arrivals: tuple[Arrival, ...]
    tasks: tuple[frozenset[int], frozenset[int]]
    sockets: tuple[int, int]


def _tasks() -> frozenset[int]:
    return frozenset(task.id for task in anyio.get_running_tasks())


async def run_script(script: Script, certificates: Certificates, locks: Path) -> Run:
    """Run the scenario, and collect what the checks read.

    Args:
        script: The scenario and its files.
        certificates: The session's certificates; the transport trusts their
            authority through its added bundle.
        locks: An empty directory for the host-lock files.

    Returns:
        What the run left behind.
    """
    tasks = _tasks()
    sockets = open_sockets()
    clock = FakeClock()
    sink = ListSink()
    fetched: dict[int, Fetched] = {}
    with FaultServer(script.scenario, certificates, clock=clock) as server:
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
        policies = PolicyTable(groups=(group,), default=DEFAULT)
        async with HttpTransport(
            origins.values(),
            environ={},
            policies=policies,
            ca_bundle=certificates.authority,
        ) as transport:
            client = PoliteClient(
                transport,
                origins=origins.values(),
                policies=policies,
                politeness=Politeness(),
                stored=HostLockFiles(locks),
                clock=clock,
                source=Draws(SEED),
                sink=sink,
                info=transport.info,
            )
            async with client:

                async def fetch(planned: Planned) -> None:
                    partial = InMemoryPartial()
                    request = Request(
                        method=Method.GET,
                        url=f"{origins[FILES]}{planned.target}",
                        response_class=ResponseClass.FILE,
                        deadline=DEADLINE,
                    )
                    result = await download(
                        client, request, policy=group, sink=partial, limit=LARGEST
                    )
                    partial.promote(result)
                    fetched[planned.index] = Fetched(
                        digest=result.raw_sha256,
                        size=result.size,
                        restarts=result.restarts,
                        resumed_from=tuple(
                            call.size
                            for call in partial.calls
                            if isinstance(call, ReadBack)
                        ),
                    )

                await run_pool(clock, group, script.files, fetch)
    return Run(
        group=group,
        origins={name: str(origin) for name, origin in origins.items()},
        fetched=fetched,
        events=sink.events,
        arrivals=server.arrivals,
        tasks=(tasks, _tasks()),
        sockets=(sockets, open_sockets()),
    )


@dataclass(frozen=True, slots=True)
class Pause:
    """A pause that a response drew, as the server's log and the policy give it.

    Attributes:
        at: The time of the arrival whose answer drew it.
        length: Its length, in seconds.
    """

    at: float
    length: float

    @property
    def end(self) -> float:
        """When it ends."""
        return self.at + self.length


def expected_pause(group: GroupPolicy, kind: Kind, at: float) -> float:
    """Return the length of the pause that a first 429 or 503 draws.

    Each lies far from any other, so each is the first of its kind in a row,
    and its schedule starts at its first pause (ADR 0064).

    Args:
        group: The group's policy.
        kind: The kind of the file whose first answer drew it.
        at: The time of that answer.

    Returns:
        The length, in seconds.
    """
    numbers = group.numbers
    if kind is Kind.UNAVAILABLE:
        return max(numbers.shortest_pause, numbers.pause_after_503)
    drawn = [numbers.pause_after_429]
    if kind is Kind.THROTTLED_DELAY:
        drawn.append(STATED_DELAY)
    if kind is Kind.THROTTLED_DATE:
        # The date is the answer's wall time and the stated seconds, rounded
        # down to the second, as an HTTP date is.
        wall = START_WALL + timedelta(seconds=at)
        date = (wall + timedelta(seconds=STATED_DATE)).replace(microsecond=0)
        drawn.append((date - wall).total_seconds())
    return max(numbers.shortest_pause, *drawn)


def pauses_of(script: Script, run: Run) -> tuple[Pause, ...]:
    """Return every pause of the run, from the server's log and the policy.

    Args:
        script: The scenario.
        run: The run.

    Returns:
        The pauses, in order.
    """
    return tuple(
        Pause(arrival.time, expected_pause(run.group, planned.kind, arrival.time))
        for arrival in run.arrivals
        if (planned := script.file_of(arrival)).kind in PAUSING
        and isinstance(script.step_of(arrival), Reply)
    )


def stretch_of(script: Script, run: Run, kind: Kind) -> tuple[float, float]:
    """Return the server's interval from its first answer of a status to its last.

    Args:
        script: The scenario.
        run: The run.
        kind: `Kind.YELLOW` or `Kind.RED`.

    Returns:
        The times of the first and the last arrival answered with it.
    """
    times = [
        arrival.time for arrival in run.arrivals if script.file_of(arrival).kind is kind
    ]
    return min(times), max(times)


type Sent = tuple[float, str, str, str, str | None]
"""A request as the checks compare it: its time, origin, method, target, and
range, if it asked for one."""


def _in_order(requests: Iterable[Sent]) -> list[Sent]:
    # By time, and then by what tells two requests of one time apart, a
    # missing range before any.
    return sorted(requests, key=lambda found: (*found[:4], found[4] or ""))


def sent(run: Run) -> list[Sent]:
    """Return each request that the client's events record, by time.

    Args:
        run: The run.

    Returns:
        The time of its admission, its origin, method, target, and range.
    """
    return _in_order(
        (
            event.monotonic,
            event.origin,
            str(event.method),
            str(event.target),
            event.byte_range,
        )
        for event in run.events
        if isinstance(event, AttemptEvent | HopEvent)
    )


def arrived(run: Run) -> list[Sent]:
    """Return each request of the server's log, by time.

    Args:
        run: The run.

    Returns:
        The time of its arrival, its origin, method, target, and range.
    """
    return _in_order(
        (
            arrival.time,
            run.origins[arrival.origin],
            arrival.method,
            arrival.target,
            arrival.header("Range"),
        )
        for arrival in run.arrivals
    )


@dataclass(frozen=True, slots=True)
class Served:
    """The bytes of a file that one answer served.

    Attributes:
        asked: The first byte of the range that the request asked for, or
            `None` for a request without a range.
        start: The first byte served: 0 when the answer was the whole file.
        count: How many bytes were served.
        whole: Whether the answer served every byte that it declared.
    """

    asked: int | None
    start: int
    count: int
    whole: bool


def served(script: Script, arrival: Arrival) -> Served | None:
    """Read what an answer served of its file, from the server's log.

    Args:
        script: The scenario.
        arrival: An arrival.

    Returns:
        What it served, or `None` for an answer that served none of the
        file's bytes: a 429, a 503, a reset, or a hop.
    """
    step = script.step_of(arrival)
    if not isinstance(step, File):
        return None
    requested = arrival.header("Range")
    asked = (
        None
        if requested is None
        else int(requested.removeprefix("bytes=").removesuffix("-"))
    )
    # The server answers a range from a byte to the file's end with a 206,
    # unless it ignores ranges or `If-Range` names another validator; then it
    # answers with the whole file.
    start = (
        0
        if asked is None
        or step.ranges is RangeMode.IGNORE
        or arrival.header("If-Range") != step.etag
        else asked
    )
    return Served(
        asked=asked,
        start=start,
        count=arrival.body_sent,
        whole=arrival.body_sent == len(step.content) - start,
    )


@dataclass(frozen=True, slots=True)
class Bytes:
    """What the server served of one file, read off its log.

    Attributes:
        resumes: The byte at which each range request started.
        restarts: How many ranges the server answered with the whole file.
        problems: Each byte served twice, and each body cut short that no
            range from the byte held continued.
    """

    resumes: tuple[int, ...]
    restarts: int
    problems: tuple[str, ...]


def bytes_of(script: Script, run: Run, planned: Planned) -> Bytes:
    """Follow the bytes of one file through the server's log.

    Args:
        script: The scenario.
        run: The run.
        planned: The file.

    Returns:
        Its resumes, the restarts that the server caused, and any problem.
    """
    held = 0
    resumes: list[int] = []
    restarts = 0
    problems: list[str] = []
    cut_short = False
    for arrival in run.arrivals:
        if script.file_of(arrival) is not planned:
            continue
        found = served(script, arrival)
        if found is None:
            continue
        if cut_short and found.asked != held:
            problems.append(
                f"{planned.target}: a body cut short at byte {held} was followed by"
                f" a request for {arrival.header('Range')}"
            )
        if found.asked is not None:
            resumes.append(found.asked)
        if found.start == 0:
            # A whole file again is a restart that the server caused only
            # when it answered a range with it.
            if held and found.asked is None:
                problems.append(f"{planned.target}: {held} bytes served again")
            restarts += found.asked is not None
            held = found.count
        elif found.start != held:
            problems.append(
                f"{planned.target}: a range from byte {found.start} after {held} bytes"
            )
        else:
            held += found.count
        cut_short = not found.whole
    if held != len(planned.content):
        problems.append(f"{planned.target}: {held} of {len(planned.content)} served")
    return Bytes(tuple(resumes), restarts, tuple(problems))


no_thread_outlives = thread_fixture()


def test_the_script_is_the_one_the_criterion_asks_for() -> None:
    """A thousand files of about 50 MiB, with each fault in its place."""
    scripted = exit_script()
    total = sum(len(planned.content) for planned in scripted.files)
    assert len(scripted.files) == FILE_COUNT
    assert abs(total - 50 * MIB) < MIB
    kinds = {planned.kind for planned in scripted.files}
    assert kinds == set(Kind)
    places = [
        planned.index for planned in scripted.files if planned.kind is not Kind.PLAIN
    ]
    yellow = [index for index in places if PLACES[index] is Kind.YELLOW]
    assert all(
        index not in places for index in range(yellow[0] - BEFORE_YELLOW, yellow[0])
    )
    first_pause = min(index for index in places if PLACES[index] in PAUSING)
    assert yellow[-1] < first_pause


@pytest.mark.usefixtures("no_thread_outlives")
async def test_a_thousand_files_arrive_whole_and_politely(
    fault_certificates: Certificates, tmp_path: Path
) -> None:
    """Every check of the exit scenario, on one run of it."""
    scripted = exit_script()
    run = await run_script(scripted, fault_certificates, tmp_path / "host-locks")
    group = run.group
    numbers = group.numbers

    # Every file whole, as the server holds it.
    assert {
        index: (fetched.digest, fetched.size) for index, fetched in run.fetched.items()
    } == {
        planned.index: (planned.digest, len(planned.content))
        for planned in scripted.files
    }

    # The events and the log agree, request for request.
    requests = sent(run)
    assert requests == arrived(run)
    extra = sum(EXTRA_REQUESTS.get(planned.kind, 0) for planned in scripted.files)
    assert len(requests) == FILE_COUNT + extra
    logs = {
        "events": [request[0] for request in requests],
        "arrivals": [arrival.time for arrival in run.arrivals],
    }

    # The rate, at most and at Red.
    interval = 1 / group.rate
    red = stretch_of(scripted, run, Kind.RED)
    for times in logs.values():
        assert most_in_window(times) == group.rate
        assert most_in_window(times, within=red) == min(group.rate, numbers.rate_at_red)

    # Each pause, and the halved rate after it.
    pauses = pauses_of(scripted, run)
    assert len(pauses) == len([p for p in scripted.files if p.kind in PAUSING])
    assert [
        (event.monotonic, event.pause)
        for event in run.events
        if isinstance(event, ThrottleEvent) and event.pause is not None
    ] == [(pause.at, pause.length) for pause in pauses]
    halved = group.rate * numbers.rate_after_pause
    for pause in pauses:
        after = (pause.end, pause.end + numbers.recent_window)
        for times in logs.values():
            assert [time for time in times if pause.at < time < pause.end] == []
            assert most_in_window(times, within=after) == halved

    # Yellow keeps the interval of the requests before it, well away from any
    # pause and from Red.
    first, last = stretch_of(scripted, run, Kind.YELLOW)
    for pause in pauses:
        assert last < pause.at or first > pause.end + numbers.recent_window
    assert last < red[0]
    for times in logs.values():
        ordered = sorted(times)
        start = ordered.index(first) - BEFORE_YELLOW
        span = [time for time in ordered[start:] if time <= last]
        assert {later - earlier for earlier, later in itertools.pairwise(span)} == {
            interval
        }

    # The client read Yellow and Red where the server sent them, and recorded
    # each change as it came, so Yellow was read and the rate held.
    kinds = {planned.target: planned.kind for planned in scripted.files}
    read = [
        (kinds.get(str(event.target)), event.throttling)
        for event in run.events
        if isinstance(event, AttemptEvent)
    ]
    for kind, status in (
        (Kind.YELLOW, ThrottleStatus.YELLOW),
        (Kind.RED, ThrottleStatus.RED),
    ):
        files = [planned for planned in scripted.files if planned.kind is kind]
        assert [reading for found, reading in read if found is kind] == [status] * len(
            files
        )
    changes = [
        (event.monotonic, event.status)
        for event in run.events
        if isinstance(event, ThrottleEvent) and event.pause is None
    ]
    assert (first, ThrottleStatus.YELLOW) in changes
    assert (red[0], ThrottleStatus.RED) in changes

    # Each body cut short was continued from the byte held, and no byte was
    # served twice but after a restart that the server caused.
    followed = {
        planned.index: bytes_of(scripted, run, planned) for planned in scripted.files
    }
    assert [problem for found in followed.values() for problem in found.problems] == []
    assert {
        index: (found.resumes, found.restarts) for index, found in followed.items()
    } == {
        index: (fetched.resumed_from, fetched.restarts)
        for index, fetched in run.fetched.items()
    }
    restarts = sum(found.restarts for found in followed.values())
    assert restarts == len(
        [p for p in scripted.files if p.kind in {Kind.RANGE_IGNORED, Kind.ETAG_CHANGED}]
    )

    # The client opened and closed, and nothing of the run is left running.
    assert isinstance(run.events[0], OpenedEvent)
    assert isinstance(run.events[-1], ClosedEvent)
    before_tasks, after_tasks = run.tasks
    assert after_tasks <= before_tasks
    before_sockets, after_sockets = run.sockets
    assert after_sockets == before_sockets

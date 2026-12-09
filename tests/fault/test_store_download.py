# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Downloads into the store, through the real transport and the polite client.

Each test composes its runs as the engine will: one store, one journal, and
one network client per run, with the fault server on the other end. The
download writes each file into the store's partial file, which the store
promotes only once the download returned it whole (ADR 0037). A body cut
short resumes from the byte that the partial file holds, within a call or
in the next run after a failed one, and only from the URL that began it
(ADR 0075). A file promoted from its request's own URL with a strong ETag is
revalidated by the next run with `If-None-Match`, and a 304 that states that
ETag downloads nothing (ADR 0077). Free space is checked before the first
request and at each file's head (ADR 0076). Every wait of the client runs on
the fake clock, and the server's log witnesses each request.
"""

import contextlib
import os
import random
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.disk import ScriptedDisk
from fakes.stored_time import InMemoryStoredTime
from fault.harness import StartServer, origins_of, policy_table, run_scenario
from fault.scenarios import (
    Drop,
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
    weak_etag,
)
from fault.server import Arrival, Certificates, FaultServer
from provsnap._core.canonical import digest
from provsnap._net.client import PoliteClient
from provsnap._net.download import Downloaded, download
from provsnap._net.errors import NetworkError, RetriesExhaustedError
from provsnap._net.events import EVENTS, AttemptEvent, ClosedEvent
from provsnap._net.limiter import Politeness
from provsnap._net.policy import GroupPolicy
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    MAX_ATTEMPTS,
    BlobRecord,
    Method,
    NotModified,
    Promoted,
    Request,
    ResponseClass,
)
from provsnap._store.disk import Access, Disk, SystemDisk
from provsnap._store.errors import BlobMismatchError, NoSpaceError
from provsnap._store.layout import HOME_VARIABLE, TMP, blob_path, journal_path
from provsnap._store.store import RunOptions, RunStore, open_run
from storecheck import Temporary, check_store

pytestmark = pytest.mark.anyio

SEED = 20261203
TARGET = "/files/f.bin"
MOVED = "/files/moved/f.bin"
FIRST = "/files/v1/f.bin"
SECOND = "/files/v2/f.bin"
CONTENT = seeded_bytes("a file for the store", 5000)
CHANGED = seeded_bytes("the file for the store, changed", len(CONTENT))
ETAG = strong_etag("s1")
CHANGED_ETAG = strong_etag("s2")
CUT = 1700
"""Where a body cut short breaks off."""

DEADLINE = 120.0
LIMIT = 1 << 20


class _Steady:
    """A random source that always draws the middle of its range."""

    def random(self) -> float:
        return 0.5


def _cut(content: bytes = CONTENT, etag: str | None = ETAG) -> File:
    return File(content, etag=etag, send=CUT, end=End.CLOSE)


def _scenario(*steps: Step, more: tuple[Route, ...] = ()) -> Scenario:
    return Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", TARGET, steps), *more),
    )


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
    certificates: Certificates
    source: random.Random = field(default_factory=lambda: random.Random(SEED))  # noqa: S311 - names, not secrets

    @property
    def location(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def blob(self, raw_sha256: str) -> Path:
        """Give the path of a blob's file.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            The path.
        """
        return self.location / blob_path(raw_sha256)

    def check(self, *temporaries: Temporary) -> None:
        """Check the store at rest with the store checker, its independent witness.

        Args:
            *temporaries: The kinds of temporary file that may remain.
        """
        assert (
            check_store(self.location, temporaries=temporaries, root_created=True) == []
        )


@dataclass
class Composed:
    """One run, composed as the engine will compose it.

    Attributes:
        run: The run's store.
        client: The run's one network client, whose sink is the journal's.
        policy: The policy of the file host's limit group.
        clock: The fake clock that the client waits on.
        origin: The file host.
    """

    run: RunStore
    client: PoliteClient
    policy: GroupPolicy
    clock: FakeClock
    origin: UrlOrigin

    def request(self, target: str = TARGET, attempts: int = MAX_ATTEMPTS) -> Request:
        """Make the request of a file.

        Args:
            target: The file's target on the host.
            attempts: The attempts that the call may make.

        Returns:
            The request.
        """
        return Request(
            method=Method.GET,
            url=f"{self.origin}{target}",
            response_class=ResponseClass.FILE,
            attempts_left=attempts,
            deadline=DEADLINE,
        )


@asynccontextmanager
async def composed(
    place: Place, server: FaultServer, disk: Disk | None = None
) -> AsyncGenerator[Composed]:
    """Compose one run: the store, its journal, the real transport, and one client.

    Args:
        place: The store's place.
        server: The fault server.
        disk: The store's disk, the system's by default.

    Yields:
        The run.
    """
    clock = FakeClock()
    origins = origins_of({"main": server.port("main")})
    table = policy_table(origins)
    async with (
        open_run(
            {HOME_VARIABLE: str(place.location)},
            platform="linux",
            home=place.base,
            access=Access(user=os.geteuid()),
            clock=clock,
            source=place.source,
            notice=lambda notice: notice,
            options=RunOptions(disk=disk or SystemDisk()),
        ) as run,
        HttpTransport(
            origins.values(),
            environ={},
            policies=table,
            ca_bundle=place.certificates.authority,
        ) as transport,
    ):
        client = PoliteClient(
            transport,
            origins=origins.values(),
            policies=table,
            politeness=Politeness(),
            stored=InMemoryStoredTime(),
            clock=clock,
            source=_Steady(),
            sink=run.journal.sink,
            info=transport.info,
        )
        async with client:
            yield Composed(
                run, client, table.group_for(origins["main"]), clock, origins["main"]
            )


@dataclass
class Fetched:
    """What one download into the store came to.

    Attributes:
        answer: What the download returned.
        stored: What the store did with it: the promotion, or the stored blob
            that a 304 took.
    """

    answer: Downloaded | NotModified
    stored: Promoted | BlobRecord


async def fetch(
    run: Composed, target: str = TARGET, *, attempts: int = MAX_ATTEMPTS
) -> Fetched:
    """Download one file into the store, as the engine will.

    Args:
        run: The run.
        target: The file's target on the host.
        attempts: The attempts that the call may make.

    Returns:
        What the download returned, and what the store did with it.
    """
    request = run.request(target, attempts)
    url = parse_url(request.url, run.policy.origins)
    fetched: list[Fetched] = []

    async def work() -> None:
        blobs = run.run.blobs
        async with blobs.open_download(url, policy=run.policy) as opened:
            answer = await download(
                run.client,
                request,
                policy=run.policy,
                sink=opened.sink,
                limit=LIMIT,
                partial=opened.partial,
                revalidate=opened.etag,
            )
            if isinstance(answer, NotModified):
                stored: Promoted | BlobRecord = await opened.take_stored(answer)
            else:
                stored = await opened.promote(answer)
            fetched.append(Fetched(answer, stored))

    await run_scenario(run.clock, work)
    (one,) = fetched
    return one


async def read(run: Composed, raw_sha256: str) -> bytes:
    """Read a whole blob of the run's store through the hashing reader.

    Args:
        run: The run.
        raw_sha256: The blob's digest string.

    Returns:
        Its bytes.
    """
    async with aclosing(run.run.blobs.read_blob(raw_sha256)) as chunks:
        return b"".join([chunk async for chunk in chunks])


async def fetch_in_a_run(
    place: Place, server: FaultServer, *, attempts: int = MAX_ATTEMPTS
) -> Fetched:
    """Compose a run, download one file into its store, and close the run.

    Args:
        place: The store's place.
        server: The fault server.
        attempts: The attempts that the call may make.

    Returns:
        What the download returned, and what the store did with it.
    """
    async with composed(place, server) as run:
        return await fetch(run, attempts=attempts)


def record(data: bytes) -> BlobRecord:
    """Give the record of a blob that is not gzip.

    Args:
        data: Its bytes.

    Returns:
        The record.
    """
    return BlobRecord(
        raw_sha256=digest(data), size=len(data), content_sha256=digest(data)
    )


def asked(
    arrivals: Sequence[Arrival],
) -> list[tuple[str, str | None, str | None, str | None]]:
    """Give what each request asked for: its target and its validating headers.

    Args:
        arrivals: The server's arrivals.

    Returns:
        Each target, with its `If-None-Match`, `Range`, and `If-Range`.
    """
    return [
        (
            arrival.target,
            arrival.header("If-None-Match"),
            arrival.header("Range"),
            arrival.header("If-Range"),
        )
        for arrival in arrivals
    ]


@pytest.fixture
def place(tmp_path: Path, fault_certificates: Certificates) -> Place:
    """Give each test a store's place of its own.

    Args:
        tmp_path: The test's own directory.
        fault_certificates: The session's certificates.

    Returns:
        The place.
    """
    return Place(tmp_path, fault_certificates)


async def test_a_file_is_stored_and_revalidated_by_the_next_runs(
    place: Place, fault_server: StartServer
) -> None:
    """A stored file is revalidated: a 304 downloads nothing, and a 200 replaces it."""
    server = fault_server(
        _scenario(
            File(CONTENT, etag=ETAG),
            Reply(304, headers=(("ETag", ETAG),)),
            File(CHANGED, etag=CHANGED_ETAG),
        )
    )
    async with composed(place, server) as run:
        first = await fetch(run)
        run_id = run.run.run_id
    assert first.stored == Promoted(blob=record(CONTENT), healed=False)
    async with composed(place, server) as run:
        second = await fetch(run)
    assert second.answer == NotModified(etag=ETAG, attempts=1)
    assert second.stored == record(CONTENT)
    async with composed(place, server) as run:
        third = await fetch(run)
    assert third.stored == Promoted(blob=record(CHANGED), healed=False)
    assert asked(server.arrivals) == [
        (TARGET, None, None, None),
        (TARGET, ETAG, None, None),
        (TARGET, ETAG, None, None),
    ]
    assert server.arrivals[1].body_sent == 0
    assert place.blob(digest(CONTENT)).read_bytes() == CONTENT
    assert place.blob(digest(CHANGED)).read_bytes() == CHANGED
    # The journal's first line is its header, and its last the client's close.
    lines = (place.location / journal_path(run_id)).read_bytes().splitlines()
    events = [EVENTS.validate_json(line) for line in lines[1:]]
    assert sum(isinstance(event, AttemptEvent) for event in events) == 1
    assert isinstance(events[-1], ClosedEvent)
    place.check()


async def test_a_304_that_states_another_etag_is_sent_again_without_the_header(
    place: Place, fault_server: StartServer
) -> None:
    """A 304 that does not state the ETag sent vouches for nothing."""
    server = fault_server(
        _scenario(
            File(CONTENT, etag=ETAG),
            Reply(304, headers=(("ETag", CHANGED_ETAG),)),
            File(CONTENT, etag=ETAG),
        )
    )
    async with composed(place, server) as run:
        await fetch(run)
    async with composed(place, server) as run:
        again = await fetch(run)
    assert again.stored == Promoted(blob=record(CONTENT), healed=False)
    assert asked(server.arrivals) == [
        (TARGET, None, None, None),
        (TARGET, ETAG, None, None),
        (TARGET, None, None, None),
    ]
    place.check()


@pytest.mark.parametrize("kind", ["redirected", "weak"])
async def test_a_redirected_file_or_a_weak_etag_is_fetched_again_whole(
    place: Place, fault_server: StartServer, kind: str
) -> None:
    """No `If-None-Match` is sent for a file behind a redirect or with a weak ETag."""
    if kind == "redirected":
        scenario = _scenario(
            redirect(302, OriginUrl("main", MOVED)),
            more=(Route("main", "GET", MOVED, (File(CONTENT, etag=ETAG),)),),
        )
    else:
        scenario = _scenario(File(CONTENT, etag=weak_etag("w1")))
    server = fault_server(scenario)
    for _ in range(2):
        async with composed(place, server) as run:
            fetched = await fetch(run)
        assert fetched.stored == Promoted(blob=record(CONTENT), healed=False)
    assert all(arrival.header("If-None-Match") is None for arrival in server.arrivals)
    served = MOVED if kind == "redirected" else TARGET
    whole = [
        arrival.body_sent for arrival in server.arrivals if arrival.target == served
    ]
    assert whole == [len(CONTENT)] * 2
    place.check()


async def test_a_body_cut_short_after_a_revalidations_200_resumes_without_the_etag(
    place: Place, fault_server: StartServer
) -> None:
    """Once a 200 has begun the file, its resume carries `If-Range` alone."""
    server = fault_server(
        _scenario(
            File(CONTENT, etag=ETAG),
            _cut(CHANGED, CHANGED_ETAG),
            File(CHANGED, etag=CHANGED_ETAG),
        )
    )
    async with composed(place, server) as run:
        await fetch(run)
    async with composed(place, server) as run:
        resumed = await fetch(run)
    assert resumed.stored == Promoted(blob=record(CHANGED), healed=False)
    assert asked(server.arrivals) == [
        (TARGET, None, None, None),
        (TARGET, ETAG, None, None),
        (TARGET, None, f"bytes={CUT}-", CHANGED_ETAG),
    ]
    place.check()


def a_failed_run() -> contextlib.suppress:
    """Expect a run that a network error ends, as a resume that no attempt is left for.

    Returns:
        A context that passes over that error, inside the groups that end the
        run.
    """
    return contextlib.suppress(NetworkError)


async def test_a_partial_kept_by_a_failed_run_is_resumed_by_the_next(
    place: Place, fault_server: StartServer
) -> None:
    """The next run resumes the kept partial from the byte that it holds.

    The first run's one attempt brings bytes, so it costs nothing, and its
    resume within the call is dropped with no answer, which ends the run.
    """
    server = fault_server(_scenario(_cut(), Drop(), File(CONTENT, etag=ETAG)))
    with a_failed_run():
        async with composed(place, server) as run:
            await fetch(run, attempts=1)
    assert len(list((place.location / TMP).iterdir())) == 1
    place.check(Temporary.PARTIAL)
    async with composed(place, server) as run:
        resumed = await fetch(run)
    assert isinstance(resumed.answer, Downloaded)
    assert (resumed.answer.restarts, resumed.stored) == (
        0,
        Promoted(blob=record(CONTENT), healed=False),
    )
    assert asked(server.arrivals) == [
        (TARGET, None, None, None),
        (TARGET, None, f"bytes={CUT}-", ETAG),
        (TARGET, None, f"bytes={CUT}-", ETAG),
    ]
    assert [arrival.body_sent for arrival in server.arrivals] == [
        CUT,
        0,
        len(CONTENT) - CUT,
    ]
    place.check()


async def test_a_resume_answered_from_another_url_starts_over(
    place: Place, fault_server: StartServer
) -> None:
    """A range answered from another URL with the same ETag and length is no part.

    The first run's resume within its call meets the other URL and ends
    with no attempt left; the next run resumes the kept partial, meets it
    again, and starts the file over.
    """
    other = seeded_bytes("another file of the same length and ETag", len(CONTENT))
    server = fault_server(
        _scenario(
            redirect(302, OriginUrl("main", FIRST)),
            redirect(302, OriginUrl("main", SECOND)),
            more=(
                Route("main", "GET", FIRST, (_cut(),)),
                Route("main", "GET", SECOND, (File(other, etag=ETAG),)),
            ),
        )
    )
    with a_failed_run():
        async with composed(place, server) as run:
            await fetch(run, attempts=1)
    async with composed(place, server) as run:
        fetched = await fetch(run)
    assert isinstance(fetched.answer, Downloaded)
    assert fetched.answer.restarts == 1
    assert fetched.stored == Promoted(blob=record(other), healed=False)
    seconds = [arrival for arrival in server.arrivals if arrival.target == SECOND]
    assert [arrival.header("Range") for arrival in seconds] == [
        f"bytes={CUT}-",
        f"bytes={CUT}-",
        None,
    ]
    place.check()


@pytest.mark.parametrize(
    ("then", "stored"),
    [
        ((File(CHANGED, etag=CHANGED_ETAG),), CHANGED),
        ((File(CONTENT, etag=ETAG, ranges=RangeMode.IGNORE),), CONTENT),
        (
            (
                File(CONTENT, etag=ETAG, content_range="bytes 0-10/5000"),
                File(CONTENT, etag=ETAG),
            ),
            CONTENT,
        ),
    ],
    ids=["changed-etag", "200-to-a-range", "wrong-content-range"],
)
async def test_a_resume_that_cannot_continue_restarts_the_real_partial(
    place: Place, fault_server: StartServer, then: tuple[Step, ...], stored: bytes
) -> None:
    """A resume that cannot continue the partial restarts it, and splices nothing."""
    server = fault_server(_scenario(_cut(), *then))
    async with composed(place, server) as run:
        fetched = await fetch(run)
    assert isinstance(fetched.answer, Downloaded)
    assert fetched.answer.restarts == 1
    assert fetched.stored == Promoted(blob=record(stored), healed=False)
    assert server.arrivals[1].header("Range") == f"bytes={CUT}-"
    place.check()


async def test_a_weak_etag_is_never_resumed(
    place: Place, fault_server: StartServer
) -> None:
    """A body cut short with a weak ETag starts over, with no range asked for."""
    weak = weak_etag("w1")
    server = fault_server(_scenario(_cut(etag=weak), File(CONTENT, etag=weak)))
    async with composed(place, server) as run:
        fetched = await fetch(run)
    assert fetched.stored == Promoted(blob=record(CONTENT), healed=False)
    assert asked(server.arrivals) == [(TARGET, None, None, None)] * 2
    place.check()


async def test_a_resume_that_gains_nothing_fails_and_promotes_nothing(
    place: Place, fault_server: StartServer
) -> None:
    """A resume whose answer brings no byte uses up the call, and nothing is stored."""
    server = fault_server(
        _scenario(_cut(), File(CONTENT, etag=ETAG, ranges=RangeMode.EMPTY))
    )
    origin = origins_of({"main": server.port("main")})["main"]
    message = (
        f'the download of "{origin}{TARGET}" used 2 attempts, and its last resume'
        " gained no byte"
    )
    with pytest.raises(BaseExceptionGroup) as caught:
        await fetch_in_a_run(place, server, attempts=2)
    leaves = [(type(error), str(error)) for error in _leaves(caught.value)]
    assert leaves == [(RetriesExhaustedError, message)]
    assert not place.blob(digest(CONTENT)).exists()
    # The partial could resume, so the failed run keeps it.
    place.check(Temporary.PARTIAL)


async def test_a_run_whose_total_exceeds_the_free_space_sends_nothing(
    place: Place, fault_server: StartServer
) -> None:
    """The preflight refuses a declared total one byte above the free space."""
    server = fault_server(_scenario(File(CONTENT, etag=ETAG)))
    total = 3 * len(CONTENT)
    disk = ScriptedDisk(SystemDisk(), free_space=total - 1)
    message = (
        f"the store's tmp has {total - 1} bytes free, fewer than the {total} bytes"
        " needed"
    )
    async with composed(place, server, disk) as run:
        with raises_exactly(NoSpaceError, message):
            await run.run.blobs.preflight(total)
    assert server.arrivals == ()


async def test_a_file_whose_head_exceeds_the_free_space_writes_no_byte(
    place: Place, fault_server: StartServer
) -> None:
    """A file one byte above the free space fails at its head, before any byte."""
    server = fault_server(_scenario(File(CONTENT, etag=ETAG)))
    disk = ScriptedDisk(SystemDisk(), free_space=len(CONTENT) - 1)
    message = (
        f"the store's tmp has {len(CONTENT) - 1} bytes free, fewer than the"
        f" {len(CONTENT)} bytes needed"
    )
    errors: list[BaseException] = []
    try:
        async with composed(place, server, disk) as run:
            await fetch(run)
    except BaseExceptionGroup as group:
        errors.extend(_leaves(group))
    assert [(type(error), str(error)) for error in errors] == [(NoSpaceError, message)]
    assert len(server.arrivals) == 1
    assert not place.blob(digest(CONTENT)).exists()
    assert list((place.location / TMP).iterdir()) == []
    place.check()


def _leaves(group: BaseExceptionGroup) -> list[BaseException]:
    found: list[BaseException] = []
    for error in group.exceptions:
        if isinstance(error, BaseExceptionGroup):
            found.extend(_leaves(error))
        else:
            found.append(error)
    return found


async def test_a_blob_that_fails_its_read_is_downloaded_whole_and_healed(
    place: Place, fault_server: StartServer
) -> None:
    """A changed byte fails the read after a 304; the next runs heal and check it."""
    server = fault_server(
        _scenario(
            File(CONTENT, etag=ETAG),
            Reply(304, headers=(("ETag", ETAG),)),
            File(CONTENT, etag=ETAG),
            Reply(304, headers=(("ETag", ETAG),)),
        )
    )
    raw = digest(CONTENT)
    async with composed(place, server) as run:
        await fetch(run)
    path = place.blob(raw)
    middle = len(CONTENT) // 2
    flipped = CONTENT[:middle] + bytes([CONTENT[middle] ^ 1]) + CONTENT[middle + 1 :]
    path.chmod(0o600)
    path.write_bytes(flipped)
    path.chmod(0o444)
    message = (
        f"the blob {raw} does not hash to its name: its bytes hash to {digest(flipped)}"
    )
    async with composed(place, server) as run:
        taken = await fetch(run)
        assert taken.stored == record(CONTENT)
        with raises_exactly(BlobMismatchError, message):
            await read(run, raw)
    async with composed(place, server) as run:
        healed = await fetch(run)
    assert healed.stored == Promoted(blob=record(CONTENT), healed=True)
    async with composed(place, server) as run:
        again = await fetch(run)
    assert isinstance(again.answer, NotModified)
    assert [arrival.header("If-None-Match") for arrival in server.arrivals] == [
        None,
        ETAG,
        None,
        ETAG,
    ]
    assert path.read_bytes() == CONTENT
    place.check()

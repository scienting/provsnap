# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Killed runs resume, and runs in several processes share a store and a host.

Each test starts the fault server as a child process on the system's clock.
It runs each run of the store as a child process of its own,
`fault.store_child`, which composes the run as the engine will. The run has
the store that `PROVSNAP_HOME` names, its journal as the sink of one polite
client over the real transport, and the downloads, given no digests. Every
child of a test is given one `HOME` and one `XDG_STATE_HOME`, so that each
finds the same host-lock directory (ADR 0063), and a group whose interval is
short, so that no test waits long. Every child keeps the session's path,
through which it installs the network guard. Every child is waited for with
a bound, and none outlives its test.

**Killed runs resume** (ADR 0037, ADR 0075, ADR 0077).
One seed chooses a subset of the network's exit scenario. It holds plain
files, bodies cut short and continued within their call, a range answered
with the whole file, a file whose ETag changes, and connections reset. It
also holds the one file that comes through a chain of hops. The seed also
chooses where each child is killed with `SIGKILL`, at each point of
`fault.store_child.Point` once. The points are the middle of a body; each
step of a promotion, both ways of its heal included; and each statement of
the catalog's transaction that records a blob. Each child is killed at the
next file that the plan aims at, and the next child runs the subset again,
until one finishes. After the first kill, the file of each point of the
heal gets a file under its blob's name, before its run. A damaged one is
replaced by its promotion (ADR 0072). A whole one, as a run killed after its
rename leaves one, is kept.

Each killed child's last line names its point and the call that the kill
landed on. The test checks it against the point: the step of the disk seam
and the entry of the file's run that it reached, or the statement.
After every kill, the store checker, the store's independent witness, finds
the store as a store at rest must be, but for the damaged files not healed
yet. `tmp/` holds what the kill left: the partial of the body cut short, or
the whole partial of a promotion that had not renamed it. At the end, the
checker finds nothing, every file is in the store whole, with its row, and
the last run's journal ends with `closed`. The fault server's log shows each
request for each file that the plan foretells from where the kills landed:

- Each file that a run promoted before a kill is revalidated by each later
  run with `If-None-Match`, answered 304, and not fetched again.
- The body that a kill cut short continues with a range from the byte that
  its partial held, as the partial was found after the kill.
- A file whose promotion a kill stopped is fetched again whole, and a blob
  that its rename had placed is kept.
- The redirected file is never revalidated, since its ETag is its final
  URL's. Each run fetches it again whole through its hops, and the store
  keeps one blob of it.

**Two runs on one store** fetch the same files at once and leave one blob
for each file, rows that agree with them, and nothing in `tmp/`. They hold
partials of their first file at once, in an order that files fix. The first
run pauses that download once its partial holds a byte, with its row and its
lock. The second, started then, meets that partial when its own download
opens. It leaves the partial alone and makes its own, so it is offered
nothing to resume, and neither appends to the other's: no request asks for a
range (ADR 0075).

**Two runs on two stores** share their group's rate through the host-lock
directory. Merged, the admission times that their two journal files record
are never closer than one interval. The server's log holds each of their
requests, request for request.

**A run started while `gc` holds the store** reports its wait once, waits,
and completes once `gc` lets go (ADR 0080). The child's own lines show the
order: the notice, then a wait on its clock while `gc` holds the store, and
only then the store open.

No verdict rests on how close two requests came on the wall clock, on
scheduling, or on how long anything took: seeds fix the scripts, the kill
points, and the names, and each wait has a hang guard only.
"""

import hashlib
import itertools
import json
import os
import random
import re
import signal
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto
from functools import cache
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from conftest import BACKENDS

from fakes.disk import Hold, ScriptedDisk, Step
from fault.harness import (
    FILES,
    HANG_GUARD,
    HOP_STATUSES,
    MIRROR,
    Kind,
    Planned,
    StartChildServer,
    exit_script,
)
from fault.scenarios import (
    LOCALHOST,
    Drop,
    End,
    File,
    Origin,
    OriginUrl,
    RangeMode,
    Reply,
    Route,
    Scenario,
    redirect,
    strong_etag,
)
from fault.scenarios import Step as Answer
from fault.server import Arrival, Certificates, ChildServer, installs_the_guard
from fault.store_child import (
    GROUP,
    Barrier,
    Config,
    KillAt,
    Overlap,
    Point,
    Running,
    catalog_rows,
    environment,
    started,
)
from provsnap._clock import SystemClock
from provsnap._net.events import (
    EVENTS,
    AttemptEvent,
    ClosedEvent,
    HopEvent,
    NetEvent,
    OpenedEvent,
)
from provsnap._net.hostlock import lock_directory
from provsnap._net.urls import UrlOrigin
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.gc import GRACE_PERIOD
from provsnap._store.layout import BLOBS, TMP, blob_path, journal_path
from provsnap._store.lock import WAIT_NOTICE
from provsnap._store.maintenance import Collected, collect_garbage
from storecheck import Rule, Temporary, Violation, check_store

SEED = "store processes"
"""The one seed of the tests: the subsets, the kill points, where a body
stalls, and every child's names."""

SUBSET: Mapping[Kind, int] = {
    Kind.PLAIN: 16,
    Kind.CUT: 3,
    Kind.RESET: 2,
    Kind.RANGE_IGNORED: 1,
    Kind.ETAG_CHANGED: 1,
    Kind.HOPS: 1,
}
"""How many files of each kind of the network's exit scenario the kill plan
holds. It holds each kind but two: the stretches of a throttling header,
which only a policy shaped as PubChem's reads, and the answers that pause
the group, which would wait on the system's clock. The store's verdicts gain
nothing from either."""

RATE = 50.0
"""The rate of the kill plan's group: an interval of 20 milliseconds."""

SHARED_RATE = 20.0
"""The rate of the group that two runs share: an interval of 50 milliseconds,
as in the network's two-process tests."""

SHARED_FILES = 6
"""How many plain files of the exit scenario two runs fetch at once."""

HEALS = frozenset({Point.HEAL_READ, Point.HEAL_DROP, Point.HEAL_RENAME})
"""The points of a promotion that heals a damaged blob."""

LANDS: Mapping[Point, tuple[str, str]] = {
    Point.LENGTH: ("status", "partial"),
    Point.SECOND_PASS: ("read", "partial"),
    Point.READ_ONLY: ("set_mode", "partial"),
    Point.PARTIAL_SYNC: ("sync", "partial"),
    Point.FAN_OUT: ("make_directory", "fan-out"),
    Point.RENAME: ("rename", "partial"),
    Point.RENAMED: ("rename", "partial"),
    Point.DIRECTORY_SYNC: ("sync", "directory"),
    Point.PARENT_SYNC: ("sync", "parent"),
    Point.KEEP: ("remove", "partial"),
    Point.HEAL_READ: ("open_file", "blob"),
    Point.HEAL_DROP: ("statement", "DELETE FROM revalidations"),
    Point.HEAL_RENAME: ("rename", "partial"),
    Point.BEGIN: ("statement", "BEGIN IMMEDIATE"),
    Point.BLOB_LOOKUP: (
        "statement",
        "SELECT raw_sha256, size, content_sha256 FROM blobs",
    ),
    Point.BLOB_ROW: ("statement", "INSERT INTO blobs"),
    Point.ENCODING_ROW: ("statement", "INSERT INTO encodings"),
    Point.REVALIDATION_ROW: ("statement", "INSERT INTO revalidations"),
    Point.PARTIAL_ROW: ("statement", "DELETE FROM partials"),
    Point.COMMIT: ("statement", "COMMIT"),
    Point.COMMITTED: ("statement", "COMMIT"),
}
"""The call that a kill at each point lands on: the disk seam's step and the
kind of entry it reaches, or the start of the catalog's statement. The
kill comes after the call for the two points just after a step."""

AFTER_THE_CALL = frozenset({Point.RENAMED, Point.COMMITTED})
"""The points whose kill comes once their call has returned."""

PLANTED = HEALS | {Point.KEEP}
"""The points whose file has a file under its blob's name before its run: a
damaged one for a heal, a whole one for the promotion that keeps it."""

GZIP_MAGIC = b"\x1f\x8b"
"""How a gzip file starts; no file of the plan does, so each one's content
digest is its raw digest."""


# The kill plan.


class Left(Enum):
    """What a kill leaves of the file at whose run it lands."""

    PART = auto()
    """A partial that holds the bytes served before the stall, with its row."""

    WHOLE = auto()
    """A whole partial in `tmp/`, with its row, which no download resumes."""

    PLACED = auto()
    """The blob under its name, with no row; the partial's row lost its file."""

    RECORDED = auto()
    """The blob, with its rows."""


LEFT: Mapping[Point, Left] = {
    Point.MID_BODY: Left.PART,
    **dict.fromkeys(
        (
            Point.LENGTH,
            Point.SECOND_PASS,
            Point.READ_ONLY,
            Point.PARTIAL_SYNC,
            Point.FAN_OUT,
            Point.RENAME,
            Point.KEEP,
            *HEALS,
        ),
        Left.WHOLE,
    ),
    **dict.fromkeys(
        (
            Point.RENAMED,
            Point.DIRECTORY_SYNC,
            Point.PARENT_SYNC,
            Point.BEGIN,
            Point.BLOB_LOOKUP,
            Point.BLOB_ROW,
            Point.ENCODING_ROW,
            Point.REVALIDATION_ROW,
            Point.PARTIAL_ROW,
            Point.COMMIT,
        ),
        Left.PLACED,
    ),
    Point.COMMITTED: Left.RECORDED,
}
"""What a kill at each point leaves of its file. A promotion that has not
renamed its partial leaves it whole; one that has, and has not committed its
transaction, leaves the blob in place with no row (ADR 0037)."""


class Visit(Enum):
    """What one run asks of one file, and how the server answers it."""

    FIRST = auto()
    """The file's own first answers, as the exit scenario scripts its kind."""

    HELD = auto()
    """Its first answer, held in the middle of the body."""

    RESUMED = auto()
    """A range from the byte that the partial held, answered with the rest."""

    WHOLE = auto()
    """The whole file again."""

    REVALIDATED = auto()
    """`If-None-Match`, answered 304."""


AFTER: Mapping[Left, Visit] = {
    Left.PART: Visit.RESUMED,
    Left.WHOLE: Visit.WHOLE,
    Left.PLACED: Visit.WHOLE,
    Left.RECORDED: Visit.REVALIDATED,
}
"""What the run after a kill asks of the file that the kill stopped."""


@dataclass(frozen=True, slots=True)
class Aim:
    """A file at whose run a child is killed.

    Attributes:
        child: The number of the child, from 0.
        point: Where it is killed.
        held: For the middle of a body, the bytes served before the stall.
    """

    child: int
    point: Point
    held: int


type Seen = tuple[str, str, str | None, str | None, str | None, int | None]
"""A request as the verdicts compare it: its origin's name, its target, its
`If-None-Match`, `Range`, and `If-Range`, and the bytes of the file that its
answer served, or `None` for a hop."""


@dataclass(frozen=True, slots=True)
class Plan:
    """The subset, in the order each child fetches it, and where each child dies.

    Attributes:
        files: The files.
        aims: Where a child is killed, by the index of the file.
    """

    files: tuple[Planned, ...]
    aims: Mapping[int, Aim]

    @property
    def children(self) -> int:
        """How many children run: one for each kill, and the one that finishes."""
        return len(self.aims) + 1

    @property
    def kills(self) -> tuple[KillAt, ...]:
        """Where each killed child is killed, in the children's order."""
        return tuple(
            KillAt(planned.target, aim.point, aim.held)
            for planned in self.files
            if (aim := self.aims.get(planned.index)) is not None
        )

    def aim(self, planned: Planned) -> Aim | None:
        """Return where a child is killed at a file's run.

        Args:
            planned: The file.

        Returns:
            The aim, or `None` when no child is killed there.
        """
        return self.aims.get(planned.index)

    def first_child(self, planned: Planned) -> int:
        """Return the first child that reaches a file.

        Args:
            planned: The file.

        Returns:
            The first child that is killed at the file or after it, or the
            child that finishes.
        """
        position = self.files.index(planned)
        for later in self.files[position:]:
            aim = self.aim(later)
            if aim is not None:
                return aim.child
        return len(self.aims)

    def visits(self, planned: Planned) -> tuple[Visit, ...]:
        """Return what each child that reaches a file asks of it, in order.

        Args:
            planned: The file.

        Returns:
            One visit for each child from the first that reaches it on.
        """
        count = self.children - self.first_child(planned)
        if planned.kind is Kind.HOPS:
            return (Visit.FIRST,) * count
        aim = self.aim(planned)
        if aim is None:
            return (Visit.FIRST, *(Visit.REVALIDATED,) * (count - 1))
        first = Visit.HELD if aim.point is Point.MID_BODY else Visit.FIRST
        then = AFTER[LEFT[aim.point]]
        return (first, then, *(Visit.REVALIDATED,) * (count - 2))

    def etag(self, planned: Planned) -> str:
        """Return the strong ETag that a file is stored with.

        Args:
            planned: The file.

        Returns:
            The changed ETag of a file whose ETag changes within its first
            call, and its first ETag otherwise.
        """
        if planned.kind is Kind.ETAG_CHANGED and self.visits(planned)[0] is Visit.FIRST:
            return changed_etag(planned)
        return planned.etag


def changed_etag(planned: Planned) -> str:
    """Return the ETag of a file whose ETag changes, after the change.

    Args:
        planned: The file.

    Returns:
        The ETag, as the exit scenario scripts it.
    """
    return strong_etag(f"{planned.index:04d}-changed")


@cache
def kill_plan() -> Plan:
    """Plan the kills from the seed.

    Returns:
        The subset in index order, and one point for each file but the
        redirected file and the last, in the order that the seed shuffles.
    """
    script = exit_script()
    draws = random.Random(SEED)  # noqa: S311 - a test's choices, not secrets
    chosen: list[Planned] = []
    for kind, count in SUBSET.items():
        of_kind = [planned for planned in script.files if planned.kind is kind]
        chosen.extend(draws.sample(of_kind, count))
    files = tuple(sorted(chosen, key=lambda planned: planned.index))
    points = list(Point)
    draws.shuffle(points)
    aimed = [planned for planned in files if planned.kind is not Kind.HOPS]
    aims: dict[int, Aim] = {}
    for child, (planned, point) in enumerate(zip(aimed, points, strict=False)):
        held = 0
        if point is Point.MID_BODY:
            held = draws.randint(1, len(planned.content) - 1)
        aims[planned.index] = Aim(child, point, held)
    return Plan(files, aims)


def hop_chain(planned: Planned) -> list[tuple[str, str]]:
    """Return the requests of the redirected file's chain, as the exit scenario has it.

    Args:
        planned: The redirected file.

    Returns:
        Each request's origin and target, the file's own first.
    """
    return [
        (FILES, planned.target),
        *(
            (MIRROR if hop % 2 else FILES, f"/hops/{planned.index:04d}/{hop}")
            for hop in range(1, len(HOP_STATUSES) + 1)
        ),
    ]


def _answers(plan: Plan, planned: Planned, visit: Visit) -> tuple[Answer, ...]:
    etag, stored = planned.etag, plan.etag(planned)
    whole = File(planned.content, etag=etag)
    cut = File(planned.content, etag=etag, send=planned.cut, end=End.CLOSE)
    match visit:
        case Visit.FIRST:
            return {
                Kind.PLAIN: (whole,),
                Kind.CUT: (cut, whole),
                Kind.RANGE_IGNORED: (
                    cut,
                    File(planned.content, etag=etag, ranges=RangeMode.IGNORE),
                ),
                Kind.ETAG_CHANGED: (cut, File(planned.content, etag=stored)),
                Kind.RESET: (Drop(reset=True), whole),
            }[planned.kind]
        case Visit.HELD:
            aim = plan.aim(planned)
            assert aim is not None
            return (File(planned.content, etag=etag, send=aim.held, end=End.HOLD),)
        case Visit.RESUMED:
            return (whole,)
        case Visit.WHOLE:
            return (File(planned.content, etag=stored),)
        case Visit.REVALIDATED:
            return (Reply(304, headers=(("ETag", stored),)),)


def _first_requests(planned: Planned) -> list[Seen]:
    # The requests of a file's own first answers, as the exit scenario
    # scripts its kind.
    size, target, etag = len(planned.content), planned.target, planned.etag
    plain: Seen = (FILES, target, None, None, None, size)
    if planned.kind is Kind.RESET:
        return [(FILES, target, None, None, None, 0), plain]
    if planned.kind is Kind.PLAIN or planned.cut is None:
        return [plain]
    cut = planned.cut
    rest = size - cut if planned.kind is Kind.CUT else size
    return [
        (FILES, target, None, None, None, cut),
        (FILES, target, None, f"bytes={cut}-", etag, rest),
    ]


def foretold(plan: Plan, planned: Planned, held: Mapping[int, int]) -> list[Seen]:
    """Return each request for a file, in order, as the plan foretells it.

    Args:
        plan: The plan.
        planned: The file.
        held: The bytes that each partial cut short by a kill held after it,
            by the index of its file.

    Returns:
        The requests.
    """
    size, target, etag = len(planned.content), planned.target, planned.etag
    requests: list[Seen] = []
    if planned.kind is Kind.HOPS:
        chain = hop_chain(planned)
        for _ in plan.visits(planned):
            requests.extend(
                (origin, hop, None, None, None, None) for origin, hop in chain[:-1]
            )
            origin, last = chain[-1]
            requests.append((origin, last, None, None, None, size))
        return requests
    for visit in plan.visits(planned):
        match visit:
            case Visit.FIRST:
                requests.extend(_first_requests(planned))
            case Visit.HELD:
                aim = plan.aim(planned)
                assert aim is not None
                requests.append((FILES, target, None, None, None, aim.held))
            case Visit.RESUMED:
                start = held[planned.index]
                requests.append(
                    (FILES, target, None, f"bytes={start}-", etag, size - start)
                )
            case Visit.WHOLE:
                requests.append((FILES, target, None, None, None, size))
            case Visit.REVALIDATED:
                requests.append((FILES, target, plan.etag(planned), None, None, 0))
    return requests


def outcomes(plan: Plan, child: int) -> list[tuple[str, str, str]]:
    """Return what a child says of each file it finishes, as the plan foretells it.

    Args:
        plan: The plan.
        child: The child.

    Returns:
        Each file's target, its outcome, and its digest, in order.
    """
    found: list[tuple[str, str, str]] = []
    for planned in plan.files:
        first = plan.first_child(planned)
        aim = plan.aim(planned)
        if first > child or (aim is not None and aim.child == child):
            continue
        visit = plan.visits(planned)[child - first]
        if visit is Visit.REVALIDATED:
            outcome = "stored"
        elif aim is not None and aim.point in HEALS:
            outcome = "healed"
        else:
            outcome = "promoted"
        found.append((planned.target, outcome, planned.digest))
    return found


@dataclass(frozen=True, slots=True)
class Served:
    """The fault server's scenario for a set of files, and which route serves which.

    Attributes:
        scenario: The scenario.
        owners: The index of the file of each route.
        finals: The routes that serve a file's bytes, which a hop does not.
    """

    scenario: Scenario
    owners: tuple[int, ...]
    finals: frozenset[int]

    def seen(self, arrivals: Sequence[Arrival]) -> dict[int, list[Seen]]:
        """Read each file's requests off the server's log, in order.

        Args:
            arrivals: The log's arrivals.

        Returns:
            Each request, by the index of its file.
        """
        found: dict[int, list[Seen]] = {}
        for arrival in arrivals:
            assert arrival.route is not None, f"the unscripted arrival {arrival.seq}"
            found.setdefault(self.owners[arrival.route], []).append(
                (
                    arrival.origin,
                    arrival.target,
                    arrival.header("If-None-Match"),
                    arrival.header("Range"),
                    arrival.header("If-Range"),
                    arrival.body_sent if arrival.route in self.finals else None,
                )
            )
        return found


def serve(files: Sequence[Planned], answers: Mapping[int, Sequence[Answer]]) -> Served:
    """Script the server's answers to each file, the redirected one through its hops.

    Each route answers exactly the requests scripted for it, and any other
    request is unscripted, which fails the server's check.

    Args:
        files: The files.
        answers: Each file's answers, in order, by its index. The redirected
            file's are those of its last hop's target; each of its hops
            answers as often.

    Returns:
        The scenario, and which route serves which file.
    """
    routes: list[Route] = []
    owners: list[int] = []
    for planned in files:
        steps = tuple(answers[planned.index])
        if planned.kind is Kind.HOPS:
            chain = hop_chain(planned)
            for ((origin, target), onward), status in zip(
                itertools.pairwise(chain), HOP_STATUSES, strict=True
            ):
                hop = redirect(status, OriginUrl(*onward))
                routes.append(
                    Route(origin, "GET", target, (hop,) * len(steps), repeat=False)
                )
                owners.append(planned.index)
            origin, target = chain[-1]
        else:
            origin, target = FILES, planned.target
        routes.append(Route(origin, "GET", target, steps, repeat=False))
        owners.append(planned.index)
    # A file's routes are next to each other, its last route serving its bytes.
    finals = frozenset(
        index
        for index in range(len(routes))
        if index + 1 == len(routes) or owners[index + 1] != owners[index]
    )
    scenario = Scenario(origins=(Origin(FILES), Origin(MIRROR)), routes=tuple(routes))
    return Served(scenario, tuple(owners), finals)


def kill_scenario(plan: Plan) -> Served:
    """Script the server's answers to every request that the kill plan foretells.

    Args:
        plan: The plan.

    Returns:
        The scenario, and which route serves which file.
    """
    answers: dict[int, list[Answer]] = {}
    for planned in plan.files:
        if planned.kind is Kind.HOPS:
            whole = File(planned.content, etag=planned.etag)
            answers[planned.index] = [whole] * len(plan.visits(planned))
        else:
            answers[planned.index] = [
                step
                for visit in plan.visits(planned)
                for step in _answers(plan, planned, visit)
            ]
    return serve(plan.files, answers)


def damaged(planned: Planned) -> bytes:
    """Return a file's bytes with one byte changed, of the same size.

    Args:
        planned: The file.

    Returns:
        The bytes.
    """
    content = planned.content
    middle = len(content) // 2
    return content[:middle] + bytes([content[middle] ^ 1]) + content[middle + 1 :]


def plant(location: Path, plan: Plan) -> None:
    """Put a file under the blob's name of each file that a planted point aims at.

    The file of a heal gets a damaged copy, as a disk that changed a byte
    leaves one. The file of the promotion that keeps a blob gets a whole
    one, as a run killed between its rename and its transaction leaves one.

    Args:
        location: The store's root, whose directories exist.
        plan: The plan.
    """
    for planned in plan.files:
        aim = plan.aim(planned)
        if aim is None or aim.point not in PLANTED:
            continue
        path = location / blob_path(planned.digest)
        for directory in (path.parent.parent, path.parent):
            if not directory.exists():
                directory.mkdir(mode=0o700)
                directory.chmod(0o700)
        whole = aim.point is Point.KEEP
        path.write_bytes(planned.content if whole else damaged(planned))
        path.chmod(0o444)


def hash_violation(planned: Planned) -> Violation:
    """Return what the store checker reports of a damaged file under a blob's name.

    Args:
        planned: The file whose blob's name holds it.

    Returns:
        The violation.
    """
    raw = hashlib.sha256(damaged(planned)).hexdigest()
    return Violation(
        str(blob_path(planned.digest)),
        Rule.HASH,
        f"hashes to sha256:{raw}, not to its name",
    )


def unhealed(plan: Plan, child: int) -> list[Violation]:
    """Return what the store checker reports after a kill, of the damaged files.

    Args:
        plan: The plan.
        child: The child that the kill ended.

    Returns:
        A violation for each damaged file not healed yet; none before the
        first kill's check, after which they are planted.
    """
    if child == 0:
        return []
    return sorted(
        hash_violation(planned)
        for planned in plan.files
        if (aim := plan.aim(planned)) is not None
        and aim.point in HEALS
        and aim.child >= child
    )


def owns_its_directory(plan: Plan, planned: Planned) -> bool:
    """Say whether a file's promotion makes its blob's directory itself.

    Args:
        plan: The plan.
        planned: The file.

    Returns:
        Whether no other file's blob shares its directory, and its two
        directories have different names, so that the sync of the
        directory's parent is the first sync of that name.
    """
    digits = planned.digest.removeprefix("sha256:")
    others = {
        other.digest.removeprefix("sha256:")[:4]
        for other in plan.files
        if other is not planned
    }
    return digits[:4] not in others and digits[:2] != digits[2:4]


# The store at rest, and the files of the tests of several runs.


def tmp_sizes(location: Path) -> list[int]:
    """Return the size of each file in the store's `tmp/`.

    Args:
        location: The store's root.

    Returns:
        The sizes, sorted.
    """
    return sorted(path.stat().st_size for path in (location / TMP).iterdir())


def blob_names(location: Path) -> list[str]:
    """Return the name of each file under the store's `blobs/`.

    Args:
        location: The store's root.

    Returns:
        The names, sorted.
    """
    blobs = location / BLOBS
    return sorted(path.name for path in blobs.rglob("*") if path.is_file())


def blob_rows(location: Path, scratch: Path) -> set[tuple[object, ...]]:
    """Read the catalog's blob rows, from a copy.

    Args:
        location: The store's root.
        scratch: A directory that does not exist yet, for the copy.

    Returns:
        Each row's raw digest, size, and content digest.
    """
    query = "SELECT raw_sha256, size, content_sha256 FROM blobs"
    return set(catalog_rows(location, scratch, query))


def rows_of(files: Sequence[Planned]) -> set[tuple[object, ...]]:
    """Return the blob rows of files that are not gzip.

    Args:
        files: The files.

    Returns:
        Each one's raw digest, size, and content digest, which is the raw one.
    """
    return {(planned.digest, len(planned.content), planned.digest) for planned in files}


def journal_events(location: Path, run_id: object) -> list[NetEvent]:
    """Read a run's journal: its header, then its events.

    Args:
        location: The store's root.
        run_id: The run's ID, as its child said it.

    Returns:
        The events, every line after the header.
    """
    lines = (location / journal_path(str(run_id))).read_bytes().splitlines()
    assert json.loads(lines[0])["run_id"] == run_id
    return [EVENTS.validate_json(line) for line in lines[1:]]


def plain_files(count: int, salt: str) -> list[Planned]:
    """Draw plain files of the exit scenario from the seed.

    Args:
        count: How many.
        salt: What tells this draw from the seed's others.

    Returns:
        The files, in index order.
    """
    draws = random.Random(f"{SEED}/{salt}")  # noqa: S311 - a test's choices, not secrets
    plain = [planned for planned in exit_script().files if planned.kind is Kind.PLAIN]
    return sorted(draws.sample(plain, count), key=lambda planned: planned.index)


def redirected_file() -> Planned:
    """Return the exit scenario's one file that comes through a chain of hops.

    Returns:
        The file.
    """
    (planned,) = (p for p in exit_script().files if p.kind is Kind.HOPS)
    return planned


def child_config(  # noqa: PLR0913 - what one child is told, each a keyword
    server: ChildServer,
    certificates: Certificates,
    *,
    backend: str,
    files: Sequence[Planned],
    rate: float,
    seed: str,
    kill: KillAt | None = None,
    barrier: Barrier | None = None,
    overlap: Overlap | None = None,
) -> Config:
    """Tell a child what to fetch from the server, and how.

    Args:
        server: The fault server.
        certificates: The session's certificates.
        backend: The child's backend.
        files: The files, in order.
        rate: The group's rate.
        seed: The seed of the child's names.
        kill: Where it is killed, or `None`.
        barrier: Where it meets the others, or `None`.
        overlap: The file whose partial it holds at once with another run, or
            `None`.

    Returns:
        The configuration.
    """
    return Config(
        backend=backend,
        authority=certificates.authority,
        ports=tuple(sorted(server.ports.items())),
        targets=tuple(planned.target for planned in files),
        rate=rate,
        seed=seed,
        kill=kill,
        barrier=barrier,
        overlap=overlap,
    )


def finished(base: Path, name: str, config: Config, store: Path) -> Running:
    """Run a child to its end, and check that it ended well.

    Args:
        base: The test's own directory.
        name: The child's name.
        config: What it is told.
        store: The store's root.

    Returns:
        The child that ended, with what it said.
    """
    with started(base, name, config, store) as running:
        status = running.finish()
    assert status == 0, running.errors()
    return running


def run_at_once(
    base: Path,
    server: ChildServer,
    certificates: Certificates,
    *,
    files: Sequence[Planned],
    stores: Mapping[str, Path],
) -> dict[str, Running]:
    """Run one child for each role at once, to its end, one on each backend.

    The children meet at a barrier before their first request, and share
    the group of `SHARED_RATE`.

    Args:
        base: The test's own directory.
        server: The fault server.
        certificates: The session's certificates.
        files: The files that each child fetches, in order.
        stores: The store's root of each child, by its role.

    Returns:
        Each child, by its role, once it has ended well.
    """
    barrier = base / "barrier"
    barrier.mkdir()
    with ExitStack() as stack:
        children = {
            role: stack.enter_context(
                started(
                    base,
                    role,
                    child_config(
                        server,
                        certificates,
                        backend=backend,
                        files=files,
                        rate=SHARED_RATE,
                        seed=f"{SEED}/{role}",
                        barrier=Barrier(
                            barrier,
                            role,
                            tuple(other for other in stores if other != role),
                        ),
                    ),
                    stores[role],
                )
            )
            for role, backend in zip(stores, BACKENDS, strict=True)
        }
        statuses = {role: running.finish() for role, running in children.items()}
    for role, running in children.items():
        assert statuses[role] == 0, running.errors()
    return children


# The tests.


def test_the_plan_kills_once_at_each_point_where_the_point_can_be_reached() -> None:
    """One kill at each point, each on a file whose run reaches it."""
    plan = kill_plan()
    assert Counter(planned.kind for planned in plan.files) == Counter(SUBSET)
    assert sorted(aim.point for aim in plan.aims.values()) == sorted(Point)
    # The children are killed in the order of the files, one file each, so
    # each child reaches the file that it dies at.
    assert [kill.target for kill in plan.kills] == [
        planned.target for planned in plan.files if plan.aim(planned) is not None
    ]
    assert [aim.child for aim in plan.aims.values()] == list(range(len(Point)))
    # The files under blobs' names are planted after the first kill, before
    # the runs of their files.
    assert plan.kills[0].point not in PLANTED
    # A point at a new directory needs a file whose promotion makes one.
    for planned in plan.files:
        aim = plan.aim(planned)
        if aim is not None and aim.point in {Point.FAN_OUT, Point.PARENT_SYNC}:
            assert owns_its_directory(plan, planned)
    # Two runs at least fetch the redirected file, and no file is gzip.
    assert len(plan.visits(redirected_file())) >= 2
    assert all(not planned.content.startswith(GZIP_MAGIC) for planned in plan.files)


def run_child(  # noqa: PLR0913 - one child of the kill plan, each part a keyword
    base: Path,
    server: ChildServer,
    certificates: Certificates,
    *,
    backend: str,
    plan: Plan,
    child: int,
) -> Running:
    """Run one child of the kill plan, to its kill or its end.

    The child that the plan kills in the middle of a body says `ready` once
    its partial holds the bytes served before the stall, and the test then
    kills it; every other is killed by its own kill point, or finishes.

    Args:
        base: The test's own directory.
        server: The fault server.
        certificates: The session's certificates.
        backend: The child's backend.
        plan: The plan.
        child: Which child.

    Returns:
        The child, which has ended.
    """
    kills = plan.kills
    kill = kills[child] if child < len(kills) else None
    config = child_config(
        server,
        certificates,
        backend=backend,
        files=plan.files,
        rate=RATE,
        seed=f"{SEED}/child-{child}",
        kill=kill,
    )
    with started(base, f"child-{child}", config, base / "store") as running:
        if kill is not None and kill.point is Point.MID_BODY:
            running.until("ready")
            running.signal(signal.SIGKILL)
        status = running.finish()
    assert status == (0 if kill is None else -signal.SIGKILL), running.errors()
    assert running.files == outcomes(plan, child)
    assert running.said("notice") == []
    if kill is not None:
        # The kill landed where its point names, the child's last word.
        last = running.lines[-1]
        if kill.point is Point.MID_BODY:
            assert last == {"event": "ready"}
        else:
            (planned,) = (p for p in plan.files if p.target == kill.target)
            assert last["event"] == "killing", last
            assert last["point"] == kill.point, last
            assert last["after"] == (kill.point in AFTER_THE_CALL), last
            assert re.fullmatch(landing(kill.point, planned), str(last["call"])), last
    return running


def landing(point: Point, planned: Planned) -> str:
    """Return the regular expression of the call that a kill at a point lands on.

    Args:
        point: The point.
        planned: The file at whose run the kill lands.

    Returns:
        The expression, which a `killing` line's call must match whole.
    """
    step, entry = LANDS[point]
    if step == "statement":
        return re.escape(entry) + r"(\s.*)?"
    digits = planned.digest.removeprefix("sha256:")
    entries = {
        "partial": "partial-[0-9a-f]{32}",
        "blob": digits,
        "directory": digits[2:4],
        "parent": digits[:2],
        "fan-out": f"({digits[:2]}|{digits[2:4]})",
    }
    return f"{step} {entries[entry]}"


def check_left(location: Path, plan: Plan, child: int) -> int | None:
    """Check the store as a kill left it, at rest.

    Args:
        location: The store's root.
        plan: The plan.
        child: The child that the kill ended.

    Returns:
        The bytes that the partial cut short by the kill held, or `None` for
        a kill that cut no body short.
    """
    kill = plan.kills[child]
    (planned,) = (planned for planned in plan.files if planned.target == kill.target)
    left = LEFT[kill.point]
    # What the next run resumes, fetches again, or finds missing.
    expected = {
        Left.PART: [kill.held],
        Left.WHOLE: [len(planned.content)],
        Left.PLACED: [],
        Left.RECORDED: [],
    }[left]
    assert tmp_sizes(location) == expected, kill
    violations = check_store(
        location, temporaries=(Temporary.PARTIAL,), root_created=True
    )
    assert violations == unhealed(plan, child), kill
    return tmp_sizes(location)[0] if left is Left.PART else None


def check_requests(plan: Plan, seen: Mapping[int, list[Seen]], start: int) -> None:
    """Check what the server's log shows of the verdicts on revalidation and resume.

    Args:
        plan: The plan.
        seen: Each file's requests, in order.
        start: The bytes that the partial cut short by a kill held.
    """
    # Each file is revalidated after its last body, and never fetched again.
    for planned in plan.files:
        if planned.kind is Kind.HOPS:
            continue
        requests = seen[planned.index]
        fetched = [index for index, request in enumerate(requests) if request[5] != 0]
        last = max(fetched)
        revalidation = (FILES, planned.target, plan.etag(planned), None, None, 0)
        assert requests[last + 1 :] == [revalidation] * (len(requests) - last - 1)
    # The body cut by a kill continues from the byte that its partial held.
    (cut,) = (
        planned for planned in plan.files if plan.visits(planned)[0] is Visit.HELD
    )
    ranges = [request[3] for request in seen[cut.index] if request[3] is not None]
    assert ranges == [f"bytes={start}-"]
    # The redirected file is fetched whole through its hops by each run that
    # reaches it, and never revalidated.
    hops = redirected_file()
    bodies = [request[5] for request in seen[hops.index] if request[5] is not None]
    assert bodies == [len(hops.content)] * len(plan.visits(hops))
    assert all(request[2] is None for request in seen[hops.index])


def test_killed_runs_resume_until_one_finishes(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_child_server: StartChildServer,
    anyio_backend: str,
) -> None:
    """A child killed at each point is followed by one that finishes its work."""
    plan = kill_plan()
    served = kill_scenario(plan)
    server = fault_child_server(served.scenario)
    location = tmp_path / "store"
    (tmp_path / "home").mkdir()
    held: dict[int, int] = {}
    for child in range(plan.children):
        running = run_child(
            tmp_path,
            server,
            fault_certificates,
            backend=anyio_backend,
            plan=plan,
            child=child,
        )
        if child == len(plan.kills):
            # The run that finishes closes its journal after its client.
            (opened,) = running.said("opened")
            events = journal_events(location, opened["run_id"])
            assert isinstance(events[0], OpenedEvent)
            assert isinstance(events[-1], ClosedEvent)
            break
        start = check_left(location, plan, child)
        if start is not None:
            (cut,) = (p for p in plan.files if p.target == plan.kills[child].target)
            held[cut.index] = start
        if child == 0:
            plant(location, plan)
    server.close()
    # At rest, every file is in the store whole, with its row, and nothing
    # else is: one blob of each, the redirected file's included.
    assert check_store(location, root_created=True) == []
    assert blob_names(location) == sorted(
        planned.digest.removeprefix("sha256:") for planned in plan.files
    )
    for planned in plan.files:
        assert (location / blob_path(planned.digest)).read_bytes() == planned.content
    assert blob_rows(location, tmp_path / "catalog") == rows_of(plan.files)
    # The server's log, file for file, as the plan foretells it.
    seen = served.seen(server.arrivals)
    assert seen == {
        planned.index: foretold(plan, planned, held) for planned in plan.files
    }
    ((_, start),) = held.items()
    check_requests(plan, seen, start)


def test_two_runs_on_one_store_leave_one_blob_for_each_file(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_child_server: StartChildServer,
) -> None:
    """Two runs that fetch the same files at once leave one blob of each."""
    files = plain_files(SHARED_FILES, "one store")
    roles = ("first", "second")
    served = serve(
        files,
        {
            planned.index: [File(planned.content, etag=planned.etag)] * len(roles)
            for planned in files
        },
    )
    server = fault_child_server(served.scenario)
    location = tmp_path / "store"
    (tmp_path / "home").mkdir()
    shared = files[0]
    with ExitStack() as stack:
        children: dict[str, Running] = {}
        for role, backend in zip(roles, BACKENDS, strict=True):
            config = child_config(
                server,
                fault_certificates,
                backend=backend,
                files=files,
                rate=SHARED_RATE,
                seed=f"{SEED}/{role}",
                overlap=Overlap(
                    shared.target, tmp_path / "release", first=role == roles[0]
                ),
            )
            children[role] = stack.enter_context(
                started(tmp_path, role, config, location)
            )
            if role == roles[0]:
                # The first holds its partial of the shared file, with its
                # row and its lock, before the second starts.
                children[role].until("ready")
        statuses = {role: running.finish() for role, running in children.items()}
    for role, running in children.items():
        assert statuses[role] == 0, running.errors()
        # Each promotes every file: the first to rename its partial into place,
        # the second to find that blob whole and keep it.
        assert running.files == [
            (planned.target, "promoted", planned.digest) for planned in files
        ]
    # The second met the first's partial, its one row, and was offered nothing
    # to resume: it left the held partial alone and made its own.
    assert children["second"].said("met") == [
        {"event": "met", "rows": 1, "offered": False}
    ]
    server.close()
    assert check_store(location, root_created=True) == []
    assert blob_names(location) == sorted(
        planned.digest.removeprefix("sha256:") for planned in files
    )
    assert blob_rows(location, tmp_path / "catalog") == rows_of(files)
    # Neither appended to the other's partial: no request asked for a range,
    # and each body was served whole, once to each run.
    seen = served.seen(server.arrivals)
    for planned in files:
        requests = seen[planned.index]
        whole = len(planned.content)
        assert [request[3] for request in requests] == [None] * len(roles)
        assert [request[5] for request in requests] == [whole] * len(roles)


def test_two_runs_on_two_stores_admit_no_two_requests_within_one_interval(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_child_server: StartChildServer,
) -> None:
    """Runs of two stores share the group's rate through one host-lock directory."""
    files = sorted(
        [*plain_files(SHARED_FILES, "two stores"), redirected_file()],
        key=lambda planned: planned.index,
    )
    stores = {role: tmp_path / f"store-{role}" for role in ("first", "second")}
    served = serve(
        files,
        {
            planned.index: [File(planned.content, etag=planned.etag)] * len(stores)
            for planned in files
        },
    )
    server = fault_child_server(served.scenario)
    (tmp_path / "home").mkdir()
    children = run_at_once(
        tmp_path, server, fault_certificates, files=files, stores=stores
    )
    sent: list[AttemptEvent | HopEvent] = []
    for role, running in children.items():
        assert [line[1] for line in running.files] == ["promoted"] * len(files)
        (opened,) = running.said("opened")
        events = journal_events(stores[role], opened["run_id"])
        assert isinstance(events[0], OpenedEvent)
        assert isinstance(events[-1], ClosedEvent)
        sent.extend(
            event for event in events if isinstance(event, AttemptEvent | HopEvent)
        )
    # Merged, the two journals' admissions are never closer than one interval.
    admitted = sorted(event.wall for event in sent)
    gaps = [later - earlier for earlier, later in itertools.pairwise(admitted)]
    assert min(gaps) >= timedelta(seconds=1 / SHARED_RATE)
    server.close()
    # The server's log witnesses each of them, request for request.
    origins = {
        name: str(UrlOrigin(LOCALHOST, port)) for name, port in server.ports.items()
    }
    assert Counter(
        (event.origin, str(event.target), event.byte_range) for event in sent
    ) == Counter(
        (origins[arrival.origin], arrival.target, arrival.header("Range"))
        for arrival in server.arrivals
    )
    # Both found the one host-lock directory, which holds the group's file.
    directory = lock_directory(
        environment(tmp_path, stores["first"]), sys.platform, tmp_path / "home"
    )
    assert sorted(path.name for path in directory.iterdir()) == [GROUP]
    # Each store holds one blob of each file, as a store at rest must.
    for store in stores.values():
        assert check_store(store, root_created=True) == []
        assert blob_names(store) == sorted(
            planned.digest.removeprefix("sha256:") for planned in files
        )


def plant_old_temporary(location: Path) -> str:
    """Leave in `tmp/` an API body that a crashed run wrote, past the grace of `gc`.

    Args:
        location: The store's root.

    Returns:
        The file's name.
    """
    bits = random.Random(f"{SEED}/gc").getrandbits(128)  # noqa: S311 - a test's name, not a secret
    name = f"put-{bits:032x}"
    path = location / TMP / name
    path.write_bytes(b"an API body that a crashed run left")
    path.chmod(0o600)
    aged = time.time() - (GRACE_PERIOD + timedelta(days=1)).total_seconds()
    os.utime(path, (aged, aged))
    return name


@pytest.mark.anyio
async def test_a_run_started_while_gc_holds_the_store_waits_then_completes(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_child_server: StartChildServer,
    anyio_backend: str,
) -> None:
    """The run reports its wait once, and runs once `gc` lets the store go."""
    files = plain_files(2, "gc")
    served = serve(
        files,
        {
            planned.index: [
                File(planned.content, etag=planned.etag),
                Reply(304, headers=(("ETag", planned.etag),)),
            ]
            for planned in files
        },
    )
    server = fault_child_server(served.scenario)
    location = tmp_path / "store"
    (tmp_path / "home").mkdir()

    def config(name: str) -> Config:
        return child_config(
            server,
            fault_certificates,
            backend=anyio_backend,
            files=files,
            rate=RATE,
            seed=f"{SEED}/{name}",
        )

    first = await to_thread.run_sync(
        lambda: finished(tmp_path, "first", config("first"), location)
    )
    assert [line[1] for line in first.files] == ["promoted"] * len(files)
    name = plant_old_temporary(location)
    # `gc` holds the store exclusively, and stops at its removal of the old
    # temporary until the test lets it go.
    disk = ScriptedDisk(SystemDisk())
    hold = Hold(timeout=HANG_GUARD)
    disk.on(Step.REMOVE, hold, match=name)
    root = StoreRoot.open(disk, location, Access(user=os.geteuid()))
    collected: list[Collected] = []
    waited: list[tuple[Running, int]] = []

    async def referenced() -> list[str]:
        return [planned.digest for planned in files]

    async def collect() -> None:
        collected.append(
            await collect_garbage(
                root, location, referenced=referenced, clock=SystemClock()
            )
        )

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(collect)
            try:
                assert await to_thread.run_sync(lambda: hold.reached.wait(HANG_GUARD))
                with started(
                    tmp_path, "waiting", config("waiting"), location
                ) as running:
                    await to_thread.run_sync(lambda: running.until("notice"))
                    await to_thread.run_sync(lambda: running.until("wait"))
                    # The run waits on its clock, and cannot open the store
                    # while `gc` holds it.
                    assert running.said("opened") == []
                    hold.release()
                    status = await to_thread.run_sync(running.finish)
                    waited.append((running, status))
            finally:
                # A test that fails never leaves `gc` held, which would hold
                # its task group's exit until the hold's own guard.
                hold.release()
    finally:
        root.close()
    ((running, status),) = waited
    assert status == 0, running.errors()
    assert [line["text"] for line in running.said("notice")] == [WAIT_NOTICE]
    kinds = [line["event"] for line in running.lines]
    assert kinds.index("notice") < kinds.index("wait") < kinds.index("opened")
    assert running.files == [
        (planned.target, "stored", planned.digest) for planned in files
    ]
    assert collected == [Collected(blobs=(), temporaries=(name,))]
    # Once `gc` let the store go, the waiting run revalidated each file.
    server.close()
    later = [arrival for arrival in server.arrivals if arrival.seq >= len(files)]
    assert [arrival.header("If-None-Match") for arrival in later] == [
        planned.etag for planned in files
    ]
    assert check_store(location, root_created=True) == []


def test_a_child_installs_the_network_guard(tmp_path: Path) -> None:
    """A child's environment keeps the session's path, which installs the guard."""
    assert installs_the_guard(environment(tmp_path, tmp_path / "store"))

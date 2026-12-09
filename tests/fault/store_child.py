# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A child process that downloads into a real store, for the process tests.

The store's process tests need runs that a signal ends: a `SIGKILL` at a
chosen step of a promotion, or a `SIGINT` in the middle of a download. Each
such run is a process of its own, started with `python -c`. It composes one
run as the engine will, from the parts that exist (`composed`). The store is
the one that `provsnap._store.store.open_run` opens from `PROVSNAP_HOME`, and
its journal is the sink of one polite client over the real transport
(ADR 0066). The downloads go into the store's partial files, given no
digests (ADR 0037). The child's clock is the system's, and its host-lock
directory the one that its `HOME` and `XDG_STATE_HOME` give (ADR 0063), so
that the processes of a test share each group's rate as the product's do.

`main` fetches its files one at a time, in order, so that where a kill
lands never depends on scheduling. Each file is revalidated when the store
offers its ETag, and promoted when the download returns it whole
(ADR 0077). The configuration may name a kill point (`Point`) on one file:

- The middle of the body, where the fault server holds the connection after
  a scripted count of bytes. The child says `ready` once its partial holds
  them, and the test sends the `SIGKILL`.
- A step of the file's promotion, the heal included, where the scripted
  disk of `fakes.disk` sends the `SIGKILL` at a call of the store's disk
  seam (ADR 0072, ADR 0075).
- A statement of the catalog's transactions, where the class of the
  catalog's connection, which the store is given, sends it as the statement
  begins or once it ends (ADR 0074). SQLite's own file work never passes
  through the disk seam, so the connection is where those steps are reached.

Each kill is armed just before the promotion of its file, and acts at the
first matching call from then on, so the seed that chose the point fixes
where it lands. Before the `SIGKILL`, the child says `killing`, with the
point and the call that it lands on: the seam's step and the entry it
reached, or the catalog's statement. Children that must work at once meet
first at a barrier of files in a directory that the test names. Two runs
that must hold partials of one file at once do so in an order that files fix
(`Overlap`). The first pauses its download once its partial holds a byte.
The second, started then, opens its own download of the file and lets the
first go on.

Each child writes one line of JSON on its standard output for each thing
that the test reads, and flushes it at once. So the test reads what a killed
child said before it died. The lines are these:

- `notice`, for the notice of a wait for the store lock (ADR 0080);
- `wait`, for each wait on the clock before the store is open;
- `opened`, with the run's ID;
- `ready`;
- `met`, with what the second of two overlapping runs found;
- `file`, with the outcome of each file;
- `killing`;
- and `done`.

The test's side is here too. `started` starts a child in an environment of
the test's own, and kills it on the way out if it still runs. `Running`
reads its lines and waits for it, each wait with a hang guard only.
`catalog_rows` reads the catalog of a store at rest from a copy.
"""

import json
import os
import pickle
import random
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import (
    AsyncGenerator,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, override

import anyio

from fakes.disk import Match, Run, ScriptedDisk, Step
from fault.harness import FILES, HANG_GUARD, Steady
from fault.scenarios import LOCALHOST
from fault.server import TESTS_ROOT, environment_with_paths
from provsnap._clock import SystemClock
from provsnap._net.client import PoliteClient
from provsnap._net.download import DownloadSink, FileHead, download
from provsnap._net.hostlock import HostLockFiles, lock_directory
from provsnap._net.limiter import Politeness
from provsnap._net.policy import (
    DEFAULT,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    PolicyTable,
    ResumeRule,
)
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import Method, NotModified, Request, ResponseClass
from provsnap._store.catalog import CatalogSettings
from provsnap._store.disk import Access, SystemDisk
from provsnap._store.layout import CATALOG, HOME_VARIABLE, catalog_side_files
from provsnap._store.store import RunOptions, RunStore, open_run

COMMAND = "from fault.store_child import main; raise SystemExit(main())"
"""What a child that fetches files runs, given the path of its configuration."""

GROUP = "store-processes"
"""The limit group of the two origins, which names its host-lock file."""

NUMBERS = Numbers(backoff_base=0.05)
"""The group's numbers: a short backoff, so that the retry after a connection
that the server reset waits a moment of the system's clock, not a second."""

DEADLINE = 120.0
"""The deadline that each request states; a hang guard only."""

LIMIT = 1 << 20
"""The largest file that a download takes, above every file of the tests."""

PATIENCE = 60.0
"""The longest that a child waits at its barrier; a hang guard only."""

_POLL = 0.005


class Point(StrEnum):
    """Where a child is killed, by the step of its file's run that it reaches."""

    MID_BODY = "mid-body"
    """The middle of the body, held there by the server; the test kills it."""

    LENGTH = "length"
    """The check that the finished partial holds its head's length."""

    SECOND_PASS = "second-pass"  # noqa: S105 - a step of a promotion, not a password
    """The first read of the second pass over the finished partial."""

    READ_ONLY = "read-only"
    """The change of the partial's mode to read-only."""

    PARTIAL_SYNC = "partial-sync"
    """The sync of the read-only partial."""

    FAN_OUT = "fan-out"
    """The creation of the first missing directory on the blob's path."""

    RENAME = "rename"
    """The rename of the partial to the blob's name."""

    RENAMED = "renamed"
    """Just after that rename."""

    DIRECTORY_SYNC = "directory-sync"
    """The sync of the directory that holds the blob's name."""

    PARENT_SYNC = "parent-sync"
    """The sync of the parent of the blob's new directory."""

    KEEP = "keep"
    """The removal of the partial, when a whole blob is under its name already."""

    HEAL_READ = "heal-read"
    """The open of the damaged file under the blob's name, to hash it."""

    HEAL_DROP = "heal-drop"
    """The deletion of the damaged blob's revalidation rows."""

    HEAL_RENAME = "heal-rename"
    """The rename of the partial over the damaged file."""

    BEGIN = "begin"
    """The start of the catalog's transaction that records the blob."""

    BLOB_LOOKUP = "blob-lookup"
    """That transaction's read of the blob's row."""

    BLOB_ROW = "blob-row"
    """Its insert of the blob's row."""

    ENCODING_ROW = "encoding-row"
    """Its insert of the encoding that the blob was served with."""

    REVALIDATION_ROW = "revalidation-row"
    """Its insert of the row that lets a later run revalidate the file."""

    PARTIAL_ROW = "partial-row"
    """Its deletion of the partial's row."""

    COMMIT = "commit"
    """Its commit."""

    COMMITTED = "committed"
    """Just after its commit."""


type _Name = Literal["partial", "blob", "directory", "parent"]


@dataclass(frozen=True, slots=True)
class _OnDisk:
    """A kill at a call of the disk seam, on an entry named as `_Name` says."""

    step: Step
    name: _Name | None
    after: bool = False


@dataclass(frozen=True, slots=True)
class _OnStatement:
    """A kill at a statement of the catalog, by how its text starts."""

    prefix: str
    after: bool = False


_ARMED: Mapping[Point, _OnDisk | _OnStatement] = {
    Point.LENGTH: _OnDisk(Step.STATUS, "partial"),
    Point.SECOND_PASS: _OnDisk(Step.READ, "partial"),
    Point.READ_ONLY: _OnDisk(Step.SET_MODE, "partial"),
    Point.PARTIAL_SYNC: _OnDisk(Step.SYNC, "partial"),
    Point.FAN_OUT: _OnDisk(Step.MAKE_DIRECTORY, None),
    Point.RENAME: _OnDisk(Step.RENAME, "partial"),
    Point.RENAMED: _OnDisk(Step.RENAME, "partial", after=True),
    Point.DIRECTORY_SYNC: _OnDisk(Step.SYNC, "directory"),
    Point.PARENT_SYNC: _OnDisk(Step.SYNC, "parent"),
    Point.KEEP: _OnDisk(Step.REMOVE, "partial"),
    Point.HEAL_READ: _OnDisk(Step.OPEN_FILE, "blob"),
    Point.HEAL_DROP: _OnStatement("DELETE FROM revalidations"),
    Point.HEAL_RENAME: _OnDisk(Step.RENAME, "partial"),
    Point.BEGIN: _OnStatement("BEGIN IMMEDIATE"),
    Point.BLOB_LOOKUP: _OnStatement(
        "SELECT raw_sha256, size, content_sha256 FROM blobs"
    ),
    Point.BLOB_ROW: _OnStatement("INSERT INTO blobs"),
    Point.ENCODING_ROW: _OnStatement("INSERT INTO encodings"),
    Point.REVALIDATION_ROW: _OnStatement("INSERT INTO revalidations"),
    Point.PARTIAL_ROW: _OnStatement("DELETE FROM partials"),
    Point.COMMIT: _OnStatement("COMMIT"),
    Point.COMMITTED: _OnStatement("COMMIT", after=True),
}
"""How each point but the middle of a body is armed. The scripted disk names
an entry as the call reached it: a partial by its prefix, and the blob, its
directory, and that directory's parent by digits of the blob's digest."""


@dataclass(frozen=True, slots=True)
class KillAt:
    """Where one child is killed.

    Attributes:
        target: The target of the file at whose run it is killed.
        point: The step.
        held: For the middle of a body, the bytes that the server sends
            before it holds the connection.
    """

    target: str
    point: Point
    held: int = 0


@dataclass(frozen=True, slots=True)
class Barrier:
    """Where the children that must work at once meet before their first request.

    Attributes:
        directory: The directory of the barrier's files.
        role: This child's name, which names its file there.
        others: The names of the others.
    """

    directory: Path
    role: str
    others: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Overlap:
    """Two runs that hold partials of one file at once, in an order that files fix.

    The first run pauses its download of the file once its partial holds a
    byte, so its partial's row is written and its lock held, and says
    `ready`; it goes on once the release file exists. The second run, started
    after that, makes the release file once its own download of the file is
    open, and first says `met`: how many partial rows the request has, and
    whether the store offered it a partial to resume.

    Attributes:
        target: The file's target.
        release: The file whose creation lets the first run go on.
        first: Whether this child is the first run, or the second.
    """

    target: str
    release: Path
    first: bool


@dataclass(frozen=True, slots=True)
class Config:
    """What a child is told, through a file of the test's that it reads.

    Attributes:
        backend: The event loop's backend, `asyncio` or `trio`.
        authority: The certificate file of the fault server's authority.
        ports: The port of each of the server's origins, by name.
        targets: The files to fetch, by their targets at the `FILES` origin,
            in order.
        rate: The group's rate, in requests a second.
        seed: The seed of the random source of the run's ID and of its
            temporary files' names.
        kill: Where the child is killed, or `None`.
        barrier: Where it meets the others, or `None`.
        overlap: The file whose partial it holds at once with another run,
            or `None`.
    """

    backend: str
    authority: Path
    ports: tuple[tuple[str, int], ...]
    targets: tuple[str, ...]
    rate: float
    seed: str
    kill: KillAt | None = None
    barrier: Barrier | None = None
    overlap: Overlap | None = None


def file_group(origins: Iterable[UrlOrigin], *, rate: float) -> GroupPolicy:
    """Return the policy of the fault server's origins, as file hosts that resume.

    Args:
        origins: The origins.
        rate: The group's rate, in requests a second.

    Returns:
        The policy, whose hosts resume with a strong ETag.
    """
    return GroupPolicy(
        name=GROUP,
        hosts=tuple(
            Host(
                host=origin.host,
                port=origin.port,
                kind=HostKind.FILE,
                resume=ResumeRule.STRONG_ETAG,
            )
            for origin in origins
        ),
        rate=rate,
        connections=DEFAULT.connections,
        numbers=NUMBERS,
    )


def write_config(path: Path, config: Config) -> None:
    """Write a child's configuration where the child will read it.

    Args:
        path: The file.
        config: The configuration.
    """
    path.write_bytes(pickle.dumps(config))


def read_config(arguments: Sequence[str] | None = None) -> Config:
    """Read the configuration that the test wrote for this child.

    Args:
        arguments: The path of the configuration; the command line when
            `None`.

    Returns:
        The configuration.

    Raises:
        TypeError: If the file holds something else.
    """
    (path,) = sys.argv[1:] if arguments is None else arguments
    # The configuration is the file that the parent test wrote a moment ago.
    config = pickle.loads(Path(path).read_bytes())  # noqa: S301 - see the comment above
    if not isinstance(config, Config):
        msg = "a store child's configuration is a Config"
        raise TypeError(msg)
    return config


_SAYING = threading.Lock()


def say(kind: str, **fields: object) -> None:
    """Write one line of JSON for the test, and flush it at once.

    Args:
        kind: What the line says, as its `event`.
        **fields: What it holds besides.
    """
    with _SAYING:
        sys.stdout.write(json.dumps({"event": kind, **fields}) + "\n")
        sys.stdout.flush()


def _killing(point: Point, call: str, *, after: bool) -> None:
    # Says where the kill lands, then ends the process.
    say("killing", point=point, call=call, after=after)
    os.kill(os.getpid(), signal.SIGKILL)


def _await_file(path: Path) -> None:
    # Runs in the download's worker thread, which another process lets go on
    # by making the file; the guard only keeps a defect from hanging a test.
    guard = time.monotonic() + PATIENCE
    while not path.exists():
        if time.monotonic() > guard:
            msg = f"no {path.name} file came within the guard"
            raise TimeoutError(msg)
        time.sleep(_POLL)


@dataclass
class _Statements:
    """Kills the process at one statement of the catalog, once armed."""

    armed: tuple[Point, _OnStatement] | None = None
    guard: threading.Lock = field(default_factory=threading.Lock)

    def arm(self, point: Point, rule: _OnStatement) -> None:
        with self.guard:
            self.armed = (point, rule)

    def reached(self, sql: str) -> tuple[Point, _OnStatement] | None:
        with self.guard:
            armed = self.armed
        if armed is None or not sql.startswith(armed[1].prefix):
            return None
        return armed

    def factory(self) -> type[sqlite3.Connection]:
        statements = self

        class Killing(sqlite3.Connection):
            """A connection that kills the process at its armed statement."""

            @override
            def execute(
                self,
                sql: str,
                parameters: Any = (),
                /,
            ) -> sqlite3.Cursor:
                armed = statements.reached(sql)
                if armed is not None and not armed[1].after:
                    _killing(armed[0], sql, after=False)
                cursor = super().execute(sql, parameters)
                if armed is not None and armed[1].after:
                    _killing(armed[0], sql, after=True)
                return cursor

        return Killing


class Marked:
    """A download's sink that says `ready` once it holds a count of bytes.

    It may then hold the download, in the download's worker thread, until a
    file exists, with a hang guard.
    """

    def __init__(self, sink: DownloadSink, at: int, until: Path | None = None) -> None:
        """Wrap a sink.

        Args:
            sink: The sink, the store's partial file.
            at: The bytes it holds when the child says `ready`.
            until: The file whose creation lets the download go on once the
                child has said `ready`, or `None` to go on at once.
        """
        self._sink = sink
        self._at = at
        self._until = until
        self._said = False

    def held(self) -> int:
        """Say how many bytes the sink holds.

        Returns:
            The count.
        """
        return self._sink.held()

    def read_back(self) -> Iterable[bytes]:
        """Read back the bytes that the sink holds.

        Returns:
            The bytes, in pieces.
        """
        return self._sink.read_back()

    def append(self, data: bytes) -> None:
        """Append bytes, and say `ready` once the sink holds the count.

        Args:
            data: The bytes.
        """
        self._sink.append(data)
        if not self._said and self._sink.held() >= self._at:
            self._said = True
            say("ready")
            if self._until is not None:
                _await_file(self._until)

    def start_over(self, head: FileHead) -> None:
        """Start the sink over with a new head.

        Args:
            head: The head.
        """
        self._sink.start_over(head)


class _Opening(SystemClock):
    """The system's clock, which says `wait` at each wait until the store is open.

    No client exists before the run's store is open, so each wait until then
    is the store's own: the store lock's retry while another process holds
    the store (ADR 0080), or a busy catalog's (ADR 0074).
    """

    def __init__(self) -> None:
        """Start with the store not open."""
        self.opened = False

    @override
    async def wait_until(self, when: float) -> None:
        """Say `wait` while the store is not open, and wait.

        Args:
            when: A monotonic time, in seconds.
        """
        if not self.opened:
            say("wait")
        await super().wait_until(when)


@dataclass(frozen=True, slots=True)
class Composed:
    """One run, composed as the engine will compose it.

    Attributes:
        run: The run's store.
        client: The run's one network client, whose sink is the journal's.
        group: The policy of the fault server's limit group.
        files: The `FILES` origin.
    """

    run: RunStore
    client: PoliteClient
    group: GroupPolicy
    files: UrlOrigin

    def request(self, target: str) -> Request:
        """Make the request of a file at the `FILES` origin.

        Args:
            target: The file's target.

        Returns:
            The request.
        """
        return Request(
            method=Method.GET,
            url=f"{self.files}{target}",
            response_class=ResponseClass.FILE,
            deadline=DEADLINE,
        )


@asynccontextmanager
async def composed(config: Config, options: RunOptions) -> AsyncGenerator[Composed]:
    """Compose one run: the store, its journal, the real transport, and one client.

    The client is closed before the store, so that its `closed` event is the
    journal's last line. The child says `wait` at each wait on the clock
    until the store is open, and `opened` once it is.

    Args:
        config: The child's configuration.
        options: How the store is opened.

    Yields:
        The run.
    """
    clock = _Opening()
    origins = {name: UrlOrigin(LOCALHOST, port) for name, port in config.ports}
    group = file_group(origins.values(), rate=config.rate)
    policies = PolicyTable(groups=(group,), default=DEFAULT)
    stored = HostLockFiles(lock_directory(os.environ, sys.platform, Path.home()))
    async with (
        open_run(
            os.environ,
            platform=sys.platform,
            home=Path.home(),
            access=Access(user=os.geteuid()),
            clock=clock,
            source=random.Random(config.seed),  # noqa: S311 - a test's names, not secrets
            notice=lambda text: say("notice", text=text),
            options=options,
        ) as run,
        HttpTransport(
            origins.values(),
            environ={},
            policies=policies,
            ca_bundle=config.authority,
        ) as transport,
    ):
        clock.opened = True
        say("opened", run_id=run.run_id)
        client = PoliteClient(
            transport,
            origins=origins.values(),
            policies=policies,
            politeness=Politeness(),
            stored=stored,
            clock=clock,
            source=Steady(0.5),
            sink=run.journal.sink,
            info=transport.info,
        )
        async with client:
            yield Composed(run, client, group, origins[FILES])


def _is_partial(name: str) -> bool:
    return name.startswith("partial-")


def _name(name: _Name | None, raw_sha256: str) -> Match:
    digits = raw_sha256.removeprefix("sha256:")
    match name:
        case None:
            return None
        case "partial":
            return _is_partial
        case "blob":
            return digits
        case "directory":
            return digits[2:4]
        case "parent":
            return digits[:2]


def _arm(
    point: Point, raw_sha256: str, disk: ScriptedDisk, statements: _Statements
) -> None:
    rule = _ARMED[point]
    if isinstance(rule, _OnStatement):
        statements.arm(point, rule)
        return
    wanted = _name(rule.name, raw_sha256)
    reached: list[str] = []

    def match(name: str) -> bool:
        # Keeps the entry of the first call that matches, the one killed at.
        if wanted is None:
            hit = True
        elif isinstance(wanted, str):
            hit = name == wanted
        else:
            hit = wanted(name)
        if hit and not reached:
            reached.append(name)
        return hit

    def kill() -> None:
        _killing(point, f"{rule.step} {reached[0]}", after=rule.after)

    disk.on(rule.step, Run(kill), match=match, after=rule.after)


async def _fetch(
    run: Composed,
    target: str,
    config: Config,
    disk: ScriptedDisk,
    statements: _Statements,
) -> None:
    request = run.request(target)
    url = parse_url(request.url, run.group.origins)
    kill = config.kill
    aimed = kill if kill is not None and kill.target == target else None
    overlap = config.overlap
    shared = overlap if overlap is not None and overlap.target == target else None
    async with run.run.blobs.open_download(url, policy=run.group) as opened:
        sink: DownloadSink = opened.sink
        if aimed is not None and aimed.point is Point.MID_BODY:
            sink = Marked(sink, aimed.held)
        if shared is not None and shared.first:
            sink = Marked(sink, 1, until=shared.release)
        if shared is not None and not shared.first:
            rows = await run.run.blobs.catalog.partials(opened.request_key)
            say("met", rows=len(rows), offered=opened.partial is not None)
            await anyio.Path(shared.release).touch()
        answer = await download(
            run.client,
            request,
            policy=run.group,
            sink=sink,
            limit=LIMIT,
            partial=opened.partial,
            revalidate=opened.etag,
        )
        if isinstance(answer, NotModified):
            record = await opened.take_stored(answer)
            say("file", target=target, outcome="stored", raw=record.raw_sha256)
            return
        if aimed is not None:
            _arm(aimed.point, answer.raw_sha256, disk, statements)
        promoted = await opened.promote(answer)
    outcome = "healed" if promoted.healed else "promoted"
    say("file", target=target, outcome=outcome, raw=promoted.blob.raw_sha256)


async def _meet(barrier: Barrier | None) -> None:
    if barrier is None:
        return
    await anyio.Path(barrier.directory / barrier.role).touch()
    with anyio.fail_after(PATIENCE):
        for other in barrier.others:
            while not await anyio.Path(barrier.directory / other).exists():  # noqa: ASYNC110 - another process makes the file, and no anyio event reaches it
                await anyio.sleep(_POLL)


async def _fetch_all(config: Config) -> None:
    disk = ScriptedDisk(SystemDisk())
    statements = _Statements()
    options = RunOptions(
        disk=disk, catalog=CatalogSettings(factory=statements.factory())
    )
    async with composed(config, options) as run:
        await _meet(config.barrier)
        for target in config.targets:
            await _fetch(run, target, config, disk, statements)
    say("done")


def main(arguments: Sequence[str] | None = None) -> int:
    """Fetch the files that the configuration names into the store, in order.

    Args:
        arguments: The path of the child's configuration; the command line
            when `None`.

    Returns:
        0, unless a kill ends the process first.
    """
    config = read_config(arguments)

    async def run() -> None:
        await _fetch_all(config)

    anyio.run(run, backend=config.backend)
    return 0


# The test's side.


def environment(base: Path, store: Path) -> dict[str, str]:
    """Return a child's environment, with one home and state directory for all.

    Args:
        base: The test's own directory, which holds `home` and `state`.
        store: The store's root, which `PROVSNAP_HOME` names.

    Returns:
        The variables: the test's own, with the child's module on the path.
    """
    return {
        **environment_with_paths(TESTS_ROOT),
        "HOME": str(base / "home"),
        "XDG_STATE_HOME": str(base / "state"),
        HOME_VARIABLE: str(store),
    }


class Running:
    """A child process of a test, and the lines that it has said."""

    def __init__(self, process: subprocess.Popen[bytes], errors: Path) -> None:
        """Hold a child that has started.

        Args:
            process: The process, whose standard output is a pipe.
            errors: The file that takes its standard error.
        """
        self._process = process
        self._errors = errors
        self._buffer = b""
        self.lines: list[dict[str, object]] = []

    @property
    def files(self) -> list[tuple[object, object, object]]:
        """What the child said of each file: its target, outcome, and digest."""
        return [
            (line["target"], line["outcome"], line["raw"])
            for line in self.lines
            if line["event"] == "file"
        ]

    def said(self, kind: str) -> list[dict[str, object]]:
        """Return the lines of one kind.

        Args:
            kind: The kind, as the line's `event`.

        Returns:
            The lines, in order.
        """
        return [line for line in self.lines if line["event"] == kind]

    def until(self, kind: str) -> None:
        """Read the child's lines until one of a kind, with a hang guard.

        Args:
            kind: The kind.

        Raises:
            AssertionError: If the child ends first, or says no line of the
                kind within the guard.
        """
        stdout = self._process.stdout
        if stdout is None:  # pragma: no cover - `started` always makes a pipe
            msg = "the child has no standard output"
            raise AssertionError(msg)
        guard = time.monotonic() + HANG_GUARD
        while not self._take(kind):
            left = max(0.0, guard - time.monotonic())
            ready, _, _ = select.select([stdout], [], [], left)
            data = os.read(stdout.fileno(), 1 << 16) if ready else b""
            if not data:
                msg = f"the child said no {kind} line: {self.errors()}"
                raise AssertionError(msg)
            self._buffer += data

    def signal(self, number: signal.Signals) -> None:
        """Send the child a signal.

        Args:
            number: The signal.
        """
        self._process.send_signal(number)

    def wait(self, seconds: float) -> int | None:
        """Wait for the child to end, for a while.

        Args:
            seconds: How long.

        Returns:
            Its exit status, or `None` if it still runs.
        """
        try:
            return self._process.wait(seconds)
        except subprocess.TimeoutExpired:
            return None

    def finish(self) -> int:
        """Wait for the child to end, with a hang guard, and read what it said.

        Returns:
            Its exit status, negative for the signal that ended it.
        """
        status = self._process.wait(HANG_GUARD)
        if self._process.stdout is not None:
            self._buffer += self._process.stdout.read()
        self._take(None)
        return status

    def errors(self) -> str:
        """Return what the child wrote on its standard error.

        Returns:
            The text.
        """
        return self._errors.read_text(errors="replace")

    def stop(self) -> None:
        """Kill the child if it still runs, and wait for it, with a hang guard."""
        if self._process.poll() is None:
            self._process.kill()
            self._process.wait(HANG_GUARD)
        if self._process.stdout is not None:
            self._process.stdout.close()

    def _take(self, kind: str | None) -> bool:
        # Reads each whole line held, and says whether one of the kind was
        # among them.
        found = False
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            message = json.loads(line)
            if not isinstance(message, dict):
                msg = f"a child's line is a JSON object, not {line!r}"
                raise TypeError(msg)
            self.lines.append(message)
            if message.get("event") == kind:
                found = True
        return found


@contextmanager
def started(
    base: Path, name: str, config: Config, store: Path, *, command: str = COMMAND
) -> Generator[Running]:
    """Start a child, and kill it on the way out if it still runs.

    Args:
        base: The test's own directory.
        name: The child's name, which names its files there.
        config: What the child is told.
        store: The store's root.
        command: What the child runs: `COMMAND`, or a test's own.

    Yields:
        The running child.
    """
    path = base / f"{name}.pickle"
    write_config(path, config)
    errors = base / f"{name}.stderr"
    with errors.open("wb") as stderr:
        # The command is this interpreter running a module of the tests, with
        # a configuration that the test wrote.
        process = subprocess.Popen(  # noqa: S603 - see the comment above
            [sys.executable, "-c", command, str(path)],
            cwd=base,
            env=environment(base, store),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
        )
    running = Running(process, errors)
    try:
        yield running
    finally:
        running.stop()


def catalog_rows(location: Path, scratch: Path, query: str) -> list[tuple[object, ...]]:
    """Read rows of a store's catalog at rest, from a copy.

    SQLite leaves files beside a catalog in WAL mode that it opens. So the
    test reads a copy in a scratch directory, never the store's own, as the
    store checker does. The copy is the catalog with its write-ahead log, if
    a crash left one, from which SQLite rebuilds the log's index.

    Args:
        location: The store's root.
        scratch: A directory that does not exist yet, for the copy.
        query: The query.

    Returns:
        The rows.
    """
    scratch.mkdir()
    log, _ = catalog_side_files(CATALOG)
    for path in (CATALOG, log):
        if (location / path).exists():
            shutil.copyfile(location / path, scratch / path.name)
    with closing(sqlite3.connect(scratch / CATALOG.name)) as connection:
        return [tuple(row) for row in connection.execute(query).fetchall()]

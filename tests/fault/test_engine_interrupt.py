# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Ctrl-C ends `lock` and `verify` in a process: exit 130, and nothing left behind.

Each test runs `python -m provsnap` in a child process with a new and empty
home, state directory, and store location, and the network guard of the
session, as the command-line contract test does. The child is started by
`launch`, which runs the package as `python -m provsnap` runs it. It then
reports, on a file that the test names, every thread still running but
anyio's ended workers, so that a thread that outlived the command is seen.
It also reports every Internet socket, connection, and name lookup that an
audit hook saw, so that a run that touched the network is seen too.

The runs that a signal must find in the middle of their work read from a
test plugin, `held`, installed as a distribution of its own on the child's
path (ADR 0031). Its one host is an origin of the fault server, whose
authority the child trusts through `PROVSNAP_CA_BUNDLE`. The plugin plans
one file, which the server serves as each test scripts it (`Behavior`):

- Held open, trickling without end, so that a `lock` is in the middle of
  its download when the test sends `SIGINT`.
- Served whole, and normalized into as many rows as the test asks for, so
  that `verify` has a large table to read when the signal comes.
- Answered with a 404, a failure of the plugin's host.
- Never requested, because the plugin's own `plan` raises.

The command-line contract test and the exit tests use the same plugin, so
it is here, with what starts a run of it.

`SIGINT` is sent once, never again, because a second Ctrl-C cuts short the
bridge's wait for the cleanup (ADR 0009). The test sends it once the run is
where it must be. A `lock` is there once its partial download holds a byte.
A `verify` is there once it opens the large table, where an audit hook of
the child holds the opening thread until the signal has come. No duration
is measured: each wait has a hang guard only.
"""

import contextlib
import json
import os
import runpy
import select
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from string import Template
from types import FrameType

import pytest

from fault.harness import (
    FILES,
    HANG_GUARD,
    StartServer,
    let_workers_end,
    surviving_threads,
)
from fault.scenarios import (
    File,
    Framing,
    Origin,
    Reply,
    Route,
    Scenario,
    Trickle,
    strong_etag,
)
from fault.server import (
    TESTS_ROOT,
    Certificates,
    environment_with_paths,
    installs_the_guard,
)
from provsnap._engine.bridge import PORTAL_THREAD_NAME
from provsnap._engine.settings import (
    CA_BUNDLE_VARIABLE,
    CONTACT_VARIABLE,
    HOST_LOCKS_VARIABLE,
    STORE_SHARED_VARIABLE,
)
from provsnap._net.events import EVENTS, ClosedEvent, OpenedEvent
from provsnap._store.layout import (
    BLOBS,
    HOME_VARIABLE,
    JOURNAL_NAME,
    RUNS,
    TABLE_NAME,
    TMP,
)
from storecheck import Temporary, check_store

ROOT = TESTS_ROOT.parent
"""The repository's root."""

SRC = ROOT / "src"
"""The directory of this checkout's package, first on each child's path."""

LAUNCH = "from fault.test_engine_interrupt import launch; launch()"
"""What a child runs: `python -m provsnap`, with the arguments that follow."""

REPORT_VARIABLE = "ENGINE_TEST_REPORT"
"""The variable that names the file of the child's report on its threads and
its use of the network."""

HOLD_VARIABLE = "ENGINE_TEST_HOLD_FD"
"""The variable that names the descriptor on which the child says that it
opened a table, and that asks it to hold there until `SIGINT` comes."""

PLUGIN_ID = "held"
"""The source ID that the test plugin claims."""

PLUGIN_MODULE = "provsnap_test_held_plugin"
"""The test plugin's module."""

PLUGIN_DISTRIBUTION = "provsnap-test-held-plugin"
"""The name of the distribution that supplies the test plugin."""

PLUGIN_VERSION = "1.0"
"""That distribution's version."""

RECORD_SET = "held.rows"
"""The test plugin's one record set."""

ARTIFACT = "rows.bin"
"""The name of the one file that the test plugin plans."""

TARGET = f"/files/{ARTIFACT}"
"""Where the fault server serves that file."""

HELD_LENGTH = 1 << 20
"""The length that the held file declares, which its trickle never reaches."""

SERVED = b"the rows of the held plugin\n"
"""The bytes of the file served whole."""

BATCH_ROWS = 4096
"""The most rows in one batch that the test plugin yields."""

LARGE_TABLE_ROWS = 50_000
"""The rows of the table that `verify` reads when the signal comes."""

CANARY = "held-plugin-canary-5c1d9e"
"""The text of the exception that the raising plugin's own `plan` raises."""

UNUSED_PORT = 9
"""The port of the raising plugin's host, which it never reaches."""

POLL_SECONDS = 0.01
"""How long a test waits between two looks at a child's store."""

OWN_SETTINGS = frozenset(
    {
        CONTACT_VARIABLE,
        CA_BUNDLE_VARIABLE,
        HOST_LOCKS_VARIABLE,
        STORE_SHARED_VARIABLE,
        HOME_VARIABLE,
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
"""The settings that a child never inherits, so that each test sets its own."""

RECIPE = Template("""\
name = "held-plugin"
version = "1"

[[source]]
id = "$source"
release = "1"
""").substitute(source=PLUGIN_ID)
"""A recipe that names the test plugin's source alone."""

PLUGIN_SOURCE = Template('''\
"""A plugin of the engine's process tests, whose host is the fault server."""

from types import MappingProxyType

import pyarrow as pa

from provsnap.sources import (
    BaseAdapter,
    Ceilings,
    ColumnRole,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Release,
    Resolution,
    ResponseClass,
    SelectionRule,
)

ORIGIN = "https://localhost:$port"
SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("n", pa.int64(), nullable=False),
    ]
)


class HeldAdapter(BaseAdapter):
    id = "$source"
    hosts = (ORIGIN,)
    normalize_version = 1
    record_sets = MappingProxyType(
        {
            "$record_set": RecordSetDeclaration(
                schema=SCHEMA,
                roles={
                    "_id": ColumnRole(role="key"),
                    "_public_on": ColumnRole(
                        role="date.public",
                        basis="first_public",
                        bound="exact",
                        accession=True,
                    ),
                },
                hashed=frozenset(SCHEMA.names),
                id_prefix="held.row",
                tier="exact",
                inputs="listed",
                selected_by=None,
            )
        }
    )
    selection = SelectionRule(
        parts=frozenset({"record_sets"}),
        id_pattern=None,
        default_record_sets=frozenset({"rows"}),
    )
    ceilings = Ceilings(max_requests={ORIGIN: 10}, max_bytes=1 << 30)

    async def resolve(self, context, source):
        del context, source
        return Resolution(releases=(Release(release="1", date="2026-01-01"),))

    async def plan(self, context, source, pin):
        del context, source, pin
        if "$behavior" == "raising":
            raise RuntimeError("$canary")
        request = PlannedRequest(
            url=ORIGIN + "$target",
            response_class=ResponseClass.FILE,
            normalized=True,
            size=$size,
            artifact="$artifact",
        )
        return Plan(requests=(request,), missing={})

    async def normalize(self, context, source, retrieved):
        del source
        async for _ in context.read_blob(retrieved.raw_sha256):
            pass
        for start in range(0, $rows, $batch):
            numbers = range(start, min($rows, start + $batch))
            yield (
                "$record_set",
                pa.RecordBatch.from_pydict(
                    {
                        "_id": [f"held.row:r{n:07d}" for n in numbers],
                        "_public_on": [None] * len(numbers),
                        "_public_precision": ["unknown"] * len(numbers),
                        "n": list(numbers),
                    },
                    schema=SCHEMA,
                ),
            )
''')
"""The test plugin's module, with what each test sets left to fill in."""


class Behavior(StrEnum):
    """What the test plugin's one file does."""

    HELD = "held"
    """The server trickles it without end, so the download never ends."""

    SERVED = "served"
    """The server serves it whole, and the plugin normalizes it into rows."""

    MISSING = "missing"
    """The server answers its request with a 404."""

    RAISING = "raising"
    """The plugin's own `plan` raises, so it is never requested."""


@dataclass(frozen=True, slots=True)
class Plugin:
    """The test plugin, installed for the children of one test.

    Attributes:
        site: The directory that holds its module and its distribution's
            metadata, which goes on a child's path.
        recipe: A recipe that names its source alone.
        authority: The certificate file of the fault server's authority, or
            `None` when the plugin reaches no server.
    """

    site: Path
    recipe: Path
    authority: Path | None


def install_plugin(
    base: Path,
    behavior: Behavior,
    *,
    port: int = UNUSED_PORT,
    rows: int = 0,
    authority: Path | None = None,
) -> Plugin:
    """Install the test plugin, and write a recipe that names its source.

    Args:
        base: The test's own directory, which takes a `plugin` directory and
            the recipe.
        behavior: What the plugin's file does.
        port: The port of the plugin's host on loopback.
        rows: The rows that the plugin normalizes the served file into.
        authority: The fault server's authority, which the children trust.

    Returns:
        The plugin.
    """
    site = base / "plugin"
    site.mkdir()
    size = HELD_LENGTH if behavior is Behavior.HELD else len(SERVED)
    (site / f"{PLUGIN_MODULE}.py").write_text(
        PLUGIN_SOURCE.substitute(
            port=port,
            source=PLUGIN_ID,
            record_set=RECORD_SET,
            behavior=behavior.value,
            canary=CANARY,
            target=TARGET,
            size=size,
            artifact=ARTIFACT,
            rows=rows,
            batch=BATCH_ROWS,
        )
    )
    info = site / f"{PLUGIN_MODULE}-{PLUGIN_VERSION}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        f"Name: {PLUGIN_DISTRIBUTION}\n"
        f"Version: {PLUGIN_VERSION}\n"
    )
    (info / "entry_points.txt").write_text(
        f"[provsnap.sources]\n{PLUGIN_ID} = {PLUGIN_MODULE}:HeldAdapter\n"
    )
    recipe = base / "held.toml"
    recipe.write_text(RECIPE)
    return Plugin(site=site, recipe=recipe, authority=authority)


def plugin_scenario(behavior: Behavior) -> Scenario:
    """Script the fault server's answers to the test plugin's file.

    Args:
        behavior: What the file does.

    Returns:
        The scenario, with the one origin `FILES`.
    """
    match behavior:
        case Behavior.HELD:
            steps: tuple[Trickle | File | Reply, ...] = (
                Trickle(
                    headers=(("ETag", strong_etag("held")),),
                    interval=0.01,
                    framing=Framing.LENGTH,
                    declared_length=HELD_LENGTH,
                ),
            )
        case Behavior.SERVED:
            steps = (File(SERVED, etag=strong_etag("served")),)
        case Behavior.MISSING | Behavior.RAISING:
            steps = (
                Reply(404, headers=(("Content-Type", "text/plain"),), body=b"none\n"),
            )
    return Scenario(
        origins=(Origin(FILES),), routes=(Route(FILES, "GET", TARGET, steps),)
    )


def served_plugin(
    base: Path,
    behavior: Behavior,
    start: StartServer,
    certificates: Certificates,
    *,
    rows: int = 0,
) -> Plugin:
    """Start the fault server for the test plugin, and install the plugin.

    Args:
        base: The test's own directory.
        behavior: What the plugin's file does.
        start: Starts a fault server in the test's process.
        certificates: The session's certificates.
        rows: The rows that the plugin normalizes the served file into.

    Returns:
        The plugin, whose host is the server's `FILES` origin.
    """
    server = start(plugin_scenario(behavior))
    return install_plugin(
        base,
        behavior,
        port=server.port(FILES),
        rows=rows,
        authority=certificates.authority,
    )


def child_environment(
    base: Path, plugin: Plugin | None = None, added: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return a child's environment, with new places for its home, state, and store.

    The environment keeps the network guard of the session. The home and the
    state directory are made empty; the store's root is left for the run to
    create. No setting of provsnap's own is inherited from the test's
    process.

    Args:
        base: The test's own directory, which holds `home`, `state`, and
            `store`.
        plugin: The test plugin to put on the path, with its authority, or
            `None`.
        added: Variables of the test's own, set last.

    Returns:
        The variables.
    """
    paths = [SRC, TESTS_ROOT] + ([plugin.site] if plugin is not None else [])
    environment = {
        name: value
        for name, value in environment_with_paths(*paths).items()
        if name not in OWN_SETTINGS
    }
    for variable, name in [("HOME", "home"), ("XDG_STATE_HOME", "state")]:
        directory = base / name
        directory.mkdir(exist_ok=True)
        environment[variable] = str(directory)
    environment[HOME_VARIABLE] = str(base / "store")
    if plugin is not None and plugin.authority is not None:
        environment[CA_BUNDLE_VARIABLE] = str(plugin.authority)
    return {**environment, **(added or {})}


def run_provsnap(
    base: Path,
    args: Sequence[str],
    plugin: Plugin | None = None,
    added: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `python -m provsnap` to its end in the test's own environment.

    Args:
        base: The test's own directory, the child's working directory.
        args: The arguments.
        plugin: The test plugin, or `None`.
        added: Variables of the test's own.

    Returns:
        The finished child, with its two streams as text.
    """
    # The command is this interpreter running the package, with arguments
    # that the test chose.
    return subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-m", "provsnap", *args],
        env=child_environment(base, plugin, added),
        cwd=base,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HANG_GUARD,
        check=False,
    )


def launch() -> None:
    """Run `python -m provsnap` with this process's arguments, and report.

    It runs the package's `__main__` as `python -m provsnap` does, under the
    audit hooks of `witnessed`, which writes the report.

    Raises:
        SystemExit: With the command's exit status.
    """
    witnessed(lambda: runpy.run_module("provsnap", run_name="__main__", alter_sys=True))


def witnessed(run: Callable[[], object]) -> None:
    """Run code under the launcher's audit hooks, and report what they saw.

    Once the code has ended, it lets anyio's worker threads end, and writes
    its report to the file that `ENGINE_TEST_REPORT` names, as a JSON object:

    - `threads`, the names of the threads that still run, but those that ran
      before;
    - `sockets`, an audit event for each Internet socket that the code
      made, each connection that it opened, and each name that it looked up;
    - `at_connect`, the names of the threads alive when the code first opened
      a connection to an Internet address, or `None`;
    - `at_hold`, the names of the threads alive when the code was held as it
      opened a record-set table, or `None`.

    When `ENGINE_TEST_HOLD_FD` names a descriptor, it says `ready` on it as
    the code opens a record-set table, and holds the opening thread there
    until `SIGINT` has come. The threads alive at the first connection and
    at the hold show whether the code ran in the bridge's portal thread, as
    the command-line tool runs the engine (ADR 0009).

    Args:
        run: The code, such as the package's `__main__`.
    """
    report = Path(os.environ[REPORT_VARIABLE])
    witness = Witness()
    sys.addaudithook(network_audit(witness))
    hold = os.environ.get(HOLD_VARIABLE)
    if hold is not None:
        _hold_at_the_table(int(hold), witness)
    before = set(threading.enumerate())
    try:
        run()
    finally:
        let_workers_end(before)
        threads = [thread.name for thread in surviving_threads(before)]
        report.write_text(witness.report(threads))


@dataclass
class Witness:
    """What the launcher's audit hooks saw in a child.

    Attributes:
        sockets: Each use of the network, by its audit event.
        at_connect: The threads alive at the first connection to an Internet
            address, or `None` before it.
        at_hold: The threads alive at the hold, or `None` before it.
    """

    sockets: list[str] = field(default_factory=list)
    at_connect: list[str] | None = None
    at_hold: list[str] | None = None

    def report(self, threads: list[str]) -> str:
        """Write the report as JSON.

        Args:
            threads: The names of the threads that outlived the code.

        Returns:
            The report.
        """
        return json.dumps(
            {
                "threads": threads,
                "sockets": self.sockets,
                "at_connect": self.at_connect,
                "at_hold": self.at_hold,
            }
        )


def live_threads() -> list[str]:
    """Return the names of the threads alive now.

    Returns:
        The names, sorted.
    """
    return sorted(thread.name for thread in threading.enumerate())


INTERNET = frozenset({socket.AF_INET, socket.AF_INET6})
"""The address families of the Internet, whose sockets a run must not make."""

LOOKUPS = frozenset(
    {
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
    }
)
"""The audit events of a name lookup."""


def network_audit(witness: Witness) -> Callable[[str, tuple[object, ...]], None]:
    """Make an audit hook that notes each use of the network.

    It notes, by its event and address family alone, each Internet socket
    made, each connection to an Internet address, and each name lookup, and
    the threads alive at the first such connection. The event loops' own
    pairs of local sockets are not the network.

    Args:
        witness: What the hook writes to.

    Returns:
        The hook, for `sys.addaudithook`.
    """
    seen = witness.sockets

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event == "socket.__new__" and len(args) > 1 and args[1] in INTERNET:
            seen.append(f"{event} {args[1]!r}")
            return
        inet = event == "socket.connect" and len(args) > 1 and type(args[1]) is tuple
        if inet and witness.at_connect is None:
            witness.at_connect = live_threads()
        if inet or event in LOOKUPS:
            seen.append(event)

    return audit


def _hold_at_the_table(ready: int, witness: Witness) -> None:
    # A Python handler of `SIGINT` that notes the signal and raises the
    # `KeyboardInterrupt`, as Python's own handler does; the audit hook
    # notes the threads alive, and holds the thread that opens a table until
    # the handler has run.
    interrupted = threading.Event()
    said: list[bool] = []

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        interrupted.set()
        raise KeyboardInterrupt

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event != "open" or said or not args:
            return
        path = args[0]
        if not isinstance(path, (str, bytes, os.PathLike)):
            return
        if Path(os.fsdecode(path)).name != TABLE_NAME:
            return
        said.append(True)
        witness.at_hold = live_threads()
        os.write(ready, b"ready\n")
        interrupted.wait(HANG_GUARD)

    signal.signal(signal.SIGINT, interrupt)
    sys.addaudithook(audit)


@dataclass
class Launched:
    """A child started by `launch`, and where it reports."""

    process: subprocess.Popen[str]
    report: Path

    def wait(self) -> tuple[int, str, str]:
        """Wait for the child to end, with a hang guard.

        Returns:
            Its exit status, and its standard output and error.
        """
        out, err = self.process.communicate(timeout=HANG_GUARD)
        status = self.process.returncode
        assert isinstance(status, int)
        return status, out, err

    def threads(self) -> list[str]:
        """Read the child's report: the names of the threads that outlived it.

        Returns:
            The names.
        """
        return self._read("threads")

    def sockets(self) -> list[str]:
        """Read the child's report: each use of the network that it audited.

        Returns:
            The audit events, with each socket's family.
        """
        return self._read("sockets")

    def at_connect(self) -> list[str] | None:
        """Read the child's report: the threads alive at its first connection.

        Returns:
            Their names, or `None` if it opened no Internet connection.
        """
        return self._read_or_none("at_connect")

    def at_hold(self) -> list[str] | None:
        """Read the child's report: the threads alive when its table was held.

        Returns:
            Their names, or `None` if it was never held.
        """
        return self._read_or_none("at_hold")

    def _read(self, key: str) -> list[str]:
        values = self._read_or_none(key)
        assert values is not None
        return values

    def _read_or_none(self, key: str) -> list[str] | None:
        values = json_object(json.loads(self.report.read_text()))[key]
        if values is None:
            return None
        assert isinstance(values, list)
        return [str(value) for value in values]

    def interrupt(self) -> None:
        """Send the child `SIGINT`, once."""
        self.process.send_signal(signal.SIGINT)


@contextlib.contextmanager
def launched(
    base: Path,
    args: Sequence[str],
    plugin: Plugin | None = None,
    *,
    hold: int | None = None,
    code: str = LAUNCH,
) -> Generator[Launched]:
    """Start a child through `launch`, and kill it on the way out if it still runs.

    Args:
        base: The test's own directory.
        args: The command's arguments.
        plugin: The test plugin, or `None`.
        code: What the child runs in place of `launch`, for a test of the
            launcher's own, which reports through `witnessed`.
        hold: The write end of a pipe on which the child says that it opened
            a table, and holds there until `SIGINT`; `None` for no hold. It
            is closed here once the child has it, so that the read end sees
            the pipe's end when the child ends.

    Yields:
        The running child.
    """
    report = base / "report.json"
    added = {REPORT_VARIABLE: str(report)}
    if hold is not None:
        added[HOLD_VARIABLE] = str(hold)
    try:
        # The command is this interpreter running the fixed launcher above,
        # or a test's fixed code, with the command's arguments after it.
        process = subprocess.Popen(  # noqa: S603 - see the comment above
            [sys.executable, "-c", code, *args],
            env=child_environment(base, plugin, added),
            cwd=base,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            pass_fds=() if hold is None else (hold,),
        )
    finally:
        if hold is not None:
            os.close(hold)
    try:
        yield Launched(process, report)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=HANG_GUARD)


def held_partial(store: Path) -> bool:
    """Whether a run's partial download in the store holds a byte yet.

    Args:
        store: The store's root.

    Returns:
        Whether `tmp/` holds a partial file that is not empty.
    """
    tmp = store / TMP
    if not tmp.is_dir():
        return False
    return any(
        path.name.startswith("partial-") and path.stat().st_size > 0
        for path in tmp.iterdir()
    )


def until(condition: Callable[[], bool], process: subprocess.Popen[str]) -> None:
    """Wait until a condition holds while a child runs, with a hang guard.

    Args:
        condition: The condition, such as `held_partial` of the child's store.
        process: The child, which must still run once the condition holds.

    Raises:
        AssertionError: If the child ends first, or the guard passes.
    """
    for _ in range(round(HANG_GUARD / POLL_SECONDS)):
        if condition():
            assert process.poll() is None, "the child ended before the test acted"
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(POLL_SECONDS)
        assert process.poll() is None, "the child ended before the test acted"
    msg = "the condition did not hold within the hang guard"
    raise AssertionError(msg)


def json_object(value: object) -> dict[str, object]:
    """Check that a parsed JSON value is an object, and type it as one.

    Args:
        value: The value, as `json.loads` returned it.

    Returns:
        The object's members, by name.
    """
    assert isinstance(value, dict)
    members: dict[str, object] = {}
    for name, member in value.items():
        assert isinstance(name, str)
        members[name] = member
    return members


def journal_events(store: Path) -> list[object]:
    """Read the events of the one run's journal in a store.

    Args:
        store: The store's root.

    Returns:
        The events after the journal's header line, in order.
    """
    (journal,) = (store / RUNS).glob(f"*/{JOURNAL_NAME}")
    lines = journal.read_bytes().splitlines()
    return [EVENTS.validate_json(line) for line in lines[1:]]


def read_ready(ready: int) -> None:
    """Wait for a child to say `ready` on a pipe, with a hang guard.

    Args:
        ready: The read end of the pipe.

    Raises:
        AssertionError: If the child says nothing within the guard.
    """
    readable, _, _ = select.select([ready], [], [], HANG_GUARD)
    assert readable, "the child opened no table within the hang guard"
    assert os.read(ready, 64) == b"ready\n", "the child ended before it opened a table"


def test_a_child_of_the_engine_tests_keeps_the_network_guard(tmp_path: Path) -> None:
    """The environment of every child of the engine's tests installs the guard."""
    assert installs_the_guard(child_environment(tmp_path))
    plugin = install_plugin(tmp_path, Behavior.RAISING)
    assert installs_the_guard(child_environment(tmp_path, plugin))
    # A path of the child's own alone, without the session's, loses it.
    unguarded = {**child_environment(tmp_path), "PYTHONPATH": str(SRC)}
    assert not installs_the_guard(unguarded)


def test_a_child_reports_its_threads_after_a_command(tmp_path: Path) -> None:
    """The launcher runs the package as `python -m provsnap` does, and reports."""
    with launched(tmp_path, ["--version"]) as child:
        status, out, err = child.wait()
    assert (status, err) == (0, "")
    assert out.startswith("provsnap ")
    assert child.threads() == []
    assert child.sockets() == []


AUDIT_PROBE = """
import json
import socket
import sys

from fault.test_engine_interrupt import Witness, network_audit

witness = Witness()
sys.addaudithook(network_audit(witness))
socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
socket.getaddrinfo("localhost", 9)
left, right = socket.socketpair()
left.close()
right.close()
print(json.dumps(witness.sockets))
"""
"""Code that makes an Internet socket, looks up a name, and makes a local pair."""


def test_the_launcher_s_audit_sees_an_internet_socket_and_a_lookup(
    tmp_path: Path,
) -> None:
    """The hook that the exit tests trust sees the network, and not a local pair."""
    # The command is this interpreter running the fixed code above.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", AUDIT_PROBE],
        env=child_environment(tmp_path),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HANG_GUARD,
        check=False,
    )
    assert (done.returncode, done.stderr) == (0, "")
    seen = json.loads(done.stdout)
    assert isinstance(seen, list)
    assert [str(use).split(" ", 1)[0] for use in seen] == [
        "socket.__new__",
        "socket.getaddrinfo",
    ]


WITNESS_PROBE = """
import socket
import sys

import anyio

from fault.test_engine_interrupt import witnessed
from provsnap._engine.bridge import run_blocking
from provsnap.cli import app as cli_app
from provsnap.cli.output import Invocation

runner, action, table = sys.argv[1:]


async def engine():
    if action == "connect":
        with socket.create_server(("127.0.0.1", 0)) as server:
            socket.create_connection(server.getsockname()).close()
    else:
        with open(table, "wb"):
            pass


def work(output, environ):
    del output, environ
    if runner == "bridge":
        run_blocking(engine)
    else:
        anyio.run(engine)


@cli_app.app.command()
def probe(json: bool = False) -> Invocation:
    "Connect, or open a table, through the bridge or through anyio.run."
    return Invocation(command="probe", json=json, work=work)


witnessed(lambda: sys.exit(cli_app.main(["probe"])))
"""
"""Code that adds a command whose work connects, or opens a table, run either
through the bridge, as the tool runs the engine, or through `anyio.run`, as a
tool without the bridge would; the launcher's hooks watch it."""

RUNNERS = ("bridge", "anyio.run")
"""How the probe runs its work."""


@pytest.mark.parametrize("runner", RUNNERS)
def test_the_witness_sees_the_portal_thread_at_a_connection_only_through_the_bridge(
    tmp_path: Path, runner: str
) -> None:
    """A tool that ran the engine through `anyio.run` fails the `lock` test's check."""
    table = tmp_path / TABLE_NAME
    args = [runner, "connect", str(table)]
    with launched(tmp_path, args, code=WITNESS_PROBE) as child:
        status, _, err = child.wait()
    assert (status, err) == (0, "")
    at_connect = child.at_connect()
    assert at_connect is not None
    assert (PORTAL_THREAD_NAME in at_connect) == (runner == "bridge")
    assert child.at_hold() is None


@pytest.mark.parametrize("runner", RUNNERS)
def test_the_witness_sees_the_portal_thread_at_the_hold_only_through_the_bridge(
    tmp_path: Path, runner: str
) -> None:
    """A tool that ran the engine through `anyio.run` fails the `verify` test's check.

    Both exit 130 with `interrupted`, so only the threads at the hold tell
    them apart.
    """
    table = tmp_path / TABLE_NAME
    args = [runner, "open", str(table)]
    ready, hold = os.pipe()
    with (
        os.fdopen(ready, "rb", buffering=0) as said,
        launched(tmp_path, args, hold=hold, code=WITNESS_PROBE) as child,
    ):
        read_ready(said.fileno())
        child.interrupt()
        status, _, err = child.wait()
    assert status == 130
    assert "error: interrupted: " in err
    at_hold = child.at_hold()
    assert at_hold is not None
    assert (PORTAL_THREAD_NAME in at_hold) == (runner == "bridge")
    assert child.at_connect() is None


def test_ctrl_c_during_lock_exits_130_and_leaves_no_output_and_no_blob(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_server: StartServer,
) -> None:
    """The journal closes, the partial is not promoted, and no thread survives."""
    plugin = served_plugin(tmp_path, Behavior.HELD, fault_server, fault_certificates)
    store = tmp_path / "store"
    output = tmp_path / "held.lock"
    args = ["lock", str(plugin.recipe), "--output", str(output), "--json"]
    with launched(tmp_path, args, plugin) as child:
        until(lambda: held_partial(store), child.process)
        child.interrupt()
        status, out, err = child.wait()
    assert (status, err) == (130, ""), err
    shown = json_object(json.loads(out))
    assert {key: shown[key] for key in ("command", "ok", "exit_code")} == {
        "command": "lock",
        "ok": False,
        "exit_code": 130,
    }
    assert json_object(shown["error"])["code"] == "interrupted"
    # The client opened and closed, and its `closed` event is the journal's
    # last line.
    events = journal_events(store)
    assert isinstance(events[0], OpenedEvent)
    assert isinstance(events[-1], ClosedEvent)
    # Nothing was promoted, and no output file was written. `tmp/` holds one
    # temporary: the partial, kept for a later run to resume, which holds
    # what had come of the file and no more.
    assert [path for path in (store / BLOBS).rglob("*") if path.is_file()] == []
    assert not output.exists()
    (partial,) = (store / TMP).iterdir()
    assert partial.name.startswith("partial-")
    assert 0 < partial.stat().st_size < HELD_LENGTH
    assert check_store(store, temporaries=(Temporary.PARTIAL,), root_created=True) == []
    assert child.threads() == []
    # The launcher's hook saw the run reach the plugin's host on loopback, so
    # it is not blind when an exit test's run shows no socket.
    assert child.sockets() != []
    # The run went through the bridge: its portal thread was alive when the
    # run first connected to the plugin's host.
    at_connect = child.at_connect()
    assert at_connect is not None
    assert PORTAL_THREAD_NAME in at_connect


def test_ctrl_c_during_verify_of_a_large_table_exits_130(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_server: StartServer,
) -> None:
    """The signal comes as `verify` opens the table, and no thread survives."""
    plugin = served_plugin(
        tmp_path,
        Behavior.SERVED,
        fault_server,
        fault_certificates,
        rows=LARGE_TABLE_ROWS,
    )
    lock = tmp_path / "large.lock"
    done = run_provsnap(
        tmp_path, ["lock", str(plugin.recipe), "--output", str(lock)], plugin
    )
    assert done.returncode == 0, done.stderr
    ready, hold = os.pipe()
    with (
        os.fdopen(ready, "rb", buffering=0) as said,
        launched(tmp_path, ["verify", str(lock), "--json"], hold=hold) as child,
    ):
        read_ready(said.fileno())
        child.interrupt()
        status, out, err = child.wait()
    assert (status, err) == (130, ""), err
    shown = json_object(json.loads(out))
    assert {key: shown[key] for key in ("command", "ok", "exit_code")} == {
        "command": "verify",
        "ok": False,
        "exit_code": 130,
    }
    assert json_object(shown["error"])["code"] == "interrupted"
    assert child.threads() == []
    # The run went through the bridge: its portal thread was alive when the
    # table was held.
    at_hold = child.at_hold()
    assert at_hold is not None
    assert PORTAL_THREAD_NAME in at_hold

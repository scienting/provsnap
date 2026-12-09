# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Two processes share a limit group's rate and its pauses, through the polite client.

ADR 0063 shares each group's stored time among every process of one user,
through the host-lock files, and a pause that one process draws is written
there, so every run waits it out (ADR 0064). The halved rate after a pause
stays with the run that saw the response.

Each test starts two child processes, each a client over its own transport
of one implementation that `fault.harness.TRANSPORTS` lists, on the system's
clocks. They are given one `HOME` and one `XDG_STATE_HOME` between them, in
a temporary directory, and no lock directory, so each finds the same one
from its environment, as the product does; they run in different working
directories with different `PROVSNAP_HOME` values. They meet at a barrier of
files, and each sends its first requests at once, the first to one path and
the second to another. Once the second has sent its own, the first sends one
request that draws a 503 and states one attempt, so that its call ends there
with no retry. The second waits until the first's pause is recorded, reads
the group's stored time under the lock, and signals; only then do both send
again.

The verdicts rest on the admission times that the two processes recorded in
their events, and on the stored time that the second read, and never on how
fast anything ran. Merged, two admissions are never closer than one
interval of the full rate. Nothing was admitted between the 503 and the
second's read. The stored time that it read is then the pause's end when
the pause is shared, and one interval after the admission of the 503 when
it is not, however late the second reads. The second admits nothing after
the pause was written until it ends. The first records the halved rate, and
the second, which saw no 503, records no change of its full one.
"""

import itertools
import json
import os
import pickle
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import override

import anyio
import pytest
from conftest import BACKENDS

from fakes.sinks import ListSink
from fault.harness import (
    GROUP,
    TRANSPORTS,
    Spec,
    Steady,
    Wire,
    expect,
    fetch,
    get,
    table,
)
from fault.scenarios import Origin, Reply, Route, Scenario
from fault.server import (
    TESTS_ROOT,
    Certificates,
    environment_with_paths,
    installs_the_guard,
)
from provsnap._clock import SystemClock
from provsnap._net.client import PoliteClient
from provsnap._net.errors import RetriesExhaustedError
from provsnap._net.events import (
    EVENTS,
    AttemptEvent,
    GroupRate,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
)
from provsnap._net.hostlock import HostLockFiles, lock_directory
from provsnap._net.limiter import Politeness
from provsnap._net.policy import Numbers

RATE = 20.0
"""The group's rate: an interval of 50 milliseconds."""

NUMBERS = Numbers(pause_after_503=Numbers().shortest_pause, recent_window=300.0)
"""A pause after a 503 as short as a group's shortest pause, and a recent
window longer than a child may run. The verdict on the shared pause does not
rest on how late the second process sees it, so the pause need not outlast
any delay of the second's. The first sends its later requests only once the
second has read, so its rate must stay halved for as long as the second may
take; the window outlasts `_RUN_TIMEOUT`, after which a child is stopped."""

DRAW = 0.0
"""What each process's random source draws, so that no backoff is waited.
The first's request that draws the 503 states one attempt. The client takes
it for the repeat of a call, which waits a backoff before it is sent."""

BEFORE = 4
"""How many requests each process sends before the pause."""

AFTER = 6
"""How many requests each process sends after the pause began."""

SCENARIO = Scenario(
    origins=(Origin("main"),),
    routes=(
        Route("main", "GET", "/a", (*(Reply(200),) * BEFORE, Reply(503), Reply(200))),
        Route("main", "GET", "/b", (Reply(200),)),
    ),
)
"""The first process's requests go to `/a`, whose fifth answer is a 503; the
second's go to `/b`."""

SENT = "sent"
"""The file that the second process touches once it has sent its requests
before the pause."""

PAUSED = "paused"
"""The file that the first process touches once its pause is recorded."""

READ = "read"
"""The file that the second process touches once it has read the stored time."""

_CHILD = "import sys; from fault.test_client_processes import main; main(sys.argv[1:])"
_POLL = 0.005
_PATIENCE = 60.0
_RUN_TIMEOUT = 120.0


# The child.


@dataclass(frozen=True)
class _Config:
    """What one child is told.

    Attributes:
        role: `first` or `second`.
        implementation: The name of the transport in `TRANSPORTS`.
        backend: The event loop's backend.
        signals: The directory of the barrier's files.
        certificates: The session's certificates.
    """

    role: str
    implementation: str
    backend: str
    signals: Path
    certificates: Certificates


class _Signaling(ListSink):
    """A list sink that touches a file once a pause is recorded."""

    def __init__(self, path: Path) -> None:
        """Start with no events.

        Args:
            path: The file to touch.
        """
        super().__init__()
        self._path = path

    @override
    def __call__(self, event: NetEvent) -> None:
        """Keep the event, and touch the file if it records a pause.

        Args:
            event: The event.
        """
        super().__call__(event)
        if isinstance(event, ThrottleEvent) and event.pause is not None:
            self._path.touch()


async def _wait_for(path: Path) -> None:
    with anyio.fail_after(_PATIENCE):
        while not await anyio.Path(path).exists():  # noqa: ASYNC110 - another process makes the file, and no anyio event reaches it
            await anyio.sleep(_POLL)


async def _read_stored(stored: HostLockFiles) -> datetime | None:
    # Reads the group's stored time under its lock, and leaves it as it was.
    seen: list[datetime | None] = []

    def keep(current: datetime | None) -> datetime | None:
        seen.append(current)
        return current

    with anyio.fail_after(_PATIENCE):
        while not stored.update(GROUP, keep):  # noqa: ASYNC110 - another process holds the lock, and no anyio event reaches it
            await anyio.sleep(_POLL)
    (read,) = seen
    return read


async def _first(client: PoliteClient, wire: Wire, signals: Path) -> None:
    # Sends nothing after the 503 until the second has read the stored time.
    url = wire.url("main", "/a")
    for _ in range(BEFORE):
        await fetch(client, get(url))
    await _wait_for(signals / SENT)
    await expect(
        RetriesExhaustedError,
        f'the request to "{url}" was answered with status 503 on the last of its'
        " 1 attempts",
        lambda: fetch(client, get(url, attempts_left=1)),
    )
    await _wait_for(signals / READ)
    for _ in range(AFTER):
        await fetch(client, get(url))


async def _second(
    client: PoliteClient,
    wire: Wire,
    signals: Path,
    sink: ListSink,
    stored: HostLockFiles,
) -> tuple[int, datetime | None]:
    # Returns how many events it had recorded when it saw the pause, and the
    # stored time it then read.
    url = wire.url("main", "/b")
    for _ in range(BEFORE):
        await fetch(client, get(url))
    (signals / SENT).touch()
    await _wait_for(signals / PAUSED)
    mark = len(sink.events)
    read = await _read_stored(stored)
    (signals / READ).touch()
    for _ in range(AFTER):
        await fetch(client, get(url))
    return mark, read


async def _child(config: _Config) -> dict[str, object]:
    # Sends this child's requests, and returns its directory, its events, and
    # the stored time that the second read.
    directory = lock_directory(os.environ, sys.platform, Path.home())
    stored = HostLockFiles(directory)
    clock = SystemClock()
    sink = _Signaling(config.signals / PAUSED)
    opener = TRANSPORTS[config.implementation](config.certificates)
    policies = table(Spec(("main",), rate=RATE, numbers=NUMBERS))
    mark, read = 0, None
    async with opener(SCENARIO, policies=policies, clock=clock) as wire:
        client = PoliteClient(
            wire.transport,
            origins=wire.origins.values(),
            policies=wire.policies,
            politeness=Politeness(),
            stored=stored,
            clock=clock,
            source=Steady(DRAW),
            sink=sink,
            info=wire.info,
        )
        async with client:
            (config.signals / f"{config.role}.ready").touch()
            other = "second" if config.role == "first" else "first"
            await _wait_for(config.signals / f"{other}.ready")
            if config.role == "first":
                await _first(client, wire, config.signals)
            else:
                mark, read = await _second(client, wire, config.signals, sink, stored)
    return {
        "directory": str(directory),
        "mark": mark,
        "stored": None if read is None else read.isoformat(),
        "events": [EVENTS.dump_json(event).decode() for event in sink.events],
    }


def main(arguments: list[str]) -> None:
    """Run one child and print what it recorded, as one line of JSON.

    Args:
        arguments: The path of the child's pickled configuration.
    """
    (path,) = arguments
    # The configuration is the file that the parent test wrote a moment ago.
    config = pickle.loads(Path(path).read_bytes())  # noqa: S301 - see the comment above
    if not isinstance(config, _Config):
        msg = "a child's configuration is a _Config"
        raise TypeError(msg)

    async def run() -> dict[str, object]:
        return await _child(config)

    report = anyio.run(run, backend=config.backend)
    sys.stdout.write(json.dumps(report) + "\n")


# The test's side.


@dataclass(frozen=True)
class _Report:
    """What one child recorded.

    Attributes:
        directory: The host-lock directory it found.
        mark: How many events it had recorded when it saw the pause.
        stored: The group's stored time that it read once it saw the pause,
            or `None` if it read none.
        events: Its events.
    """

    directory: Path
    mark: int
    stored: datetime | None
    events: tuple[NetEvent, ...]

    def of_kind[E: NetEvent](self, kind: type[E], *, after: int = 0) -> list[E]:
        """Return the events of one class, from the index `after` on.

        Args:
            kind: The class.
            after: The index of the first event to look at.

        Returns:
            The events.
        """
        return [event for event in self.events[after:] if isinstance(event, kind)]


def _environment(tmp_path: Path, role: str) -> dict[str, str]:
    return {
        **environment_with_paths(TESTS_ROOT),
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PROVSNAP_HOME": str(tmp_path / f"store-{role}"),
    }


def _run(
    tmp_path: Path, configs: dict[str, Callable[[Path], _Config]]
) -> dict[str, _Report]:
    signals = tmp_path / "signals"
    signals.mkdir()
    (tmp_path / "home").mkdir()
    with ExitStack() as stack:
        children: dict[str, subprocess.Popen[str]] = {}
        for role, make in configs.items():
            work = tmp_path / f"work-{role}"
            work.mkdir()
            (tmp_path / f"store-{role}").mkdir()
            config = tmp_path / f"{role}.pickle"
            config.write_bytes(pickle.dumps(make(signals)))
            children[role] = stack.enter_context(
                subprocess.Popen(  # noqa: S603 - this interpreter, running this module
                    [sys.executable, "-c", _CHILD, str(config)],
                    cwd=work,
                    env=_environment(tmp_path, role),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
            # Runs before the context above closes, which waits for the child.
            stack.callback(_kill, children[role])
        return {role: _report(child) for role, child in children.items()}


def _kill(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.kill()


def _report(child: subprocess.Popen[str]) -> _Report:
    out, err = child.communicate(timeout=_RUN_TIMEOUT)
    assert child.returncode == 0, err
    found = json.loads(out)
    stored = found["stored"]
    return _Report(
        directory=Path(found["directory"]),
        mark=found["mark"],
        stored=None if stored is None else datetime.fromisoformat(stored),
        events=tuple(EVENTS.validate_json(event) for event in found["events"]),
    )


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("implementation", sorted(TRANSPORTS))
def test_a_pause_that_one_process_draws_holds_the_other(
    tmp_path: Path,
    fault_certificates: Certificates,
    implementation: str,
    backend: str,
) -> None:
    """The second finds the first's pause in the stored time, and waits it out.

    It then sends at its full rate; the first halves its own.
    """
    reports = _run(
        tmp_path,
        {
            role: (
                lambda signals, role=role: _Config(
                    role, implementation, backend, signals, fault_certificates
                )
            )
            for role in ("first", "second")
        },
    )
    first, second = reports["first"], reports["second"]
    # Each found the one directory from the variables they share.
    expected = lock_directory(
        _environment(tmp_path, "first"), sys.platform, tmp_path / "home"
    )
    assert [first.directory, second.directory] == [expected, expected]
    assert sorted(path.name for path in expected.iterdir()) == [GROUP]
    # Merged, two admissions are never closer than one interval of the full rate.
    attempts = [*first.of_kind(AttemptEvent), *second.of_kind(AttemptEvent)]
    merged = sorted(event.wall for event in attempts)
    assert len(merged) == 2 * (BEFORE + AFTER) + 1
    interval = timedelta(seconds=1 / RATE)
    assert all(
        later - earlier >= interval for earlier, later in itertools.pairwise(merged)
    )
    # The first drew the pause.
    (pause,) = [
        event for event in first.of_kind(ThrottleEvent) if event.pause is not None
    ]
    assert pause.pause is not None
    end = pause.wall + timedelta(seconds=pause.pause)
    # Nothing was admitted between the 503 and the second's read, which
    # found the pause's end in the file that both processes read.
    assert second.stored == end
    # The first runs at half its rate after the pause.
    halved = RATE * NUMBERS.rate_after_pause
    assert pause.rate == halved
    later = [
        event.wall for event in first.of_kind(AttemptEvent) if event.wall > pause.wall
    ]
    assert len(later) == AFTER
    assert min(later) >= end
    gaps = [b - a for a, b in itertools.pairwise(later)]
    assert all(gap >= timedelta(seconds=1 / halved) for gap in gaps)
    # The second saw no 503: it sent nothing from the pause's record until its
    # end, and its rate stayed the full one it opened with.
    after = second.of_kind(AttemptEvent, after=second.mark)
    assert len(after) == AFTER
    assert min(event.wall for event in after) >= end
    opened = second.events[0]
    assert isinstance(opened, OpenedEvent)
    assert opened.rates == (GroupRate(group=GROUP, rate=RATE),)
    assert second.of_kind(ThrottleEvent) == []


def test_a_child_installs_the_network_guard(tmp_path: Path) -> None:
    """A child's environment keeps the session's path, which installs the guard."""
    assert installs_the_guard(_environment(tmp_path, "first"))

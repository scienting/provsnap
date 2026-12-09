# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Two processes share one limit group's stored time through the host lock.

ADR 0063 shares a group's rate, and any pause, among every process of one
user, whatever its working directory or store. Each test starts two child
processes, each this file run as a script, with one `HOME` and one
`XDG_STATE_HOME` in a temporary directory between them, and with different
working directories and different `PROVSNAP_HOME` values. Neither is given a
directory: each finds the host-lock directory from its own environment, as
the product does.

A child drives `HostLockFiles.update` with a loop and an admission rule of
its own, which stand in for the limiter. A request is admitted when the
stored time has come, and the stored time then becomes the admission time
plus one interval of the policy's rate. Until then the child waits outside
the lock, and then reads the stored time again. A busy lock is tried again
after the policy's `lock_retry`. A pause moves the stored time to at least
its end.

Each child records the times that it reads under the lock, so the verdicts
rest on exact times and never on how fast anything ran. Merged, the
admissions are never closer than one interval, and none that follows a
pause comes before its end. The children meet at a barrier of files before
they start, so that their admissions overlap.
"""

import fcntl
import itertools
import json
import os
import resource
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from provsnap._clock import SystemClock
from provsnap._net.errors import HostLockUnusableError
from provsnap._net.hostlock import HostLockFiles, lock_directory
from provsnap._net.policy import GroupPolicy, Host, HostKind, Numbers

POLICY = GroupPolicy(
    name="two-processes",
    hosts=(Host(host="localhost", port=8443, kind=HostKind.API),),
    rate=40.0,
    connections=1,
    numbers=Numbers(pause_after_503=0.25, shortest_pause=0.25),
)
"""A group whose interval, 25 milliseconds, and pause, 250 milliseconds, are
short, so that each test waits a fraction of a second."""

INTERVAL = timedelta(seconds=1 / POLICY.rate)
"""The least time between two admissions of the group."""

PAUSE = timedelta(seconds=POLICY.numbers.pause_after_503)
"""The pause that a child writes."""

START = datetime(2026, 12, 1, 9, 30, 0, 250000, tzinfo=UTC)
"""A time that a child stores where only storing matters."""

ADMISSIONS = 8
"""How many admissions a child records in each step that admits."""

_POLL = 0.005
"""How often a child looks for the file it waits for, in seconds."""

_PATIENCE = 60.0
"""How long a child waits for a file before it gives up, in seconds."""

_RUN_TIMEOUT = 120.0
"""How long the test waits for a child to finish, in seconds."""


# The child


@dataclass
class _Child:
    """One child process: its host-lock files, its signals, and its records."""

    files: HostLockFiles
    signals: Path
    name: str
    clock: SystemClock = field(default_factory=SystemClock)
    records: list[dict[str, str | int]] = field(default_factory=list)

    def run(self, steps: list[str]) -> None:
        """Run each step in turn.

        Args:
            steps: Each `meet:<names>`, `admit:<count>`, `pause`, or
                `await:<signal>`.
        """
        for index, step in enumerate(steps):
            kind, _, argument = step.partition(":")
            if kind == "meet":
                (self.signals / f"{self.name}.ready").touch()
                for peer in argument.split(","):
                    self._await(self.signals / f"{peer}.ready")
            elif kind == "admit":
                for _ in range(int(argument)):
                    self._record(index, "admit", self._admit())
            elif kind == "pause":
                self._record(index, "pause", self._pause())
                (self.signals / "paused").touch()
            elif kind == "await":
                self._await(self.signals / argument)
            else:
                msg = f"unknown step {step}"
                raise SystemExit(msg)

    def _admit(self) -> datetime:
        while True:
            outcome: list[tuple[bool, datetime]] = []

            def admit(
                stored: datetime | None,
                outcome: list[tuple[bool, datetime]] = outcome,
            ) -> datetime:
                now = self.clock.wall()
                if stored is None or stored <= now:
                    outcome.append((True, now))
                    return now + INTERVAL
                outcome.append((False, stored))
                return stored

            if not self._update(admit):
                continue
            ((admitted, when),) = outcome
            if admitted:
                return when
            # Wait outside the lock, then read the stored time again.
            time.sleep(max(0.0, (when - self.clock.wall()).total_seconds()))

    def _pause(self) -> datetime:
        ends: list[datetime] = []

        def pause(stored: datetime | None) -> datetime:
            end = self.clock.wall() + PAUSE
            ends.append(end)
            return end if stored is None or stored < end else stored

        while not self._update(pause):
            pass
        return ends[-1]

    def _update(self, change: Callable[[datetime | None], datetime | None]) -> bool:
        if self.files.update(POLICY.name, change):
            return True
        time.sleep(POLICY.numbers.lock_retry)
        return False

    def _await(self, path: Path) -> None:
        deadline = time.monotonic() + _PATIENCE
        while not path.exists():
            if time.monotonic() > deadline:
                msg = f"{self.name} waited too long for {path.name}"
                raise SystemExit(msg)
            time.sleep(_POLL)

    def _record(self, step: int, kind: str, moment: datetime) -> None:
        self.records.append({"step": step, "kind": kind, "time": moment.isoformat()})


def _steps(arguments: list[str]) -> dict[str, object]:
    # Find the directory, run the steps, and return the records.
    signals, name, *steps = arguments
    directory = lock_directory(os.environ, sys.platform, Path.home())
    child = _Child(HostLockFiles(directory), Path(signals), name)
    child.run(steps)
    return {"directory": str(directory), "records": child.records}


def _fork(arguments: list[str]) -> dict[str, object]:
    # Fork while the lock is held, keep the forked child alive, and look whether
    # the lock is free once the update has returned. A process of its own runs
    # this, because a fork in a process with several threads is unsafe.
    (directory,) = arguments
    files = HostLockFiles(Path(directory))
    release, hold = os.pipe()
    forked: list[int] = []

    def fork(_: datetime | None) -> datetime:
        sys.stdout.flush()
        pid = os.fork()
        if pid == 0:
            os.close(hold)
            os.read(release, 1)  # Returns when the parent closes its end.
            os._exit(0)
        forked.append(pid)
        return START

    updated = files.update(POLICY.name, fork)
    free = _is_free(files.lock_file(POLICY.name))
    os.close(hold)
    os.waitpid(forked[0], 0)
    return {"updated": updated, "free_while_the_fork_lives": free}


def _is_free(path: Path) -> bool:
    handle = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(handle)
    return True


def _write_refused(arguments: list[str]) -> dict[str, object]:
    # Limit the size of the files that this process may write, below one stored
    # time, and update. Python ignores the signal that the limit sends, so the
    # write fails with `EFBIG`. A process of its own runs this, because the
    # limit would hit the test session's own files.
    directory, limit = arguments
    files = HostLockFiles(Path(directory))
    assert files.update(POLICY.name, lambda _: None)
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (int(limit), hard))
    try:
        files.update(POLICY.name, lambda _: START)
    except HostLockUnusableError as error:
        return {"exact": type(error) is HostLockUnusableError, "message": str(error)}
    return {"exact": False, "message": None}


_CASES: dict[str, Callable[[list[str]], dict[str, object]]] = {
    "steps": _steps,
    "fork": _fork,
    "write-refused": _write_refused,
}


def main(arguments: list[str]) -> None:
    """Run one child's case and print what it found, as one line of JSON.

    Args:
        arguments: The case, `steps`, `fork`, or `write-refused`, and its own
            arguments.
    """
    case, *rest = arguments
    sys.stdout.write(json.dumps(_CASES[case](rest)) + "\n")


# The test's side


@dataclass(frozen=True)
class _Report:
    """What one child found and recorded."""

    directory: Path
    admissions: list[tuple[int, datetime]]
    pauses: list[datetime]

    def admitted(self, step: int | None = None) -> list[datetime]:
        """Return the admission times, of one step or of all.

        Args:
            step: The step's index, or `None` for every step.

        Returns:
            The times, in the order the child recorded them.
        """
        return [moment for at, moment in self.admissions if step is None or at == step]


def _environment(tmp_path: Path, name: str) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PROVSNAP_HOME": str(tmp_path / f"store-{name}"),
    }


def _run(tmp_path: Path, plan: dict[str, list[str]]) -> dict[str, _Report]:
    signals = tmp_path / "signals"
    signals.mkdir()
    (tmp_path / "home").mkdir()
    with ExitStack() as stack:
        children: dict[str, subprocess.Popen[str]] = {}
        for name, steps in plan.items():
            work = tmp_path / f"work-{name}"
            work.mkdir()
            (tmp_path / f"store-{name}").mkdir()
            children[name] = stack.enter_context(
                subprocess.Popen(  # noqa: S603 - the interpreter itself, running this file
                    [sys.executable, __file__, "steps", str(signals), name, *steps],
                    cwd=work,
                    env=_environment(tmp_path, name),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
            # Runs before the context above closes, which waits for the child.
            stack.callback(_kill, children[name])
        return {name: _report(child) for name, child in children.items()}


def _kill(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.kill()


def _report(child: subprocess.Popen[str]) -> _Report:
    out, err = child.communicate(timeout=_RUN_TIMEOUT)
    assert child.returncode == 0, err
    found = json.loads(out)
    records = found["records"]
    return _Report(
        directory=Path(found["directory"]),
        admissions=[
            (record["step"], datetime.fromisoformat(record["time"]))
            for record in records
            if record["kind"] == "admit"
        ],
        pauses=[
            datetime.fromisoformat(record["time"])
            for record in records
            if record["kind"] == "pause"
        ],
    )


def _too_close(reports: dict[str, _Report]) -> list[tuple[datetime, datetime]]:
    # Every pair of admissions, of either child, that lie closer than an interval.
    merged = sorted(
        moment for report in reports.values() for moment in report.admitted()
    )
    return [(a, b) for a, b in itertools.pairwise(merged) if b - a < INTERVAL]


def _nothing_in(tmp_path: Path, prefix: str) -> bool:
    return all(not any(path.iterdir()) for path in tmp_path.glob(f"{prefix}-*"))


def test_two_processes_share_one_groups_rate(tmp_path: Path) -> None:
    """Merged, the admissions of both are never closer than one interval."""
    meet, admit = "meet:a,b", f"admit:{ADMISSIONS}"
    reports = _run(tmp_path, {"a": [meet, admit], "b": [meet, admit]})
    assert [len(report.admitted()) for report in reports.values()] == [ADMISSIONS] * 2
    assert _too_close(reports) == []
    # Each found one directory from the shared variables, and only the lock is in it.
    expected = lock_directory(
        _environment(tmp_path, "a"), sys.platform, tmp_path / "home"
    )
    assert [report.directory for report in reports.values()] == [expected, expected]
    assert sorted(path.name for path in expected.iterdir()) == [POLICY.name]
    assert _nothing_in(tmp_path, "work")
    assert _nothing_in(tmp_path, "store")


def test_a_pause_that_one_process_writes_holds_the_other(tmp_path: Path) -> None:
    """After the pause is written, the other admits nothing before it ends."""
    meet, admit = "meet:a,b", f"admit:{ADMISSIONS}"
    reports = _run(
        tmp_path,
        {
            "a": [meet, admit, "pause", admit],
            "b": [meet, admit, "await:paused", admit],
        },
    )
    (end,) = reports["a"].pauses
    after = reports["b"].admitted(3)
    assert len(after) == ADMISSIONS
    assert [moment for moment in after if moment < end] == []
    assert [moment for moment in reports["a"].admitted(3) if moment < end] == []
    assert _too_close(reports) == []


def _run_case(case: str, *arguments: str) -> object:
    # Run one child alone, in the session's environment, and return its report.
    run = subprocess.run(  # noqa: S603 - the interpreter itself, running this file
        [sys.executable, __file__, case, *arguments],
        capture_output=True,
        text=True,
        timeout=_RUN_TIMEOUT,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    report: object = json.loads(run.stdout)
    return report


def test_a_child_keeps_the_network_guard(tmp_path: Path) -> None:
    """A child's environment keeps the session's path, which installs the guard.

    The children run this file, which imports nothing of the tests, so the
    probe reads the guard through the `_guards` package that the session's
    `sitecustomize.py` puts on the child's path.
    """
    probe = (
        "from _guards.network import process_guard; print(process_guard().installed)"
    )
    # The command is the interpreter itself, running the fixed code above.
    run = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", probe],
        env=_environment(tmp_path, "a"),
        capture_output=True,
        text=True,
        timeout=_RUN_TIMEOUT,
        check=False,
    )
    assert (run.returncode, run.stdout) == (0, "True\n"), run.stderr


def test_a_child_forked_during_an_update_keeps_no_lock(tmp_path: Path) -> None:
    """The lock is let go before the file is closed, so a fork's copy holds none."""
    report = _run_case("fork", str(tmp_path / "locks"))
    assert report == {"updated": True, "free_while_the_fork_lives": True}


def test_a_write_that_the_system_refuses_is_the_locks_error(tmp_path: Path) -> None:
    """A write past the limit on a file's size fails as the store error."""
    directory = tmp_path / "locks"
    stored = START.replace(tzinfo=None).isoformat(timespec="microseconds")
    for limit in (0, 10):
        report = _run_case("write-refused", str(directory), str(limit))
        assert report == {
            "exact": True,
            "message": f"the host-lock file {directory / POLICY.name} cannot be"
            " written (EFBIG)",
        }
        # A write cut short leaves no time that a later update could read.
        assert (directory / POLICY.name).read_bytes() == stored[:limit].encode()
        seen: list[datetime | None] = []
        assert HostLockFiles(directory).update(POLICY.name, seen.append)
        assert seen == [None]


if __name__ == "__main__":
    main(sys.argv[1:])

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the hash-seed launcher in `tests/_guards/hash_seed.py`.

The unit tests run the launcher's `main` with a fake `exec`, which records
the command instead of replacing this process, and a fake source of random
seeds. The subprocess tests start the launcher as the pixi tasks do. They
show that the seed reaches the command before its interpreter starts, and a
process forked from it, as `mutmut` forks its workers, and that the
command's exit status is the launcher's. The last tests check the pixi
tasks: each that runs the tests goes through the launcher, and only those
that the gate runs set the gate's flag.
"""

import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

import pytest

from _guards import gate, hash_seed
from _guards.syntax import REPOSITORY

_LAUNCHER = REPOSITORY / "tests" / "_guards" / "hash_seed.py"

_LAUNCH = "python -I tests/_guards/hash_seed.py "
"""How a pixi task starts a command through the launcher."""

_TEST_RUN = re.compile(r"\b(?:pytest|mutmut run)\b")
"""A command that runs the tests: pytest, or `mutmut run`, which runs pytest."""

_SEED = hash_seed.SEED_VARIABLE


class Launched(Exception):  # noqa: N818 - it marks a launch, not an error
    """Raised by `FakeExec` where the real `exec` would replace the process."""

    def __init__(self, file: str, args: list[str], env: Mapping[str, str]) -> None:
        """Record what the launcher asked to run.

        Args:
            file: The program, which `exec` would look up on `PATH`.
            args: The program's arguments, starting with its name.
            env: The program's environment.
        """
        super().__init__(file)
        self.file = file
        # `args` is taken: every exception keeps its own arguments there.
        self.argv = args
        self.env = dict(env)


class FakeExec:
    """Stands in for `os.execvpe`: raises `Launched`, or the given error."""

    def __init__(self, error: OSError | None = None) -> None:
        """Choose what a launch does.

        Args:
            error: The error that `exec` raises, such as for a missing
                program; `None` to record the launch instead.
        """
        self.error = error

    def __call__(self, file: str, args: list[str], env: Mapping[str, str]) -> NoReturn:
        """Fail the launch, or record it by raising `Launched`.

        Args:
            file: The program.
            args: The program's arguments, starting with its name.
            env: The program's environment.

        Raises:
            OSError: The error given to the fake.
            Launched: Otherwise, with the launch's arguments.
        """
        if self.error is not None:
            raise self.error
        raise Launched(file, args, env)


class FakeDraw:
    """Stands in for `secrets.randbelow`: returns a fixed value and notes each bound."""

    def __init__(self, value: int) -> None:
        """Fix the value that every draw returns.

        Args:
            value: The drawn value.
        """
        self.value = value
        self.bounds: list[int] = []

    def __call__(self, bound: int) -> int:
        """Note the bound and return the fixed value.

        Args:
            bound: The exclusive upper bound of the draw.

        Returns:
            The fixed value.
        """
        self.bounds.append(bound)
        return self.value


@pytest.mark.parametrize("value", ["0", "1", "007", "2026", "4294967295"])
def test_a_seed_from_0_to_the_largest_is_read_as_given(value: str) -> None:
    """Decimal digits up to `2**32 - 1` are a seed, kept exactly as written."""
    assert hash_seed.read_seed({_SEED: value}) == value


@pytest.mark.parametrize("environ", [{}, {_SEED: ""}], ids=["unset", "empty"])
def test_an_unset_or_empty_seed_is_no_seed(environ: dict[str, str]) -> None:
    """Python draws a random seed for an empty variable too, so neither is a seed."""
    assert hash_seed.read_seed(environ) is None


@pytest.mark.parametrize(
    "value",
    [
        "random",
        "-1",
        "+1",
        " 1",
        "1 ",
        "1.0",
        "1e3",
        "0x10",
        "\N{ARABIC-INDIC DIGIT ONE}",
        "4294967296",
        "99999999999",
        "9" * 5000,
    ],
)
def test_any_other_seed_is_an_error(value: str) -> None:
    """`random` and every value that is not a decimal integer in range fail.

    The last value has more digits than `int` converts by default, so the
    check must not convert it.
    """
    with pytest.raises(
        hash_seed.SeedError, match="not an integer from 0 to 4294967295"
    ):
        hash_seed.read_seed({_SEED: value})


def test_a_recorded_seed_is_the_variable_the_interpreter_honors() -> None:
    """A seed is recorded only when it is set and the interpreter reads it."""
    assert hash_seed.recorded_seed({_SEED: "5"}, ignores_environment=False) == "5"
    with pytest.raises(hash_seed.SeedError, match="PYTHONHASHSEED is unset"):
        hash_seed.recorded_seed({}, ignores_environment=False)
    with pytest.raises(hash_seed.SeedError, match="started with -E or -I"):
        hash_seed.recorded_seed({_SEED: "5"}, ignores_environment=True)


@pytest.mark.parametrize("value", [0, 2026, hash_seed.MAX_SEED])
def test_a_seed_is_drawn_below_2_to_the_32_when_none_is_set(value: int) -> None:
    """With no seed set, one is drawn from the whole range that Python accepts."""
    draw = FakeDraw(value)
    assert hash_seed.choose_seed({}, draw) == str(value)
    assert draw.bounds == [2**32]


def test_the_callers_seed_is_kept_and_nothing_is_drawn() -> None:
    """A seed that the caller set repeats their run, so it wins."""
    draw = FakeDraw(1)
    assert hash_seed.choose_seed({_SEED: "42"}, draw) == "42"
    assert draw.bounds == []


def _launch(environ: dict[str, str], *argv: str, draw: int = 7) -> Launched:
    with pytest.raises(Launched) as launched:
        hash_seed.main(list(argv), environ, execute=FakeExec(), draw=FakeDraw(draw))
    return launched.value


def test_the_launcher_runs_the_command_with_a_drawn_seed() -> None:
    """The command and its arguments run with the caller's environment and a seed."""
    environ = {"PATH": "/usr/bin", "PROVSNAP_CHECK": "1", _SEED: ""}
    launched = _launch(environ, "pytest", "-k", "seed", draw=3141592653)
    assert launched.file == "pytest"
    assert launched.argv == ["pytest", "-k", "seed"]
    assert launched.env == {**environ, _SEED: "3141592653"}


def test_the_launcher_passes_on_the_callers_seed() -> None:
    """`PYTHONHASHSEED=<seed> pixi run test` repeats the run with that seed."""
    launched = _launch({_SEED: "2718281828"}, "pytest")
    assert launched.env == {_SEED: "2718281828"}


def test_the_launcher_prints_the_seed_before_the_command_starts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The line is in the run's output, whatever the command itself prints."""
    _launch({}, "pytest", "-q", draw=1618033988)
    assert capsys.readouterr().err == (
        "hash seed: PYTHONHASHSEED=1618033988"
        " (set it to repeat this run's hash order)\n"
    )


def test_the_launcher_refuses_a_seed_that_records_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`random` would leave the run unrecorded, so nothing runs."""
    status = hash_seed.main(
        ["pytest"], {_SEED: "random"}, execute=FakeExec(), draw=FakeDraw(1)
    )
    assert status == hash_seed.USAGE_ERROR == pytest.ExitCode.USAGE_ERROR
    assert capsys.readouterr().err == (
        "hash_seed: PYTHONHASHSEED is 'random', not an integer from 0 to"
        " 4294967295; set it to such an integer to repeat a run, or unset it to"
        " draw one at random\n"
    )


def test_the_launcher_needs_a_command(capsys: pytest.CaptureFixture[str]) -> None:
    """With nothing to run, the launcher prints its usage."""
    status = hash_seed.main([], {}, execute=FakeExec(), draw=FakeDraw(1))
    assert status == hash_seed.USAGE_ERROR
    assert "usage: hash_seed.py COMMAND" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (FileNotFoundError(2, "No such file or directory"), 127),
        (NotADirectoryError(20, "Not a directory"), 127),
        (PermissionError(13, "Permission denied"), 126),
    ],
    ids=["not-found", "path-ends-in-a-file", "cannot-run"],
)
def test_a_command_that_cannot_start_gets_a_shells_status(
    *, capsys: pytest.CaptureFixture[str], error: OSError, status: int
) -> None:
    """A failed `exec` exits as a shell would, not with pytest's status 1.

    `os.execvpe` raises `NotADirectoryError` for a missing command when the
    last entry of `PATH` that it tries is a file.
    """
    result = hash_seed.main(["pytest"], {}, execute=FakeExec(error), draw=FakeDraw(1))
    assert result == status
    assert capsys.readouterr().err.endswith(f"hash_seed: pytest: {error.strerror}\n")


# The probe prints the seed it was given and the hash of a string, then exits
# with a status that pytest never uses, to show that the status passes through.
_PROBE = """\
import os, sys
print(os.environ["PYTHONHASHSEED"], hash("provsnap"))
sys.exit(9)
"""

# This probe prints the same from a process forked from it, as `mutmut` runs
# each mutant's tests, and exits with the forked process's status.
_FORKING_PROBE = """\
import os, sys
pid = os.fork()
if pid == 0:
    print(os.environ["PYTHONHASHSEED"], hash("provsnap"), flush=True)
    os._exit(0)
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
"""


def _environment(seed: str | None, **variables: str) -> dict[str, str]:
    """Copy this process's environment, with another seed or none.

    Args:
        seed: The value of `PYTHONHASHSEED`, or `None` to leave it unset.
        **variables: Other variables to set.

    Returns:
        The environment for a child process.
    """
    environ = {name: value for name, value in os.environ.items() if name != _SEED}
    if seed is not None:
        environ[_SEED] = seed
    return {**environ, **variables}


def _run(
    command: list[str], environ: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    # The command is this interpreter, or the launcher running it, on fixed code
    # from this file.
    return subprocess.run(  # noqa: S603 - see the comment above
        command,
        env=environ,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _launch_python(code: str, environ: Mapping[str, str]) -> tuple[int, str]:
    """Run a probe through the launcher, and check the seed that it hashed with.

    The probe's hash must equal the hash in an interpreter started directly
    with the seed that the launcher printed, so that seed was in place before
    the probe's interpreter started.

    Args:
        code: The probe, which prints the seed it was given and the hash of
            `"provsnap"`.
        environ: The launcher's environment.

    Returns:
        The probe's exit status and the seed it was given.
    """
    launch = [sys.executable, "-I", str(_LAUNCHER), sys.executable, "-c", code]
    result = _run(launch, environ)
    printed = result.stdout.split()
    assert len(printed) == 2, result.stdout + result.stderr
    seed, hashed = printed
    assert hash_seed.seed_line(seed) in result.stderr.splitlines(), result.stderr
    direct = _run(
        [sys.executable, "-c", 'print(hash("provsnap"))'], {**environ, _SEED: seed}
    )
    assert direct.returncode == 0, direct.stderr
    assert int(hashed) == int(direct.stdout)
    return result.returncode, seed


@pytest.mark.parametrize(
    "given", [None, "0", "1234567"], ids=["drawn", "zero", "given"]
)
def test_the_command_starts_with_the_seed(given: str | None) -> None:
    """The seed is printed and in place before the command's interpreter starts.

    The command also exits with its own status.
    """
    status, seed = _launch_python(_PROBE, _environment(given))
    assert status == 9
    if given is None:
        assert 0 <= int(seed) <= hash_seed.MAX_SEED
    else:
        assert seed == given


def test_a_process_forked_from_the_command_keeps_the_seed() -> None:
    """A forked process hashes with the seed that the launcher printed.

    `mutmut` runs pytest with `pytest.main`, in its own process and in
    processes forked from it, and starts no new interpreter for it. A forked
    process keeps its parent's hash seed, so every run of `pixi run mutation`
    hashes with the one seed that the launcher printed.
    """
    status, _ = _launch_python(_FORKING_PROBE, _environment(None))
    assert status == 0


@pytest.mark.parametrize("path_ends_in", ["a-directory", "a-file"])
def test_a_command_that_is_not_found_exits_with_127(
    tmp_path: Path, path_ends_in: str
) -> None:
    """The real `exec` reports a missing program as a shell does.

    `PATH` holds only an empty directory or a file, and the caller's seed is
    removed, so this test's environment cannot change the result. A `PATH`
    that ends in a file makes `exec` raise `NotADirectoryError`.
    """
    search = tmp_path / path_ends_in
    if path_ends_in == "a-file":
        search.write_text("", encoding="utf-8")
    else:
        search.mkdir()
    result = _run(
        [sys.executable, "-I", str(_LAUNCHER), "no-such-command-for-provsnap"],
        _environment(None, PATH=str(search)),
    )
    assert result.returncode == hash_seed.NOT_FOUND, result.stderr
    assert "hash_seed: no-such-command-for-provsnap: " in result.stderr


def _pixi_tasks() -> dict[str, dict[str, Any]]:
    pixi = tomllib.loads((REPOSITORY / "pixi.toml").read_text(encoding="utf-8"))
    tables = [
        pixi.get("tasks", {}),
        *(feature.get("tasks", {}) for feature in pixi.get("feature", {}).values()),
    ]
    return {
        name: {"cmd": task} if isinstance(task, str) else task
        for table in tables
        for name, task in table.items()
    }


def _reached_from(tasks: Mapping[str, Mapping[str, Any]], root: str) -> set[str]:
    """Follow `depends-on` from a task to every task that it runs.

    Args:
        tasks: Every task, by name.
        root: The task to start from.

    Returns:
        The names of `root` and every task that it runs.
    """
    reached: set[str] = set()
    todo = [root]
    while todo:
        name = todo.pop()
        if name in reached:
            continue
        reached.add(name)
        todo.extend(
            entry if isinstance(entry, str) else entry["task"]
            for entry in tasks[name].get("depends-on", [])
        )
    return reached


def test_every_pixi_task_that_runs_the_tests_records_its_hash_seed() -> None:
    """Each pytest or `mutmut run` in a task's command starts through the launcher.

    The gate's flag is set on exactly the tasks that `check` runs, so a task
    outside the gate can do what the gate refuses: `live` runs the live suite,
    and `mutation` its own Hypothesis profile.
    """
    tasks = _pixi_tasks()
    in_the_gate = _reached_from(tasks, "check")
    runs_tests: set[str] = set()
    for name, task in tasks.items():
        command = str(task.get("cmd", ""))
        starts = [match.start() for match in _TEST_RUN.finditer(command)]
        if not starts:
            continue
        runs_tests.add(name)
        for start in starts:
            assert command[:start].endswith(_LAUNCH), (name, command)
        flagged = task.get("env", {}).get(gate.CHECK_FLAG) == "1"
        assert flagged is (name in in_the_gate), name
    assert runs_tests == {"test", "cov", "doctest", "live", "mutation"}
    assert runs_tests & in_the_gate == {"test", "cov", "doctest"}
    assert tasks["live"]["env"] == {gate.LIVE_FLAG: "1"}

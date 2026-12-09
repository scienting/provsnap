# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The contract of the command-line tool, run as a process (ADR 0012).

Each test runs `python -m provsnap`, the same `main` as the `provsnap`
command, in a child process, and checks its exit status and every byte it
writes: `--version`, help, and the usage errors, in text and as one JSON
object. Some run it with a standard stream whose reader went away, whose
disk is full, or whose descriptor is closed. Each child gets a new and
empty home, state directory, and store location. It keeps the network guard
of the session.

The commands `lock`, `verify`, `gc`, and `store rebuild` each run once with
`--json`, and the object's shape is checked (ADR 0012). One case reaches
each exit status that the commands can end with (ADR 0013, ADR 0070). The
fixture and the store reach 0, 2, 4, and 5. The test plugin of
`fault.test_engine_interrupt` reaches 1, 6, 7, and 130: its own code
raises, its host fails, or a run holds its download open. A group of an
interrupt and an integrity error prints both codes. `lock` prints the
notice of the default contact unless the user sets one, and the threat
model's fixtures in a recipe's path, an output path, an ID file's name, and
a lock's path print escaped in text and whole in `--json`.
"""

import contextlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path

import pytest

import provsnap
from fault.harness import HANG_GUARD, StartServer
from fault.server import Certificates, environment_with_paths, installs_the_guard
from fault.test_engine_interrupt import (
    CANARY,
    Behavior,
    Plugin,
    child_environment,
    held_partial,
    install_plugin,
    json_object,
    run_provsnap,
    served_plugin,
    until,
)
from provsnap._engine.settings import CONTACT_VARIABLE
from provsnap._store.layout import TABLE_NAME, TABLES
from provsnap.cli.failures import failure_of
from provsnap.cli.output import CONTACT_NOTICE

ROOT = Path(__file__).resolve().parents[2]
"""The repository's root."""

CHILD_SECONDS = 60
"""How long a child may run before the test fails; no child should come near."""

BACKSLASH = chr(92)
"""A backslash, which starts each escape that the printer writes."""

ROOT_USAGE = "Usage: provsnap [OPTIONS] COMMAND [ARGS]..."
"""The usage line of the application."""

TRY_HELP = "Try 'provsnap --help' for help."
"""The line under the usage line of a usage error at the top level."""

FRAMEWORK_PROBE = """
import json, sys
from provsnap.cli import main
statuses = [main(args) for args in (["--help"], ["--bogus"], ["nosuch", "--json"])]
rich = sorted(name for name in sys.modules if name.split(".")[0] == "rich")
hooked = sys.excepthook is not sys.__excepthook__
print(json.dumps({"statuses": statuses, "rich": rich, "hooked": hooked}))
"""
"""Code that runs `main` as the console script does, then reports on typer."""

FIXTURES = "\x1b" + "\r" + "\x07" + chr(0x202E) + chr(0x2066)
"""The fixtures of the threat model: `ESC`, `CR`, `BEL`, `U+202E`, and `U+2066`."""

FULL = Path("/dev/full")
"""A device whose every write fails as a full disk does."""

SHELL = shutil.which("sh")
"""A POSIX shell, which can start a child with a standard stream closed."""

MANY_LINES = 100_000
"""How many lines the result of the test's command holds: far more than a pipe."""

MANY_LINES_PROBE = f"""
import sys
from provsnap.cli import app as cli_app
from provsnap.cli.output import Invocation

def work(output, environ):
    del environ
    output.result([f"line {{n:06d}}" for n in range({MANY_LINES})], None)

@cli_app.app.command()
def many() -> Invocation:
    "Hand on a result of many lines."
    return Invocation(command="many", json=False, work=work)

sys.exit(cli_app.main(["many"]))
"""
"""Code that adds a command with a long result to the tool, then runs it."""

POLL_SECONDS = 0.01
"""How long a test waits between two looks at a pipe that it waits to fill."""

READ_SIZE = 1 << 16
"""The most bytes that one read of a pipe takes."""


def _environment(tmp_path: Path) -> dict[str, str]:
    # This process's environment, which keeps the network guard, with this
    # checkout's package first on the path and new, empty places for the
    # home, the state, and the store.
    environment = environment_with_paths(ROOT / "src")
    for variable, name in [
        ("HOME", "home"),
        ("XDG_STATE_HOME", "state"),
        ("PROVSNAP_HOME", "store"),
    ]:
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        environment[variable] = str(directory)
    return environment


def _provsnap(
    tmp_path: Path, args: Sequence[str], added: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    # The command is this interpreter running the package, with arguments
    # and added variables that the test chose.
    return subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-m", "provsnap", *args],
        env={**_environment(tmp_path), **(added or {})},
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_SECONDS,
        check=False,
    )


def _left_empty(tmp_path: Path) -> bool:
    return all(
        not any((tmp_path / name).iterdir()) for name in ["home", "state", "store"]
    )


def test_a_child_of_the_tool_keeps_the_network_guard(tmp_path: Path) -> None:
    """The child's environment installs the guard, as every test's child does."""
    assert installs_the_guard(_environment(tmp_path))


def test_typer_runs_without_rich_and_installs_no_hook(tmp_path: Path) -> None:
    """Help and usage errors import no part of rich and leave `sys.excepthook` alone."""
    # The command is this interpreter running the fixed code above.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", FRAMEWORK_PROBE],
        env=_environment(tmp_path),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_SECONDS,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout.splitlines()[-1])
    assert report == {"statuses": [0, 2, 2], "rich": [], "hooked": False}


def test_version_exits_0(tmp_path: Path) -> None:
    """`provsnap --version` prints the version and touches nothing."""
    done = _provsnap(tmp_path, ["--version"])
    assert (done.returncode, done.stdout, done.stderr) == (
        0,
        f"provsnap {provsnap.__version__}\n",
        "",
    )
    assert _left_empty(tmp_path)


def test_help_exits_0(tmp_path: Path) -> None:
    """Plain help on standard output, with no markup."""
    done = _provsnap(tmp_path, ["--help"])
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines()[0] == ROOT_USAGE
    assert "\x1b" not in done.stdout
    assert _left_empty(tmp_path)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Missing command."),
        (["--bogus"], "No such option: --bogus"),
        (["nosuch"], "No such command 'nosuch'."),
    ],
    ids=["no-command", "bad-option", "bad-command"],
)
def test_a_usage_error_exits_2(tmp_path: Path, args: list[str], message: str) -> None:
    """The usage, how to get help, and the error, on standard error alone."""
    done = _provsnap(tmp_path, args)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.splitlines() == [
        ROOT_USAGE,
        TRY_HELP,
        f"error: usage: {message}",
    ]
    assert _left_empty(tmp_path)


@pytest.mark.parametrize("instruction", ["bash_source", "zsh_source"])
def test_a_shell_completion_request_changes_nothing(
    tmp_path: Path, instruction: str
) -> None:
    """Shell completion is off, so the tool runs as it would without the request."""
    added = {"_PROVSNAP_COMPLETE": instruction}
    done = _provsnap(tmp_path, ["--version"], added)
    assert (done.returncode, done.stdout, done.stderr) == (
        0,
        f"provsnap {provsnap.__version__}\n",
        "",
    )
    done = _provsnap(tmp_path, [], added)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.splitlines() == [
        ROOT_USAGE,
        TRY_HELP,
        "error: usage: Missing command.",
    ]
    assert _left_empty(tmp_path)


def test_a_usage_error_with_json_is_one_object(tmp_path: Path) -> None:
    """The object's shape, on standard output alone."""
    done = _provsnap(tmp_path, ["nosuch", "--json"])
    assert (done.returncode, done.stderr) == (2, "")
    assert done.stdout.count("\n") == 1
    assert json.loads(done.stdout) == {
        "command": None,
        "ok": False,
        "exit_code": 2,
        "notices": [],
        "error": {
            "code": "usage",
            "message": "No such command 'nosuch'.",
            "members": [],
        },
    }


def test_the_fixtures_in_an_argument_print_escaped(tmp_path: Path) -> None:
    """No control or format character of an argument reaches the terminal.

    Typer writes the `C0` controls of an unknown option's name as escapes
    itself, and the printer escapes the format characters it leaves.
    """
    escaped = BACKSLASH.join(["", "x1b", "x0d", "x07", "u202e", "u2066"])
    done = _provsnap(tmp_path, [f"--x{FIXTURES}"])
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.splitlines()[-1] == f"error: usage: No such option: --x{escaped}"
    assert done.stderr.isascii()
    assert all(character >= " " for character in done.stderr.replace("\n", ""))


def test_the_fixtures_in_an_argument_stay_whole_in_json(tmp_path: Path) -> None:
    """The object is ASCII, holds no control, and strips nothing."""
    done = _provsnap(tmp_path, [f"--x{FIXTURES}", "--json"])
    assert (done.returncode, done.stderr) == (2, "")
    text = done.stdout.removesuffix("\n")
    assert text.isascii()
    assert all(" " <= character <= "~" for character in text)
    typer_wrote = BACKSLASH.join(["--x", "x1b", "x0d", "x07"]) + FIXTURES[3:]
    assert json.loads(text)["error"]["message"] == f"No such option: {typer_wrote}"


def test_a_reader_that_went_away_ends_the_tool_quietly(tmp_path: Path) -> None:
    """With standard output's pipe closed, help still exits 0, with no traceback."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        # The command is this interpreter running the package.
        done = subprocess.run(
            [sys.executable, "-m", "provsnap", "--help"],
            env=_environment(tmp_path),
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=CHILD_SECONDS,
            check=False,
        )
    finally:
        os.close(writer)
    assert (done.returncode, done.stderr) == (0, "")


def test_a_reader_of_standard_error_that_went_away_leaves_the_status(
    tmp_path: Path,
) -> None:
    """A usage error still exits 2, and nothing reaches standard output."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        # The command is this interpreter running the package.
        done = subprocess.run(  # noqa: S603 - see the comment above
            [sys.executable, "-m", "provsnap", f"--x{FIXTURES}"],
            env=_environment(tmp_path),
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=writer,
            text=True,
            encoding="utf-8",
            timeout=CHILD_SECONDS,
            check=False,
        )
    finally:
        os.close(writer)
    assert (done.returncode, done.stdout) == (2, "")


@pytest.mark.skipif(not FULL.exists(), reason="the system has no full device")
@pytest.mark.parametrize(
    ("args", "status"),
    [(["--version"], 0), ([f"--x{FIXTURES}", "--json"], 2)],
    ids=["version", "fixtures-in-json"],
)
def test_a_full_standard_output_leaves_the_status_and_no_traceback(
    tmp_path: Path, args: list[str], status: int
) -> None:
    """Nothing reaches standard error, the argument's characters least of all."""
    with FULL.open("wb") as full:
        # The command is this interpreter running the package.
        done = subprocess.run(  # noqa: S603 - see the comment above
            [sys.executable, "-m", "provsnap", *args],
            env=_environment(tmp_path),
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=full,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=CHILD_SECONDS,
            check=False,
        )
    assert (done.returncode, done.stderr) == (status, "")


@pytest.mark.skipif(SHELL is None, reason="the system has no POSIX shell")
@pytest.mark.parametrize(
    ("args", "closing", "status"),
    [
        (["--version"], ">&-", 0),
        ([f"--x{FIXTURES}", "--json"], ">&-", 2),
        ([f"--x{FIXTURES}"], "2>&-", 2),
    ],
    ids=["version-closed-output", "json-closed-output", "text-closed-error"],
)
def test_a_closed_standard_stream_leaves_the_status_and_no_traceback(
    tmp_path: Path, args: list[str], closing: str, status: int
) -> None:
    """The child starts with the stream's descriptor closed, as `>&-` leaves it."""
    assert SHELL is not None
    script = f'exec "$0" -m provsnap "$@" {closing}'
    # The shell runs this interpreter on the package, with the test's own
    # arguments passed as the shell's, never as its code.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [SHELL, "-c", script, sys.executable, *args],
        env=_environment(tmp_path),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_SECONDS,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (status, "", "")


@pytest.mark.parametrize(
    "code", [256, 258, -1, True, False], ids=["256", "258", "-1", "true", "false"]
)
def test_an_exit_s_status_is_the_one_the_process_exits_with(
    tmp_path: Path, code: int
) -> None:
    """The status reported for a `SystemExit` is what a process exits with for it."""
    # The child is this interpreter raising the exit, and nothing else.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-I", "-S", "-c", f"raise SystemExit({code!r})"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=CHILD_SECONDS,
        check=False,
    )
    assert done.returncode == failure_of(SystemExit(code)).exit_status


def _until_full(probe: int, child: subprocess.Popen[bytes]) -> None:
    # The pipe is full once its write end has no room; the reader starts
    # then, so that the child has found the pipe full before anyone reads.
    # The bound only keeps a broken child from hanging the test.
    for _ in range(round(CHILD_SECONDS / POLL_SECONDS)):
        _, room, _ = select.select([], [probe], [], 0)
        if not room:
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=POLL_SECONDS)
            return


def _read_to_the_end(source: int) -> bytes:
    # Everything written to the pipe, each read bounded so that a child that
    # stops writing fails the test rather than hanging it.
    chunks: list[bytes] = []
    while True:
        ready, _, _ = select.select([source], [], [], CHILD_SECONDS)
        if not ready:
            pytest.fail("the child stopped writing before it ended")
        chunk = os.read(source, READ_SIZE)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def test_a_reader_that_falls_behind_a_pipe_that_does_not_block_gets_every_line(
    tmp_path: Path,
) -> None:
    """A long result on a full pipe that does not block arrives whole, with exit 0."""
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    probe = os.dup(writer)
    errors = tmp_path / "errors"
    with (
        os.fdopen(reader, "rb") as source,
        os.fdopen(writer, "wb") as sink,
        os.fdopen(probe, "wb") as full,
        errors.open("wb") as error_stream,
    ):
        # The command is this interpreter running the fixed code above.
        child = subprocess.Popen(  # noqa: S603 - see the comment above
            [sys.executable, "-c", MANY_LINES_PROBE],
            env=_environment(tmp_path),
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=error_stream,
        )
        sink.close()
        try:
            _until_full(full.fileno(), child)
            full.close()
            received = _read_to_the_end(source.fileno())
            status = child.wait(timeout=CHILD_SECONDS)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=CHILD_SECONDS)
    assert (status, errors.read_bytes()) == (0, b"")
    lines = received.decode("ascii").splitlines()
    assert lines == [f"line {n:06d}" for n in range(MANY_LINES)]


# The commands of the engine milestone.

FIXTURE_RECIPE = """\
name = "contract"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids = ["a001", "a000", "z999"]
"""
"""A recipe of the fixture's source, with a removed and an absent ID."""

OBJECT_KEYS = frozenset({"command", "ok", "exit_code", "notices"})
"""The members that every JSON object of a command holds."""

ERROR_KEYS = frozenset({"code", "message", "members"})
"""The members of an object's `error`."""

OTHER_ID = "sha256:" + "0" * 64
"""A snapshot ID that no lock of the tests has."""

ESCAPES = {
    "\x1b": BACKSLASH + "x1b",
    "\r": BACKSLASH + "x0d",
    "\x07": BACKSLASH + "x07",
    chr(0x202E): BACKSLASH + "u202e",
    chr(0x2066): BACKSLASH + "u2066",
}
"""How the printer writes each of the threat model's fixtures in text."""

GROUP_PROBE = """
import sys
from provsnap._engine.bridge import run_blocking
from provsnap._store.errors import BlobMismatchError
from provsnap.cli import app as cli_app
from provsnap.cli.output import Invocation

async def failing():
    raise BaseExceptionGroup(
        "a run",
        [KeyboardInterrupt(), BlobMismatchError("a blob does not hash to its name")],
    )

def work(output, environ):
    del output, environ
    run_blocking(failing)

@cli_app.app.command()
def grouped(json: bool = False) -> Invocation:
    "Fail with a group of an interrupt and an integrity error."
    return Invocation(command="grouped", json=json, work=work)

sys.exit(cli_app.main(sys.argv[1:]))
"""
"""Code that adds a command whose work fails with a group, through the bridge."""


def _fixture_recipe(base: Path) -> Path:
    recipe = base / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE)
    return recipe


def _object(done: subprocess.CompletedProcess[str]) -> dict[str, object]:
    # The one JSON object that a command wrote, alone on standard output.
    assert done.stderr == "", done.stderr
    assert done.stdout.count("\n") == 1
    assert done.stdout.isascii()
    return json_object(json.loads(done.stdout))


def _succeeded(
    done: subprocess.CompletedProcess[str], command: str
) -> dict[str, object]:
    # The shape of a command's object on success: its result, and no error.
    shown = _object(done)
    assert done.returncode == 0
    assert set(shown) == OBJECT_KEYS | {"result"}
    assert (shown["command"], shown["ok"], shown["exit_code"]) == (command, True, 0)
    notices = shown["notices"]
    assert isinstance(notices, list)
    assert all(isinstance(notice, str) for notice in notices)
    return shown


def _failed(
    done: subprocess.CompletedProcess[str], command: str, status: int
) -> dict[str, object]:
    # The shape of a command's object on failure: its error, with the code of
    # every member, and a result only when the command gave one.
    shown = _object(done)
    assert done.returncode == status
    assert OBJECT_KEYS | {"error"} <= set(shown) <= OBJECT_KEYS | {"error", "result"}
    assert (shown["command"], shown["ok"], shown["exit_code"]) == (
        command,
        False,
        status,
    )
    error = json_object(shown["error"])
    assert set(error) == ERROR_KEYS
    assert isinstance(error["code"], str)
    assert isinstance(error["message"], str)
    members = error["members"]
    assert isinstance(members, list)
    assert all(isinstance(member, str) for member in members)
    return error


def _notices(shown: Mapping[str, object]) -> list[str]:
    notices = shown["notices"]
    assert isinstance(notices, list)
    return [str(notice) for notice in notices]


def _locked(base: Path) -> Path:
    # A lock of the fixture's recipe, written in the test's store.
    lock = base / "fixture.lock"
    done = run_provsnap(
        base, ["lock", str(_fixture_recipe(base)), "--output", str(lock)]
    )
    assert done.returncode == 0, done.stderr
    return lock


def test_lock_writes_one_object_with_the_default_contact_s_notice(
    tmp_path: Path,
) -> None:
    """`lock --json` exits 0, writes `snapshot.lock` here, and asks for a contact."""
    done = run_provsnap(tmp_path, ["lock", str(_fixture_recipe(tmp_path)), "--json"])
    shown = _succeeded(done, "lock")
    assert CONTACT_NOTICE in _notices(shown)
    assert (tmp_path / "snapshot.lock").is_file()


def test_lock_in_text_writes_its_notice_to_standard_error(tmp_path: Path) -> None:
    """The result goes to standard output, and the notice to standard error."""
    recipe = _fixture_recipe(tmp_path)
    done = run_provsnap(tmp_path, ["lock", str(recipe), "--output", "out.lock"])
    assert done.returncode == 0, done.stderr
    assert done.stdout != ""
    assert f"notice: {CONTACT_NOTICE}" in done.stderr.splitlines()


def test_lock_with_a_contact_of_the_user_s_asks_for_none(tmp_path: Path) -> None:
    """No notice of the default contact is given while the user sets one."""
    recipe = _fixture_recipe(tmp_path)
    added = {CONTACT_VARIABLE: "lab@example.org"}
    done = run_provsnap(tmp_path, ["lock", str(recipe), "--json"], added=added)
    assert CONTACT_NOTICE not in _notices(_succeeded(done, "lock"))
    args = ["lock", str(recipe), "--output", "text.lock"]
    done = run_provsnap(tmp_path, args, added=added)
    assert done.returncode == 0, done.stderr
    assert CONTACT_NOTICE not in done.stderr


def test_verify_writes_one_object_and_exits_0(tmp_path: Path) -> None:
    """`verify --json` of a lock that the store holds whole."""
    lock = _locked(tmp_path)
    _succeeded(run_provsnap(tmp_path, ["verify", str(lock), "--json"]), "verify")


def test_licenses_writes_one_object_and_exits_0(tmp_path: Path) -> None:
    """`licenses --json` inspects a lock without opening the store."""
    lock = _locked(tmp_path)
    shown = _succeeded(
        run_provsnap(tmp_path, ["licenses", str(lock), "--json"]), "licenses"
    )
    result = json_object(shown["result"])
    assert result["verdict"] == "ok"
    assert "no legal advice" in str(result["disclaimer"]).lower()
    text = run_provsnap(tmp_path, ["licenses", str(lock)])
    assert text.returncode == 0, text.stderr
    assert "verdict ok" in text.stdout
    assert "disclaimer " in text.stdout


def test_gc_writes_one_object_and_exits_0(tmp_path: Path) -> None:
    """`gc --json` after a lock."""
    _locked(tmp_path)
    _succeeded(run_provsnap(tmp_path, ["gc", "--json"]), "gc")


def test_store_rebuild_writes_one_object_and_exits_0(tmp_path: Path) -> None:
    """`store rebuild --json` after a lock."""
    _locked(tmp_path)
    done = run_provsnap(tmp_path, ["store", "rebuild", "--json"])
    _succeeded(done, "store rebuild")


def test_an_exception_of_a_plugin_s_own_exits_1_without_its_text(
    tmp_path: Path,
) -> None:
    """The plugin's `RuntimeError` is not provsnap's: exit 1, and its text unseen."""
    plugin = install_plugin(tmp_path, Behavior.RAISING)
    done = run_provsnap(tmp_path, ["lock", str(plugin.recipe), "--json"], plugin)
    assert _failed(done, "lock", 1)["code"] == "internal"
    assert CANARY not in done.stdout
    done = run_provsnap(tmp_path, ["lock", str(plugin.recipe)], plugin)
    assert done.returncode == 1
    assert CANARY not in done.stdout + done.stderr


def test_a_recipe_that_does_not_exist_exits_2(tmp_path: Path) -> None:
    """A usage error of `lock`, and no lock written."""
    missing = tmp_path / "missing.toml"
    done = run_provsnap(tmp_path, ["lock", str(missing), "--json"])
    assert _failed(done, "lock", 2)["code"] == "input.file_refused"
    assert not (tmp_path / "snapshot.lock").exists()


def test_verify_expecting_another_id_exits_4(tmp_path: Path) -> None:
    """`--expect-id` with an ID that is not the lock's is an integrity failure."""
    lock = _locked(tmp_path)
    args = ["verify", str(lock), "--expect-id", OTHER_ID, "--json"]
    done = run_provsnap(tmp_path, args)
    assert _failed(done, "verify", 4)["code"] == "verify.unexpected_id"


def test_verify_of_a_store_without_a_table_exits_5(tmp_path: Path) -> None:
    """A table that the lock names is absent, and nothing mismatches."""
    lock = _locked(tmp_path)
    table = next((tmp_path / "store" / TABLES).glob(f"*/{TABLE_NAME}"))
    table.unlink()
    done = run_provsnap(tmp_path, ["verify", str(lock), "--json"])
    assert _failed(done, "verify", 5)["code"] == "verify.absent"


def test_a_plugin_s_host_that_fails_exits_6(
    tmp_path: Path, fault_certificates: Certificates, fault_server: StartServer
) -> None:
    """The plugin's file is answered with a 404, an upstream failure."""
    plugin = served_plugin(tmp_path, Behavior.MISSING, fault_server, fault_certificates)
    done = run_provsnap(tmp_path, ["lock", str(plugin.recipe), "--json"], plugin)
    assert _failed(done, "lock", 6)["code"] == "upstream"
    assert not (tmp_path / "snapshot.lock").exists()


@contextlib.contextmanager
def _held(base: Path, plugin: Plugin) -> Generator[subprocess.Popen[str]]:
    # A `lock --json` of the held plugin, once its partial download holds a
    # byte; it is killed on the way out if it still runs.
    # The command is this interpreter running the package on the plugin's
    # recipe.
    process = subprocess.Popen(  # noqa: S603 - see the comment above
        [sys.executable, "-m", "provsnap", "lock", str(plugin.recipe), "--json"],
        env=child_environment(base, plugin),
        cwd=base,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        until(lambda: held_partial(base / "store"), process)
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=HANG_GUARD)


def test_gc_and_the_rebuild_while_a_run_holds_the_store_exit_7(
    tmp_path: Path, fault_certificates: Certificates, fault_server: StartServer
) -> None:
    """Neither waits: each fails with `store.locked` while a `lock` runs."""
    plugin = served_plugin(tmp_path, Behavior.HELD, fault_server, fault_certificates)
    with _held(tmp_path, plugin):
        collected = run_provsnap(tmp_path, ["gc", "--json"])
        rebuilt = run_provsnap(tmp_path, ["store", "rebuild", "--json"])
    assert _failed(collected, "gc", 7)["code"] == "store.locked"
    assert _failed(rebuilt, "store rebuild", 7)["code"] == "store.locked"


def test_a_lock_that_ctrl_c_ends_exits_130(
    tmp_path: Path, fault_certificates: Certificates, fault_server: StartServer
) -> None:
    """The interrupt is reported as `interrupted`, never as a defect."""
    plugin = served_plugin(tmp_path, Behavior.HELD, fault_server, fault_certificates)
    with _held(tmp_path, plugin) as process:
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=HANG_GUARD)
    done = subprocess.CompletedProcess(process.args, process.returncode, out, err)
    error = _failed(done, "lock", 130)
    assert (error["code"], error["message"]) == (
        "interrupted",
        "the run was interrupted",
    )


def _grouped(tmp_path: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # The command is this interpreter running the fixed code above.
    return subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", GROUP_PROBE, *args],
        env=_environment(tmp_path),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_SECONDS,
        check=False,
    )


def test_a_group_of_an_interrupt_and_an_integrity_error_prints_both_codes(
    tmp_path: Path,
) -> None:
    """The interrupt's 130 wins, and the integrity alarm is still printed."""
    done = _grouped(tmp_path, ["grouped"])
    assert (done.returncode, done.stdout) == (130, "")
    assert done.stderr.splitlines() == [
        "error: interrupted: the run was interrupted",
        "errors raised together: interrupted, store.blob_mismatch",
    ]
    done = _grouped(tmp_path, ["grouped", "--json"])
    assert _failed(done, "grouped", 130) == {
        "code": "interrupted",
        "message": "the run was interrupted",
        "members": ["interrupted", "store.blob_mismatch"],
    }


def _escaped(text: str) -> str:
    # The text as the printer writes the threat model's fixtures in it.
    return "".join(ESCAPES.get(character, character) for character in text)


def _no_fixture(text: str) -> bool:
    return not any(character in text for character in FIXTURES)


def _named_escaped(
    text: subprocess.CompletedProcess[str],
    shown: subprocess.CompletedProcess[str],
    command: str,
    status: int,
) -> None:
    # A failure that names a path holding the fixtures. In text, the error's
    # line shows them escaped. The JSON object holds the message with nothing
    # stripped, so escaping it as the printer does gives that line.
    assert (text.returncode, text.stdout) == (status, "")
    assert _no_fixture(text.stderr)
    error = _failed(shown, command, status)
    line = f"error: {error['code']}: {_escaped(str(error['message']))}"
    assert line in text.stderr.splitlines()
    assert BACKSLASH + "x1b" in line


def test_the_fixtures_in_a_recipe_s_path_print_escaped(tmp_path: Path) -> None:
    """A recipe that does not exist, named with the fixtures."""
    missing = tmp_path / f"recipe{FIXTURES}.toml"
    text = run_provsnap(tmp_path, ["lock", str(missing)])
    shown = run_provsnap(tmp_path, ["lock", str(missing), "--json"])
    _named_escaped(text, shown, "lock", 2)


def test_the_fixtures_in_a_lock_s_path_print_escaped(tmp_path: Path) -> None:
    """A lock that does not exist, named with the fixtures."""
    missing = tmp_path / f"snapshot{FIXTURES}.lock"
    text = run_provsnap(tmp_path, ["verify", str(missing)])
    shown = run_provsnap(tmp_path, ["verify", str(missing), "--json"])
    _named_escaped(text, shown, "verify", 2)


def test_the_fixtures_in_an_id_file_s_name_print_escaped(tmp_path: Path) -> None:
    """An ID file with a line that is no ID, named with the fixtures by the recipe."""
    name = f"ids{FIXTURES}.txt"
    (tmp_path / name).write_text(f"a001\n{CANARY}\n")
    selection = f"ids_file = {json.dumps(name)}"
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(
        FIXTURE_RECIPE.replace('ids = ["a001", "a000", "z999"]', selection)
    )
    text = run_provsnap(tmp_path, ["lock", str(recipe)])
    shown = run_provsnap(tmp_path, ["lock", str(recipe), "--json"])
    _named_escaped(text, shown, "lock", 2)
    assert CANARY not in text.stderr + shown.stdout


def _strings(value: object) -> list[str]:
    # Every string in a JSON value, its keys among them.
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in [key, *_strings(item)]]
    return []


def test_the_fixtures_in_an_output_path_print_escaped(tmp_path: Path) -> None:
    """A lock written under a name with the fixtures, which its result names."""
    recipe = _fixture_recipe(tmp_path)
    output = tmp_path / f"out{FIXTURES}.lock"
    args = ["lock", str(recipe), "--output", str(output)]
    text = run_provsnap(tmp_path, args)
    assert text.returncode == 0, text.stderr
    assert output.is_file()
    assert _no_fixture(text.stdout + text.stderr)
    assert _escaped(output.name) in text.stdout
    shown = _succeeded(run_provsnap(tmp_path, [*args, "--json"]), "lock")
    assert any(output.name in string for string in _strings(shown["result"]))

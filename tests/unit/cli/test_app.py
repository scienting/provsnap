# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the command-line application, `provsnap.cli.app`.

`run` is called in the test's own process, with a printer over two string
buffers, on the application itself for `--version`, help, and usage errors,
and on a small application of the test's own for what a command's work
raises. The application's commands come from a later package; here, the
test's application stands in for them, as `run` allows.
"""

import errno
import io
import json
import logging
import os
import sys
import threading
import tomllib
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, override

import anyio
import pytest
import typer

import provsnap
import provsnap.cli
from provsnap._core.errors import IntegrityError
from provsnap._engine.groups import one_error
from provsnap.cli import app as cli_app
from provsnap.cli.output import JSON_HELP, Invocation, Output, Printer

ROOT = Path(__file__).resolve().parents[3]
"""The repository's root."""

CANARY = "canary-91c4d0"
"""Text that no output may hold, in an exception that is not provsnap's."""

BACKSLASH = chr(92)
"""A backslash, which starts each escape that the printer writes."""

TRY_HELP = "Try 'provsnap --help' for help."
"""The line under the usage line of a usage error at the top level."""

ROOT_USAGE = "Usage: provsnap [OPTIONS] COMMAND [ARGS]..."
"""The usage line of the application."""

type Work = Callable[[Output, Mapping[str, str]], None]


class _Ran:
    """A record of what the test's work was given."""

    def __init__(self) -> None:
        self.environ: Mapping[str, str] | None = None


def _does_nothing(output: Output, environ: Mapping[str, str]) -> None:
    del output, environ


def _application(work: Work = _does_nothing) -> typer.Typer:
    application = typer.Typer(
        add_completion=False, rich_markup_mode=None, pretty_exceptions_enable=False
    )

    @application.callback()
    def root() -> None:
        """The test's application."""

    @application.command()
    def probe(
        name: str,
        *,
        json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
    ) -> Invocation:
        """Run the test's work."""
        del name
        return Invocation(command="probe", json=json, work=work)

    @application.command()
    def interrupted() -> None:
        """Be interrupted while typer runs the callback."""
        raise KeyboardInterrupt

    @application.command()
    def exits() -> None:
        """Exit while typer runs the callback."""
        raise SystemExit(4)

    @application.command()
    def nothing() -> None:
        """Return no invocation."""

    @application.command()
    def broken() -> None:
        """Fail while typer runs the callback."""
        raise ValueError(CANARY)

    @application.command()
    def contextless() -> None:
        """Raise the base class of the usage errors of typer, with no context."""
        message = "a usage error with no command"
        raise typer.TyperException(message)

    @application.command()
    def noisy() -> Invocation:
        """Write to both streams while typer runs the callback."""
        typer.echo("out\x1b\x07")
        typer.echo("err\x07", err=True)
        return Invocation(command="noisy", json=False, work=work)

    return application


def _run(
    args: list[str],
    application: typer.Typer = cli_app.app,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    status = cli_app.run(
        args,
        printer=Printer(stdout, stderr),
        environ={} if environ is None else environ,
        application=application,
    )
    return status, stdout.getvalue(), stderr.getvalue()


def _raises(error: BaseException) -> Work:
    def work(output: Output, environ: Mapping[str, str]) -> None:
        del output, environ
        raise error

    return work


async def _interrupt_and_alarm() -> BaseException:
    group = BaseExceptionGroup(
        "raised together", [IntegrityError("the blob differs"), KeyboardInterrupt()]
    )
    return one_error(group)


def test_the_console_script_runs_main() -> None:
    """`provsnap = "provsnap.cli:main"`, and `main` is the application's."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["scripts"] == {"provsnap": "provsnap.cli:main"}
    assert provsnap.cli.main is cli_app.main
    assert provsnap.cli.__all__ == ["main"]


def test_version_prints_the_version() -> None:
    """`provsnap` and the version, on standard output, with exit 0."""
    assert _run(["--version"]) == (0, f"provsnap {provsnap.__version__}\n", "")


def test_version_comes_before_anything_else() -> None:
    """The flag is eager, so a command after it is not parsed."""
    assert _run(["--version", "nosuch"]) == (
        0,
        f"provsnap {provsnap.__version__}\n",
        "",
    )


def test_help_is_written_through_the_printer() -> None:
    """Plain help, with no markup, on standard output, with exit 0."""
    status, stdout, stderr = _run(["--help"])
    assert (status, stderr) == (0, "")
    lines = stdout.splitlines()
    assert lines[0] == ROOT_USAGE
    assert "  --version  Print provsnap's version and exit." in lines
    # The command column is as wide as the longest command's name.
    assert ["store", "Look after the local store."] in [
        line.split(maxsplit=1) for line in lines
    ]
    assert "\x1b" not in stdout


def test_the_store_group_has_its_own_help() -> None:
    """`provsnap store --help`."""
    status, stdout, stderr = _run(["store", "--help"])
    assert (status, stderr) == (0, "")
    assert stdout.splitlines()[0] == "Usage: provsnap store [OPTIONS] COMMAND [ARGS]..."


@pytest.mark.parametrize(
    ("args", "usage", "message"),
    [
        ([], [ROOT_USAGE, TRY_HELP], "Missing command."),
        (["--bogus"], [ROOT_USAGE, TRY_HELP], "No such option: --bogus"),
        (["nosuch"], [ROOT_USAGE, TRY_HELP], "No such command 'nosuch'."),
        (
            ["store"],
            [
                "Usage: provsnap store [OPTIONS] COMMAND [ARGS]...",
                "Try 'provsnap store --help' for help.",
            ],
            "Missing command.",
        ),
        (
            ["store", "nosuch"],
            [
                "Usage: provsnap store [OPTIONS] COMMAND [ARGS]...",
                "Try 'provsnap store --help' for help.",
            ],
            "No such command 'nosuch'.",
        ),
        (
            ["nosuch", "--", "--json"],
            [ROOT_USAGE, TRY_HELP],
            "No such command 'nosuch'.",
        ),
    ],
    ids=[
        "no-command",
        "bad-option",
        "bad-command",
        "no-store-command",
        "bad-store-command",
        "json-after-end",
    ],
)
def test_a_usage_error_exits_2_in_text(
    args: list[str], usage: list[str], message: str
) -> None:
    """The usage, how to get help, and the error, on standard error alone."""
    status, stdout, stderr = _run(args)
    assert (status, stdout) == (2, "")
    assert stderr.splitlines() == [*usage, f"error: usage: {message}"]


@pytest.mark.parametrize(
    "args",
    [["nosuch", "--json"], ["--json", "nosuch"], ["--json"]],
    ids=["after", "before", "alone"],
)
def test_a_usage_error_is_one_json_object_when_json_is_asked_for(
    args: list[str],
) -> None:
    """With `--json` among the arguments, the object, and nothing on standard error."""
    status, stdout, stderr = _run(args)
    assert (status, stderr) == (2, "")
    shown = json.loads(stdout)
    assert shown["command"] is None
    assert (shown["ok"], shown["exit_code"], shown["notices"]) == (False, 2, [])
    assert shown["error"]["code"] == "usage"
    assert shown["error"]["members"] == []


def test_control_characters_in_the_arguments_print_escaped() -> None:
    """An argument is a string the printer escapes, as every other.

    Typer writes the `C0` controls of an unknown option's name as escapes
    itself, and leaves the format characters, which the printer escapes in
    text. The JSON object holds what typer wrote, whole.
    """
    raw = "--x\x1b[31m" + chr(0x202E) + "\r"
    typer_wrote = "--x" + BACKSLASH + "x1b[31m" + chr(0x202E) + BACKSLASH + "x0d"
    shown = "--x" + BACKSLASH + "x1b[31m" + BACKSLASH + "u202e" + BACKSLASH + "x0d"
    status, stdout, stderr = _run([raw])
    assert (status, stdout) == (2, "")
    assert stderr.splitlines()[-1] == f"error: usage: No such option: {shown}"
    status, stdout, stderr = _run([raw, "--json"])
    assert (status, stderr) == (2, "")
    assert stdout.isascii()
    assert json.loads(stdout)["error"]["message"] == (f"No such option: {typer_wrote}")


def test_a_command_s_name_is_quoted_as_python_writes_a_string() -> None:
    """Typer writes an unknown command's name as its representation."""
    raw = "bad\x1b[31m" + chr(0x202E) + "\r"
    status, stdout, stderr = _run([raw])
    assert (status, stdout) == (2, "")
    assert stderr.splitlines()[-1] == f"error: usage: No such command {raw!r}."
    status, stdout, _ = _run([raw, "--json"])
    assert json.loads(stdout)["error"]["message"] == f"No such command {raw!r}."


def test_a_command_s_usage_error_names_the_command() -> None:
    """The command's own usage line, and its name in the object."""
    application = _application()
    status, stdout, stderr = _run(["probe"], application)
    assert (status, stdout) == (2, "")
    assert stderr.splitlines() == [
        "Usage: provsnap probe [OPTIONS] {name}",
        "Try 'provsnap probe --help' for help.",
        "error: usage: Missing argument 'name'.",
    ]
    status, stdout, stderr = _run(["probe", "--json"], application)
    assert (status, stderr) == (2, "")
    assert json.loads(stdout) == {
        "command": "probe",
        "ok": False,
        "exit_code": 2,
        "notices": [],
        "error": {
            "code": "usage",
            "message": "Missing argument 'name'.",
            "members": [],
        },
    }


@pytest.mark.parametrize("form", ["text", "json"])
def test_the_work_runs_with_the_environment_given(form: str) -> None:
    """The work gets the output and the mapping, and its result is written."""
    ran = _Ran()

    def work(output: Output, environ: Mapping[str, str]) -> None:
        ran.environ = environ
        output.notice("waiting\x07")
        output.result(["first", "second\x1b"], {"items": ["second\x1b"]})

    environ = {"PROVSNAP_CONTACT": "lab@example.org"}
    args = ["probe", "x", "--json"] if form == "json" else ["probe", "x"]
    status, stdout, stderr = _run(args, _application(work), environ)
    assert ran.environ is environ
    assert status == 0
    if form == "json":
        assert stderr == ""
        assert json.loads(stdout) == {
            "command": "probe",
            "ok": True,
            "exit_code": 0,
            "notices": ["waiting\x07"],
            "result": {"items": ["second\x1b"]},
        }
    else:
        assert stdout == "first\nsecond" + BACKSLASH + "x1b\n"
        assert stderr == "notice: waiting" + BACKSLASH + "x07\n"


@pytest.mark.parametrize(
    ("error", "line", "status"),
    [
        (IntegrityError("the blob differs"), "integrity: the blob differs", 4),
        (KeyboardInterrupt(), "interrupted: the run was interrupted", 130),
        (SystemExit(3), "exit: the run asked to exit before it finished", 3),
        (
            ValueError(CANARY),
            (
                "internal: an exception that is not provsnap's: ValueError, from"
                " the module builtins"
            ),
            1,
        ),
    ],
    ids=["integrity", "interrupt", "exit", "foreign"],
)
def test_what_the_work_raises_is_reported_and_sets_the_status(
    error: BaseException, line: str, status: int
) -> None:
    """Each way that the work can end is reported, even an interrupt or an exit."""
    application = _application(_raises(error))
    assert _run(["probe", "x"], application) == (status, "", f"error: {line}\n")
    shown, stdout, stderr = _run(["probe", "x", "--json"], application)
    assert (shown, stderr) == (status, "")
    code, message = line.split(": ", 1)
    assert json.loads(stdout) == {
        "command": "probe",
        "ok": False,
        "exit_code": status,
        "notices": [],
        "error": {"code": code, "message": message, "members": []},
    }
    assert CANARY not in stdout


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_an_interrupt_with_an_integrity_alarm_exits_130_and_shows_both(
    backend: str,
) -> None:
    """The group in the cause survives the tool, and each member is printed."""
    raised = anyio.run(_interrupt_and_alarm, backend=backend)
    application = _application(_raises(raised))
    assert _run(["probe", "x"], application) == (
        130,
        "",
        (
            "error: interrupted: the run was interrupted\n"
            "errors raised together: interrupted, integrity\n"
        ),
    )
    status, stdout, stderr = _run(["probe", "x", "--json"], application)
    assert (status, stderr) == (130, "")
    assert json.loads(stdout)["error"] == {
        "code": "interrupted",
        "message": "the run was interrupted",
        "members": ["interrupted", "integrity"],
    }


def test_an_interrupt_while_typer_runs_a_callback_exits_130() -> None:
    """Typer gives a status for it, and the tool reports it as an interrupt."""
    assert _run(["interrupted"], _application()) == (
        130,
        "",
        "error: interrupted: the run was interrupted\n",
    )


def test_a_callback_that_fails_is_reported_as_its_stand_in() -> None:
    """None of the exception's text is shown."""
    status, stdout, stderr = _run(["broken"], _application())
    assert (status, stdout) == (1, "")
    assert stderr == (
        "error: internal: an exception that is not provsnap's: ValueError, from"
        " the module builtins\n"
    )


def test_a_callback_that_returns_no_invocation_is_a_defect() -> None:
    """Each command's callback returns its invocation."""
    assert _run(["nothing"], _application()) == (
        1,
        "",
        "error: internal: the command line was parsed into no command to run\n",
    )


def test_what_typer_writes_passes_through_the_printer() -> None:
    """Even text written while the arguments are parsed is escaped.

    Typer itself strips a whole ANSI sequence from what it echoes to a stream
    that is no terminal. What it leaves, the printer escapes.
    """
    status, stdout, stderr = _run(["noisy"], _application())
    assert status == 0
    assert stdout == "out" + BACKSLASH + "x1b" + BACKSLASH + "x07\n"
    assert stderr == "err" + BACKSLASH + "x07\n"


def test_a_callback_that_exits_is_reported_as_an_exit() -> None:
    """As an exit from the work is, with the status Python gives it."""
    assert _run(["exits"], _application()) == (
        4,
        "",
        "error: exit: the run asked to exit before it finished\n",
    )


@pytest.mark.parametrize(
    "instruction", ["bash_source", "zsh_source", "fish_source", "bash_complete"]
)
@pytest.mark.parametrize(
    "args",
    [[], ["--version"], ["--help"], ["st"], ["store", "--help"]],
    ids=["nothing", "version", "help", "partial-command", "store-help"],
)
def test_shell_completion_is_off(
    monkeypatch: pytest.MonkeyPatch, instruction: str, args: list[str]
) -> None:
    """A completion request in the process's environment changes nothing."""
    without = _run(args)
    monkeypatch.setenv("_PROVSNAP_COMPLETE", instruction)
    monkeypatch.setenv("COMP_WORDS", " ".join(["provsnap", *args]))
    monkeypatch.setenv("COMP_CWORD", str(len(args)))
    assert _run(args) == without


def test_main_reads_the_process_s_arguments(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no arguments given, `main` reads them from `sys.argv`."""
    monkeypatch.setattr(sys, "argv", ["provsnap", "--version"])
    assert cli_app.main() == 0
    assert capsys.readouterr() == (f"provsnap {provsnap.__version__}\n", "")
    assert cli_app.main(["nosuch"]) == 2
    assert capsys.readouterr().err.splitlines()[-1] == (
        "error: usage: No such command 'nosuch'."
    )


def test_a_usage_error_with_no_context_is_its_message_alone() -> None:
    """With no command to show the usage of, the error line stands alone."""
    assert _run(["contextless"], _application()) == (
        2,
        "",
        "error: usage: a usage error with no command\n",
    )


class _InterruptedStream(io.StringIO):
    """A stream that a Ctrl-C reaches while the tool writes to it."""

    @override
    def write(self, text: str, /) -> int:
        raise KeyboardInterrupt


def test_an_interrupt_while_the_outcome_is_written_exits_130() -> None:
    """Nothing is left to report it through, so the status alone is given."""
    application = _application(_raises(IntegrityError("the blob differs")))
    status = cli_app.run(
        ["probe", "x"],
        printer=Printer(io.StringIO(), _InterruptedStream()),
        environ={},
        application=application,
    )
    assert status == 130


class _ClosedPipe(io.StringIO):
    """Standard output whose reader went away, and which is no file."""

    @override
    def write(self, text: str, /) -> int:
        raise BrokenPipeError

    @override
    def fileno(self) -> int:
        raise io.UnsupportedOperation


def test_main_ends_quietly_when_standard_output_s_reader_went_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status stands, and nothing is raised; a stream that is no file is left."""
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())
    monkeypatch.setattr(sys, "stderr", stderr)
    assert cli_app.main(["--version"]) == 0
    assert stderr.getvalue() == ""


def test_main_keeps_the_status_when_standard_error_s_reader_went_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A usage error still exits 2, and nothing is raised."""
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", _ClosedPipe())
    assert cli_app.main(["nosuch"]) == 2
    assert stdout.getvalue() == ""


def test_main_gives_up_a_closed_standard_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream closed before the tool writes to it ends the tool as quietly."""
    stdout, stderr = io.StringIO(), io.StringIO()
    stdout.close()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    assert cli_app.main(["--version"]) == 0
    assert stderr.getvalue() == ""


@pytest.mark.parametrize("name", ["stdout", "stderr"])
def test_main_gives_up_a_stream_that_python_left_out(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Python leaves out a stream whose descriptor was not open as it started."""
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(sys, name, None)
    assert cli_app.main(["nosuch", "--json"]) == 2
    assert cli_app.main(["nosuch"]) == 2


class _ClosedDescriptor(io.StringIO):
    """Standard output whose descriptor was closed as the process started."""

    def __init__(self, descriptor: int) -> None:
        super().__init__()
        self.descriptor = descriptor

    @override
    def write(self, text: str, /) -> int:
        raise OSError(errno.EBADF, "Bad file descriptor")

    @override
    def fileno(self) -> int:
        return self.descriptor


def test_main_leaves_the_null_device_open_with_a_closed_descriptor_s_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The null device opens with the lowest free number, the stream's own."""
    free = os.open(os.devnull, os.O_RDONLY)
    os.close(free)
    monkeypatch.setattr(sys, "stdout", _ClosedDescriptor(free))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    try:
        assert cli_app.main(["--version"]) == 0
        assert os.path.samestat(os.fstat(free), Path(os.devnull).stat())
    finally:
        os.close(free)


def test_main_points_a_gone_stream_s_descriptor_at_the_null_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python's last flush of the stream then succeeds, and the status stands."""
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w", encoding="utf-8") as stderr:
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        monkeypatch.setattr(sys, "stderr", stderr)
        assert cli_app.main(["nosuch"]) == 2
        # The pipe had no reader; the null device takes every byte.
        assert os.write(writer, b"x") == 1
        stderr.flush()


@pytest.mark.parametrize(
    ("code", "status"),
    [(256, 0), (True, 1), (-1, 255)],
    ids=["256", "true", "minus-one"],
)
def test_an_exit_reports_the_status_the_process_exits_with(
    code: int, status: int
) -> None:
    """The object's exit code and the returned status are the same."""
    application = _application(_raises(SystemExit(code)))
    shown, stdout, stderr = _run(["probe", "x", "--json"], application)
    assert (shown, stderr) == (status, "")
    reported = json.loads(stdout)["exit_code"]
    assert type(reported) is int
    assert reported == status


def _writes_nan(output: Output, environ: Mapping[str, str]) -> None:
    del environ
    output.result(["a ratio"], {"ratio": float("nan")})


def test_a_result_that_json_cannot_hold_exits_1_with_its_object() -> None:
    """The defect is reported through the command's one object."""
    shown, stdout, stderr = _run(["probe", "x", "--json"], _application(_writes_nan))
    assert (shown, stderr) == (1, "")
    assert json.loads(stdout) == {
        "command": "probe",
        "ok": False,
        "exit_code": 1,
        "notices": [],
        "error": {
            "code": "internal",
            "message": "a command's JSON output holds a value that JSON cannot hold",
            "members": [],
        },
    }


def _writes_last_resorts(output: Output, environ: Mapping[str, str]) -> None:
    del output, environ
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn(f"{CANARY}\x1b[2J", RuntimeWarning, stacklevel=1)
    thread = threading.Thread(target=_raises(ValueError(CANARY)), args=(None, {}))
    thread.start()
    thread.join(timeout=10)
    logger = logging.getLogger("tests.cli.run")
    logger.propagate = False
    try:
        logger.error("%s", CANARY)
    finally:
        logger.propagate = True


def test_python_s_writers_of_last_resort_write_through_the_printer() -> None:
    """While a command runs, and only then; none shows the text it was given."""
    before = (warnings.showwarning, threading.excepthook, logging.lastResort)
    shown, stdout, stderr = _run(["probe", "x"], _application(_writes_last_resorts))
    assert (shown, stdout) == (0, "")
    assert stderr.splitlines() == [
        "warning: a warning was issued: RuntimeWarning, from the module builtins",
        "warning: an exception ended a thread: ValueError, from the module builtins",
        (
            "warning: a log record of level ERROR was written by the logger"
            " tests.cli.run"
        ),
    ]
    assert (warnings.showwarning, threading.excepthook, logging.lastResort) == before

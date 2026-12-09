# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The command-line application, `provsnap`, and its entry point, `main`.

`main` is the console script `provsnap`, and `python -m provsnap` runs it
too. It uses typer to parse the arguments and nothing more (ADR 0012):

- The exception printing and the rich markup of typer are off, and its
  command is run without its standalone mode, so typer prints no error and
  never exits the process. A usage error comes back as an exception, and
  `main` reports it, with exit 2. Help, the one thing typer writes itself,
  is captured and written again through the one printer, so every byte that
  the tool writes passes through `provsnap.cli.output.Printer`.
- A command's callback returns an `Invocation`, and `main` runs its work
  after typer has returned, so that typer never sees what the work raises:
  typer would turn an interrupt into a bare exit status and lose the group
  in its cause.
- `main` catches everything that the work raises, even an interrupt or an
  exit, and reports it through `provsnap.cli.failures`. It prints the code
  of the one error and of every member of the group in its cause, and it
  exits with the status of the one error. A `KeyboardInterrupt` exits 130.
- `--version` prints `provsnap` and the version.
- While a command runs, Python's own writers of last resort, for warnings,
  exceptions that cannot be raised, a thread's exception, and log records
  that no handler takes, write through the printer too
  (`provsnap.cli.output.last_resorts`).
- A stream that cannot be written, as one whose reader went away or whose
  disk is full, is given up. Before the process exits, `main` points its
  descriptor at the null device, so that Python's last flush of it
  succeeds. The command's own exit status stands, and no traceback is
  written.
- Shell completion is off. The tool answers no `_PROVSNAP_COMPLETE`
  request, and reads nothing for one from the process's environment, since
  it reads its settings from the mapping it is given alone.

When the arguments cannot be parsed, whether the command's own `--json`
flag is set is not known. The tool then writes its JSON object when `--json`
is among the arguments before any `--`, and text otherwise.

The commands are registered on `app`, and those under `provsnap store` on
`store`, in one place: `_register_commands`.
"""

import io
import os
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from typing import Annotated, Any, TextIO, override

import typer
from typer.core import TyperGroup
from typer.main import get_command

import provsnap
from provsnap._core.errors import InternalError, UsageError
from provsnap.cli.failures import INTERRUPT_STATUS, failure_of
from provsnap.cli.output import Invocation, Output, Printer, last_resorts

PROG = "provsnap"
"""The program's name, as the usage line shows it."""

JSON_FLAG = "--json"
"""The flag with which a command writes one JSON object."""

END_OF_OPTIONS = "--"
"""The argument after which no argument is an option."""

HELP_FLAG = "--help"
"""The flag that prints a command's help."""


class _Group(TyperGroup):
    """The application's group of commands, which answers no completion request.

    Typer reads `_PROVSNAP_COMPLETE` from the process's environment through
    this method, before it parses anything, and answers a request it finds.
    Here the method does nothing, so nothing is read.
    """

    @override
    def _main_shell_completion(
        self,
        ctx_args: MutableMapping[str, Any],
        prog_name: str,
        complete_var: str | None = None,
    ) -> None:
        del ctx_args, prog_name, complete_var


app = typer.Typer(
    name=PROG,
    cls=_Group,
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)
"""The application, whose commands are registered in `_register_commands`."""

store = typer.Typer(
    name="store",
    help="Look after the local store.",
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)
"""The `provsnap store` group of commands."""

app.add_typer(store)


class _VersionAsked(Exception):  # noqa: N818 - a signal from parsing, not an error
    """`--version` was given, which ends the parsing."""


def _version(*, asked: bool) -> None:
    if asked:
        raise _VersionAsked


@app.callback()
def _root(
    *,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            is_eager=True,
            callback=_version,
            help="Print provsnap's version and exit.",
        ),
    ] = False,
) -> None:
    """Rebuild, verify, and cite the exact datasets behind your scientific results."""
    # The flag's eager callback has already ended the parsing when it is set.
    del version


def _register_commands(app: typer.Typer, store: typer.Typer) -> None:
    """Register the commands on the application and on its `store` group.

    This is the one place where commands are added. Every command on the
    application and on `store` comes from `provsnap.cli.commands`, which
    registers them here. Each command's callback returns an `Invocation`,
    and takes `--json` with `provsnap.cli.output.JSON_HELP` as its help.

    Args:
        app: The application.
        store: The `store` group.
    """
    # Imported here, in the one place that registers commands; the commands'
    # module imports nothing of this one.
    from provsnap.cli.commands import register  # noqa: PLC0415 - see the comment above

    register(app, store)


_register_commands(app, store)


def main(args: Sequence[str] | None = None) -> int:
    """Run the command-line tool, as the `provsnap` command does.

    Args:
        args: The arguments, without the program's name; the process's own
            by default.

    Returns:
        The status that the process exits with.
    """
    printer = Printer(_stream(sys.stdout), _stream(sys.stderr))
    status = run(
        sys.argv[1:] if args is None else args, printer=printer, environ=os.environ
    )
    for stream in printer.gone:
        _drop(stream)
    return status


def run(
    args: Sequence[str],
    *,
    printer: Printer,
    environ: Mapping[str, str],
    application: typer.Typer = app,
) -> int:
    """Parse the arguments, run the command, and write what it gives.

    Args:
        args: The arguments, without the program's name.
        printer: The printer, through which everything is written.
        environ: The environment, which a command reads its settings from.
        application: The application whose commands the arguments name:
            `app`, or a test's own.

    Returns:
        The status that the process exits with.
    """
    with last_resorts(printer):
        try:
            return _run(args, printer, environ, application)
        except KeyboardInterrupt:
            # A Ctrl-C between the parsing and the work, or while the outcome
            # is written: nothing is left to report it through.
            return INTERRUPT_STATUS


def _run(
    args: Sequence[str],
    printer: Printer,
    environ: Mapping[str, str],
    application: typer.Typer,
) -> int:
    parsed = _parse(args, printer, application)
    if isinstance(parsed, int):
        return parsed
    output = Output(printer, command=parsed.command, json=parsed.json)
    try:
        parsed.work(output, environ)
    except BaseException as error:  # noqa: BLE001 - every way a command ends is reported, an interrupt and an exit among them
        failure = failure_of(error)
    else:
        failure = None
    return output.finish(failure)


def _parse(
    args: Sequence[str], printer: Printer, application: typer.Typer
) -> Invocation | int:
    # The command that the arguments name, or the exit status once the
    # parsing has ended the run: help, the version, or a usage error.
    shown_out, shown_err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(shown_out), redirect_stderr(shown_err):
            parsed = get_command(application).main(
                list(args), prog_name=PROG, standalone_mode=False
            )
    except BaseException as error:  # noqa: BLE001 - whatever ends the parsing is reported, as the work's failures are
        _write_again(printer, shown_out, shown_err)
        return _parse_ended(args, printer, error)
    _write_again(printer, shown_out, shown_err)
    return _parsed(args, printer, parsed)


def _parse_ended(args: Sequence[str], printer: Printer, error: BaseException) -> int:
    # What the parsing raised in place of returning.
    if isinstance(error, _VersionAsked):
        printer.out([f"{PROG} {provsnap.__version__}"])
        return 0
    if isinstance(error, typer.TyperException):
        return _usage_failure(args, printer, error)
    return _failure(args, printer, None, error)


def _parsed(args: Sequence[str], printer: Printer, parsed: object) -> Invocation | int:
    # What the parsing returned: a command's invocation, or a status.
    if isinstance(parsed, Invocation):
        return parsed
    if parsed == INTERRUPT_STATUS:
        # A Ctrl-C while typer parses comes back as this status.
        return _failure(args, printer, None, KeyboardInterrupt())
    if parsed == 0:
        # Help was written.
        return 0
    return _failure(
        args,
        printer,
        None,
        InternalError("the command line was parsed into no command to run"),
    )


def _usage_failure(
    args: Sequence[str], printer: Printer, error: typer.TyperException
) -> int:
    message = error.format_message()
    context = getattr(error, "ctx", None)
    if context is None:
        return _failure(args, printer, None, UsageError(message))
    path = str(context.command_path)
    names = path.split(" ")[1:]
    # A group, such as `store`, is no command of its own.
    command = None if hasattr(context.command, "commands") else " ".join(names)
    usage = [
        str(context.get_usage()),
        f"Try '{path} {HELP_FLAG}' for help.",
    ]
    return _failure(args, printer, command or None, UsageError(message), usage=usage)


def _failure(
    args: Sequence[str],
    printer: Printer,
    command: str | None,
    error: BaseException,
    *,
    usage: Sequence[str] = (),
) -> int:
    output = Output(printer, command=command, json=_asks_for_json(args))
    return output.finish(failure_of(error), usage=usage)


def _asks_for_json(args: Sequence[str]) -> bool:
    options = list(args)
    if END_OF_OPTIONS in options:
        options = options[: options.index(END_OF_OPTIONS)]
    return JSON_FLAG in options


def _write_again(
    printer: Printer, shown_out: io.StringIO, shown_err: io.StringIO
) -> None:
    printer.out(_lines(shown_out.getvalue()))
    printer.err(_lines(shown_err.getvalue()))


def _lines(text: str) -> list[str]:
    # Split at line feeds alone: every other break is escaped where it stands.
    if not text:
        return []
    return text.removesuffix("\n").split("\n")


def _stream(stream: TextIO | None) -> TextIO:
    # Python sets a standard stream to `None` when its descriptor was not
    # open as the process started. Such a stream is given as one that is
    # closed, which the printer gives up at its first write.
    if stream is not None:
        return stream
    closed = io.StringIO()
    closed.close()
    return closed


def _drop(stream: TextIO) -> None:
    # The stream could not be written, and Python flushes it once more as it
    # exits, which would fail with a message outside the printer and exit
    # 120. Pointing its descriptor at the null device lets that flush
    # succeed, and the command's status stand.
    try:
        descriptor = stream.fileno()
    except (OSError, ValueError):
        # A stream that is closed, or no file, as a test's, has nothing to
        # point, and Python does not flush it.
        return
    null = os.open(os.devnull, os.O_WRONLY)
    if null == descriptor:
        # The descriptor was closed, so the null device took its number, and
        # stays open as the stream's.
        return
    try:
        os.dup2(null, descriptor)
    finally:
        os.close(null)

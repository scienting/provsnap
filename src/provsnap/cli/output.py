# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""The one printer of the command-line tool, and the output of one command.

Every byte that the tool writes passes through `Printer`, so that no string
from a provider, a lock, a recipe, a path, or an error reaches a terminal as
it is (ADR 0013, ADR 0070). Two forms:

- **Text.** Each line is escaped by `escape`: every control character,
  `C0`, `DEL`, and `C1`; every format character, the bidirectional controls
  among them; every lone surrogate; and the line and paragraph separators,
  which break a line as a newline does. Each becomes a visible escape, `\x1b`,
  `\u202e`, or `\U000e0001`, and nothing is stripped. A backslash is not
  escaped, so a SMILES string or a path keeps its own. Text the output's
  encoding cannot hold is escaped the same way, never lost.
- **JSON.** With `--json`, a command writes one JSON object, all of it
  ASCII: every character outside ASCII, and every control character `DEL`
  included, is a JSON escape, so the object holds every string whole and
  no control reaches a terminal.

`Output` is what one command writes. Without `--json`, its result goes to
standard output as it comes, and its notices and its failure to standard
error. With `--json`, it writes one object to standard output at the end:
`command`, `ok`, `exit_code`, `notices`, the command's `result` when it
gave one, and on failure `error`, with the error's `code` and `message` and
`members`, the code of every member of the group in its cause.

A command's callback returns an `Invocation`, its work not yet run, and the
tool runs that work outside the command-line framework, so that the
framework never sees an error of the work, an interrupt included.

The notices are `contact_notice`, which asks the user to name their own
contact while provsnap's default is in use, and `waiting_notice`, which
reports that the run waits for the store lock.

A stream that cannot be written, because its reader went away, its disk is
full, or its descriptor or the stream itself is closed, is given up: what
is left for it goes nowhere, and the command's exit status stands. A stream
that does not block, and has no room yet, is not given up. The printer
waits until its descriptor can be written and writes the rest, as a stream
that blocks would, so a reader that falls behind still gets every byte.

While a command runs, `last_resorts` sends through the printer what Python
would write to standard error by itself. That is a warning, an exception
that cannot be raised, an exception that ends a thread, and a log record
that no handler takes. Each is named by its class and module, or its level and
logger, as the stand-in of an exception that is not provsnap's names it,
and holds none of its text.
"""

import io
import json
import logging
import selectors
import sys
import threading
import unicodedata
import warnings
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TextIO, override

from provsnap._core.errors import InternalError
from provsnap._engine.settings import CONTACT_VARIABLE, Settings
from provsnap._net.events import DEFAULT_CONTACT
from provsnap.cli.failures import Failure, failure_of

type JsonValue = (
    bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
)
"""A value that the JSON encoder writes: an object's keys are strings."""

ESCAPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
"""The Unicode general categories whose characters are printed escaped:
controls, format characters, surrogates, and the line and paragraph
separators."""

JSON_HELP = "Write one JSON object to standard output, in place of text."
"""The help of every command's `--json` option."""

CONTACT_NOTICE = (
    f"requests name provsnap's default contact, {DEFAULT_CONTACT}; set"
    f" {CONTACT_VARIABLE} to an email address or URL where a provider can"
    " reach you"
)
"""The notice that `lock` prints while provsnap's default contact is in use."""

ERROR_PREFIX = "error"
"""What starts the line of a failure in text."""

MEMBERS_PREFIX = "errors raised together"
"""What starts the line of the members' codes in text."""

NOTICE_PREFIX = "notice"
"""What starts the line of a notice in text."""

WARNING_PREFIX = "warning"
"""What starts a line that one of Python's writers of last resort gives."""

_SHOW_WARNING = "showwarning"

_DEL = "\x7f"
_ESCAPED_DEL = "\\u007f"
# The widest code points that an escape of two and of four hexadecimal digits
# can write.
_TWO_DIGITS = 0xFF
_FOUR_DIGITS = 0xFFFF


def escape(text: str) -> str:
    r"""Return text with every character that could deceive a terminal escaped.

    Args:
        text: The text, from any source.

    Returns:
        The text with each character of `ESCAPED_CATEGORIES` replaced by a
        visible escape: `\x` and two hexadecimal digits up to `U+00FF`,
        `\u` and four up to `U+FFFF`, and `\U` and eight beyond.

    Examples:
        >>> escape("a\x1b[31mb")
        'a\\x1b[31mb'
        >>> escape("file\u202egpj.exe")
        'file\\u202egpj.exe'
        >>> escape(r"C\C=C/C")
        'C\\C=C/C'
    """
    # A printable string, as Python reads one, holds no control, format, or
    # surrogate character and no separator but the space.
    if text.isprintable():
        return text
    return "".join(_escaped(character) for character in text)


def _escaped(character: str) -> str:
    if unicodedata.category(character) not in ESCAPED_CATEGORIES:
        return character
    point = ord(character)
    if point <= _TWO_DIGITS:
        return f"\\x{point:02x}"
    if point <= _FOUR_DIGITS:
        return f"\\u{point:04x}"
    return f"\\U{point:08x}"


def json_text(value: JsonValue) -> str:
    r"""Return a value as JSON text that is all ASCII and holds no control.

    Args:
        value: The value.

    Returns:
        The JSON text, on one line.

    Raises:
        InternalError: If the value holds a float that is not finite, or
            anything that JSON cannot hold.

    Examples:
        >>> print(json_text({"note": "a\x1bb\u202ec\x7f"}))
        {"note": "a\u001bb\u202ec\u007f"}
    """
    try:
        text: str | None = json.dumps(value, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        text = None
    # Raised outside the handler, so that the encoder's message, which may
    # quote the value, is not even its context.
    if text is None:
        msg = "a command's JSON output holds a value that JSON cannot hold"
        raise InternalError(msg)
    # The encoder leaves `DEL` as it is, since JSON needs no escape for it.
    # `DEL` never appears in the syntax of JSON, so each one is in a string.
    return text.replace(_DEL, _ESCAPED_DEL)


class Printer:
    """The one way the command-line tool writes, to its two output streams.

    It is safe to use from several threads, since a run's notices come from
    the thread that runs its work while the tool's own thread waits.
    """

    def __init__(self, stdout: TextIO, stderr: TextIO) -> None:
        """Make a printer.

        Args:
            stdout: Standard output.
            stderr: Standard error.
        """
        self._stdout = stdout
        self._stderr = stderr
        self._lock = threading.Lock()
        self._gone: list[TextIO] = []

    @property
    def gone(self) -> tuple[TextIO, ...]:
        """The streams that could not be written, and so are written no more.

        A stream is gone when its reader went away, as `head` does, when its
        disk is full, or when its descriptor or the stream itself is closed.
        """
        with self._lock:
            return tuple(self._gone)

    def out(self, lines: Iterable[str]) -> None:
        """Write lines to standard output, each escaped.

        Args:
            lines: The lines, without their newlines.
        """
        self._write(self._stdout, [escape(line) for line in lines])

    def err(self, lines: Iterable[str]) -> None:
        """Write lines to standard error, each escaped.

        Args:
            lines: The lines, without their newlines.
        """
        self._write(self._stderr, [escape(line) for line in lines])

    def json(self, value: JsonValue) -> None:
        """Write one value to standard output as one line of ASCII JSON.

        Args:
            value: The value.
        """
        self._write(self._stdout, [json_text(value)])

    def _write(self, stream: TextIO, lines: list[str]) -> None:
        if not lines:
            return
        text = "".join(f"{line}\n" for line in lines)
        with self._lock:
            if any(stream is gone for gone in self._gone):
                return
            try:
                _put(stream, text)
            except (OSError, ValueError):
                # The system refused the write, or the stream is closed; what
                # is left to write to it goes nowhere.
                self._gone.append(stream)


def _put(stream: TextIO, text: str) -> None:
    # What the stream's encoding cannot hold is escaped, not lost.
    encoding = getattr(stream, "encoding", None)
    binary = getattr(stream, "buffer", None)
    if not isinstance(encoding, str):
        _all_written(stream, stream.write, text, stream.flush)
        return
    if not isinstance(binary, io.BufferedIOBase):
        text = text.encode(encoding, "backslashreplace").decode(encoding)
        _all_written(stream, stream.write, text, stream.flush)
        return
    # A text stream drops the bytes it passed on when its buffer's write
    # would block, and cannot tell how many were written, so the bytes go to
    # the buffer itself, which keeps them and reports the count. What the
    # text stream holds goes first. On the systems that provsnap runs on, a
    # text stream writes a newline as it is.
    _flushed(stream, stream.flush)
    data = memoryview(text.encode(encoding, "backslashreplace"))
    _all_written(stream, binary.write, data, binary.flush)


def _all_written[T: (str, memoryview)](
    stream: TextIO,
    write: Callable[[T], object],
    data: T,
    flush: Callable[[], object],
) -> None:
    # Each write that would block reports how much of it the stream took;
    # the rest is written once the descriptor has room.
    start = 0
    while start < len(data):
        try:
            write(data[start:])
        except BlockingIOError as blocked:
            # An error made without a count reports none taken.
            start += getattr(blocked, "characters_written", 0)
            _wait_for_room(stream)
        else:
            start = len(data)
    _flushed(stream, flush)


def _flushed(stream: TextIO, flush: Callable[[], object]) -> None:
    # A buffer whose flush would block keeps what it could not write.
    while True:
        try:
            flush()
        except BlockingIOError:
            _wait_for_room(stream)
        else:
            return


def _wait_for_room(stream: TextIO) -> None:
    # As long as a stream that blocks would wait: until the reader makes
    # room, with no time limit.
    with selectors.DefaultSelector() as selector:
        selector.register(stream.fileno(), selectors.EVENT_WRITE)
        selector.select()


class Output:
    """What one command writes, in text or as one JSON object.

    The work of a command hands it its notices and its result, and the tool
    hands it the command's failure, if any, when the work has ended.
    """

    def __init__(self, printer: Printer, *, command: str | None, json: bool) -> None:
        """Start a command's output.

        Args:
            printer: The printer.
            command: The command's name, as `lock` or `store rebuild`, or
                `None` when the arguments name none.
            json: Whether the command writes one JSON object.
        """
        self._printer = printer
        self._command = command
        self._json = json
        self._lock = threading.Lock()
        self._notices: list[str] = []
        self._result: JsonValue = None
        self._has_result = False
        self._finished = False

    @property
    def json(self) -> bool:
        """Whether the command writes one JSON object."""
        return self._json

    def notice(self, text: str) -> None:
        """Hand on a notice: printed at once as text, or kept for the object.

        Args:
            text: The notice, one line.
        """
        if self._json:
            with self._lock:
                self._notices.append(text)
        else:
            self._printer.err([f"{NOTICE_PREFIX}: {text}"])

    def result(self, lines: Sequence[str], data: JsonValue) -> None:
        """Hand on the command's result: printed at once as text, or kept.

        A command that fails may still hand on a result, as `verify` hands
        on its report.

        Args:
            lines: The result as text, one string a line.
            data: The result as a JSON value.

        Raises:
            InternalError: If the command already handed on a result.
        """
        with self._lock:
            if self._has_result:
                msg = "a command handed on its result twice"
                raise InternalError(msg)
            self._has_result = True
            self._result = data
        if not self._json:
            self._printer.out(lines)

    def finish(self, failure: Failure | None, *, usage: Sequence[str] = ()) -> int:
        """End the output, and return the status that the process exits with.

        Args:
            failure: The command's failure, or `None` when it succeeded.
            usage: Lines about how to call the command, written above a
                failure in text, as a usage error has.

        Returns:
            The failure's exit status, or 0.

        Raises:
            InternalError: If the output already ended.
        """
        with self._lock:
            if self._finished:
                msg = "a command's output ended twice"
                raise InternalError(msg)
            self._finished = True
        status = 0 if failure is None else failure.exit_status
        if self._json:
            return self._write_object(failure, status)
        if failure is not None:
            lines = [*usage, f"{ERROR_PREFIX}: {failure.code}: {failure.message}"]
            if failure.members:
                lines.append(f"{MEMBERS_PREFIX}: {', '.join(failure.members)}")
            self._printer.err(lines)
        return status

    def _write_object(self, failure: Failure | None, status: int) -> int:
        try:
            self._printer.json(self._object(failure, status, result=self._has_result))
        except InternalError as defect:
            # The result holds what JSON cannot hold, a defect of the command,
            # which is reported in place of its outcome, without the result.
            failure = failure_of(defect)
            self._printer.json(self._object(failure, failure.exit_status, result=False))
            return failure.exit_status
        return status

    def _object(
        self, failure: Failure | None, status: int, *, result: bool
    ) -> JsonValue:
        shown: dict[str, JsonValue] = {
            "command": self._command,
            "ok": failure is None,
            "exit_code": status,
            "notices": list[JsonValue](self._notices),
        }
        if result:
            shown["result"] = self._result
        if failure is not None:
            shown["error"] = {
                "code": failure.code,
                "message": failure.message,
                "members": list[JsonValue](failure.members),
            }
        return shown


@dataclass(frozen=True, slots=True, kw_only=True)
class Invocation:
    """A command as its callback parsed it, with its work not yet run.

    Attributes:
        command: The command's name, as `lock` or `store rebuild`.
        json: Whether the command writes one JSON object.
        work: The command's work, which the tool runs with the command's
            output and the process's environment. What it raises is the
            command's failure.
    """

    command: str
    json: bool
    work: Callable[[Output, Mapping[str, str]], None]


@contextmanager
def last_resorts(printer: Printer) -> Generator[None]:
    """Send Python's writers of last resort through the printer, within a block.

    Within the block, a warning, an exception that cannot be raised, an
    exception that ends a thread other than by `SystemExit`, and a log record
    that no handler takes each write one line to standard error through the
    printer, starting `warning:`. Each names the class and module of what it
    reports, or the record's level and logger, and none of its text, which
    can come from anywhere. The writers in place before are put back at the
    end of the block.

    Args:
        printer: The printer.

    Yields:
        Nothing; the block runs inside.
    """
    saved = (
        warnings.showwarning,
        sys.unraisablehook,
        threading.excepthook,
        logging.lastResort,
    )

    def show_warning(  # noqa: PLR0913, PLR0917 - the signature that `warnings` calls
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: TextIO | None = None,
        line: str | None = None,
    ) -> None:
        del message, filename, lineno, file, line
        printer.err([f"{WARNING_PREFIX}: a warning was issued: {_named(category)}"])

    # The type of the hook's argument is named in the stubs alone.
    def ignored(unraisable: "sys.UnraisableHookArgs") -> None:
        kind = unraisable.exc_type
        printer.err([f"{WARNING_PREFIX}: an exception was ignored: {_named(kind)}"])

    def thread_ended(failed: threading.ExceptHookArgs) -> None:
        kind = failed.exc_type
        # Python's own hook is silent about an exit, and so is this one.
        if issubclass(kind, SystemExit):
            return
        printer.err([f"{WARNING_PREFIX}: an exception ended a thread: {_named(kind)}"])

    # The type checker takes a function of a module as a type of its own,
    # which no other function can be assigned to, so the warnings module's
    # is set by name.
    setattr(warnings, _SHOW_WARNING, show_warning)
    sys.unraisablehook = ignored
    threading.excepthook = thread_ended
    logging.lastResort = _LastResort(printer)
    try:
        yield
    finally:
        setattr(warnings, _SHOW_WARNING, saved[0])
        sys.unraisablehook, threading.excepthook, logging.lastResort = saved[1:]


class _LastResort(logging.Handler):
    # Logging's handler of last resort, which takes a record of level warning
    # or above that no other handler takes.

    def __init__(self, printer: Printer) -> None:
        super().__init__(logging.WARNING)
        self._printer = printer

    @override
    def emit(self, record: logging.LogRecord) -> None:
        line = (
            f"{WARNING_PREFIX}: a log record of level {record.levelname} was"
            f" written by the logger {record.name}"
        )
        self._printer.err([line])


def _named(kind: type[BaseException]) -> str:
    return f"{kind.__qualname__}, from the module {kind.__module__}"


def contact_notice(output: Output, settings: Settings) -> None:
    """Ask the user to name their own contact, while provsnap's default is in use.

    Args:
        output: The command's output.
        settings: The run's settings.
    """
    if settings.default_contact:
        output.notice(CONTACT_NOTICE)


def waiting_notice(output: Output) -> Callable[[str], None]:
    """Return what hands the store lock's notice on, for a run that must wait.

    The store calls it once, with its own text, when another provsnap
    process holds the store exclusively and the run starts to wait.

    Args:
        output: The command's output.

    Returns:
        The function to give the store as its notice.
    """

    def hand_on(text: str) -> None:
        output.notice(text)

    return hand_on

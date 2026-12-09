# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the command-line tool's printer and output, `provsnap.cli.output`.

The printer is the one way the tool writes, so every string from a provider,
a lock, a recipe, or a path reaches it, and none may reach a terminal with a
control or a format character in it. The fixtures are those that the threat
model names for the printer: `ESC`, `CR`, `BEL`, the right-to-left override
`U+202E`, and the left-to-right isolate `U+2066`. They come in strings as a
provider serves them and as a lock holds them. Each must print as a visible escape in
text, and stay whole, as a JSON escape, in `--json` output.
"""

import errno
import gc
import io
import json
import logging
import os
import sys
import threading
import unicodedata
import warnings
from collections.abc import Buffer, Iterator
from pathlib import Path
from typing import override

import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.errors import InternalError
from provsnap._engine.settings import Settings
from provsnap._net.transport import DEFAULT_CONTACT
from provsnap._store.lock import WAIT_NOTICE
from provsnap.cli.failures import Failure
from provsnap.cli.output import (
    CONTACT_NOTICE,
    ESCAPED_CATEGORIES,
    Output,
    Printer,
    contact_notice,
    escape,
    json_text,
    last_resorts,
    waiting_notice,
)

FIXTURES = {
    "ESC": ("\x1b", r"\x1b"),
    "CR": ("\r", r"\x0d"),
    "BEL": ("\x07", r"\x07"),
    "U+202E": ("\u202e", r"\u202e"),
    "U+2066": ("\u2066", r"\u2066"),
}
"""The threat model's fixtures for the printer, each with its visible escape."""

PROVIDER_NOTE = "a note\x1b[31m from upstream\r\x07 with \u202ereversed\u2066 text"
"""A provider string that holds every fixture, as a fixture note may."""

PROVIDER_NOTE_SHOWN = (
    r"a note\x1b[31m from upstream\x0d\x07 with \u202ereversed\u2066 text"
)
"""How the printer shows `PROVIDER_NOTE`."""

LOCK_NAME = "items\u202etxt.gz\x1b]8;;https://evil.example\x07"
"""An artifact's name as a lock could hold it, with a hyperlink escape."""

LOCK_NAME_SHOWN = r"items\u202etxt.gz\x1b]8;;https://evil.example\x07"
"""How the printer shows `LOCK_NAME`."""


def _printer() -> tuple[Printer, io.StringIO, io.StringIO]:
    stdout, stderr = io.StringIO(), io.StringIO()
    return Printer(stdout, stderr), stdout, stderr


def _failure(
    code: str = "integrity",
    message: str = "the blob does not match",
    members: tuple[str, ...] = (),
    exit_status: int = 4,
) -> Failure:
    return Failure(code=code, message=message, members=members, exit_status=exit_status)


@pytest.mark.parametrize(("raw", "shown"), FIXTURES.values(), ids=list(FIXTURES))
def test_each_fixture_prints_as_a_visible_escape(raw: str, shown: str) -> None:
    """Each fixture becomes its escape, and the text around it stays."""
    assert escape(f"a{raw}b") == f"a{shown}b"


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("\x00", r"\x00"),
        ("\t", r"\x09"),
        ("\n", r"\x0a"),
        ("\x7f", r"\x7f"),
        ("\x85", r"\x85"),
        ("\x9b", r"\x9b"),
        ("\u00ad", r"\xad"),
        ("\u061c", r"\u061c"),
        ("\u200b", r"\u200b"),
        ("\u200e", r"\u200e"),
        ("\u200f", r"\u200f"),
        ("\u202a", r"\u202a"),
        ("\u2069", r"\u2069"),
        ("\u2028", r"\u2028"),
        ("\u2029", r"\u2029"),
        ("\ufeff", r"\ufeff"),
        ("\ud800", r"\ud800"),
        ("\udfff", r"\udfff"),
        ("\U000e0001", r"\U000e0001"),
        ("\U000e007f", r"\U000e007f"),
    ],
    ids=lambda value: f"U+{ord(value):04X}" if len(value) == 1 else value,
)
def test_every_control_format_surrogate_and_separator_is_escaped(
    raw: str, shown: str
) -> None:
    """`C0`, `DEL`, `C1`, the format characters, lone surrogates, and separators."""
    assert escape(raw) == shown


@pytest.mark.parametrize(
    "text",
    [
        "plain ASCII, with spaces",
        r"C\C=C/C",
        r"a\x1b is four characters",
        "caf\u00e9 \u4e2d\u6587 \U0001f9ec",
        "a\u00a0non-breaking space",
        "",
    ],
    ids=["ascii", "smiles", "a-backslash", "non-ascii", "nbsp", "empty"],
)
def test_printable_text_is_unchanged(text: str) -> None:
    """Nothing printable changes, a backslash included."""
    assert escape(text) == text


@given(st.text(alphabet=st.characters(exclude_categories=())))
def test_no_escaped_character_survives_escaping(text: str) -> None:
    """The escaped text holds no character of the escaped categories."""
    shown = escape(text)
    assert [
        character
        for character in shown
        if unicodedata.category(character) in ESCAPED_CATEGORIES
    ] == []
    assert escape(shown) == shown


def test_provider_and_lock_strings_print_escaped() -> None:
    """Strings as a provider serves them and as a lock holds them."""
    assert escape(PROVIDER_NOTE) == PROVIDER_NOTE_SHOWN
    assert escape(LOCK_NAME) == LOCK_NAME_SHOWN


@pytest.mark.parametrize(
    "value",
    [
        PROVIDER_NOTE,
        LOCK_NAME,
        "\ud800 lone",
        "caf\u00e9 \U0001f9ec",
        "\x7f\x00\u2028",
        {"nested": [PROVIDER_NOTE, 1, 2.5, True, None]},
    ],
    ids=["provider", "lock", "surrogate", "non-ascii", "controls", "nested"],
)
def test_json_is_ascii_holds_no_control_and_keeps_every_string_whole(
    value: object,
) -> None:
    """Every character outside printable ASCII is a JSON escape, and nothing is lost."""
    text = json_text(untyped(value))
    assert all(" " <= character <= "~" for character in text), text
    assert json.loads(text) == value


def test_json_escapes_del_and_every_fixture() -> None:
    """The encoder's escapes, and the escape of `DEL`, which it leaves as it is."""
    assert json_text("a\x1b\r\x07\u202e\u2066\x7fb") == (
        r'"a\u001b\r\u0007\u202e\u2066\u007fb"'
    )


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), {"bytes": b"x"}, {(1, 2): "x"}],
    ids=["nan", "infinity", "bytes", "key"],
)
def test_json_refuses_what_json_cannot_hold(value: object) -> None:
    """A defect in a command's result, which names nothing of the value."""
    message = "a command's JSON output holds a value that JSON cannot hold"
    with raises_exactly(InternalError, message):
        json_text(untyped(value))


def test_the_printer_escapes_each_line_and_ends_it() -> None:
    """Lines go to their stream, each escaped and ended with a newline."""
    printer, stdout, stderr = _printer()
    printer.out([PROVIDER_NOTE, "second"])
    printer.err([LOCK_NAME])
    printer.out([])
    assert stdout.getvalue() == f"{PROVIDER_NOTE_SHOWN}\nsecond\n"
    assert stderr.getvalue() == f"{LOCK_NAME_SHOWN}\n"


def test_the_printer_writes_json_on_one_line() -> None:
    """One object, one line, on standard output."""
    printer, stdout, stderr = _printer()
    printer.json({"note": PROVIDER_NOTE})
    assert stdout.getvalue() == json_text({"note": PROVIDER_NOTE}) + "\n"
    assert stdout.getvalue().count("\n") == 1
    assert stderr.getvalue() == ""


def test_text_that_the_encoding_cannot_hold_is_escaped() -> None:
    """An ASCII terminal gets an escape for each character it cannot show."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", write_through=True)
    Printer(stream, stream).out(["caf\u00e9 \u4e2d \U0001f9ec"])
    assert raw.getvalue() == rb"caf\xe9 \u4e2d \U0001f9ec" + b"\n"


def test_text_is_escaped_for_a_stream_with_no_buffer(tmp_path: Path) -> None:
    """A text stream whose file has no buffer of its own escapes the same way."""
    path = tmp_path / "terminal"
    with (
        io.FileIO(path, "w") as raw,
        io.TextIOWrapper(raw, encoding="ascii", write_through=True) as stream,
    ):
        Printer(stream, stream).out(["caf\u00e9"])
    assert path.read_bytes() == rb"caf\xe9" + b"\n"


@pytest.fixture
def room() -> Iterator[int]:
    """A descriptor with room to write, as a pipe has once its reader reads."""
    reader, writer = os.pipe()
    try:
        yield writer
    finally:
        os.close(reader)
        os.close(writer)


class _Crowded(io.BytesIO):
    """A buffer that does not block, with room for few bytes at first.

    Each write takes at most the next amount of room, and reports a block
    with the count it took; its first flush reports a block too.
    """

    def __init__(self, rooms: list[int], descriptor: int) -> None:
        super().__init__()
        self.rooms = rooms
        self.descriptor = descriptor
        self.blocked_flushes = 1

    @override
    def write(self, data: Buffer, /) -> int:
        chunk = bytes(data)
        if self.rooms and len(chunk) > self.rooms[0]:
            taken = super().write(chunk[: self.rooms.pop(0)])
            raise BlockingIOError(errno.EAGAIN, "the pipe is full", taken)
        return super().write(chunk)

    @override
    def flush(self) -> None:
        if self.blocked_flushes:
            self.blocked_flushes -= 1
            raise BlockingIOError(errno.EAGAIN, "the pipe is full", 0)

    @override
    def fileno(self) -> int:
        return self.descriptor


def test_a_stream_that_would_block_is_written_whole_once_it_has_room(
    room: int,
) -> None:
    """Every byte arrives, in order, and the stream is not given up."""
    raw = _Crowded([5, 0, 12], room)
    stream = io.TextIOWrapper(raw, encoding="ascii")
    printer = Printer(stream, io.StringIO())
    printer.out(["caf\u00e9", "a second line, longer than the room"])
    printer.out(["a third"])
    assert raw.getvalue() == (
        rb"caf\xe9" + b"\na second line, longer than the room\na third\n"
    )
    assert raw.rooms == []
    assert printer.gone == ()


class _CrowdedText(io.StringIO):
    """A text stream with no buffer whose first write blocks.

    It takes the given number of characters first and reports that count,
    or, given none, takes nothing and reports no count.
    """

    def __init__(self, descriptor: int | None, *, taken: int | None) -> None:
        super().__init__()
        self.descriptor = descriptor
        self.taken = taken
        self.blocked = False

    @override
    def write(self, text: str, /) -> int:
        if self.blocked:
            return super().write(text)
        self.blocked = True
        if self.taken is None:
            raise BlockingIOError(errno.EAGAIN, "the pipe is full")
        super().write(text[: self.taken])
        raise BlockingIOError(errno.EAGAIN, "the pipe is full", self.taken)

    @override
    def fileno(self) -> int:
        if self.descriptor is None:
            raise io.UnsupportedOperation
        return self.descriptor


def test_a_text_stream_that_would_block_resumes_from_its_count(room: int) -> None:
    """The count says how much it took; the rest follows."""
    stream = _CrowdedText(room, taken=len("took"))
    printer = Printer(stream, io.StringIO())
    printer.out(["took the rest"])
    assert stream.getvalue() == "took the rest\n"
    assert printer.gone == ()


def test_a_block_without_a_count_took_nothing(room: int) -> None:
    """The whole text is written again."""
    stream = _CrowdedText(room, taken=None)
    printer = Printer(stream, io.StringIO())
    printer.out(["whole"])
    assert stream.getvalue() == "whole\n"
    assert printer.gone == ()


def test_a_stream_that_would_block_with_no_descriptor_is_given_up() -> None:
    """Nothing can say when it has room, so it is written no more."""
    stream = _CrowdedText(None, taken=None)
    printer = Printer(stream, io.StringIO())
    printer.out(["lost"])
    printer.out(["lost too"])
    assert stream.getvalue() == ""
    assert printer.gone == (stream,)


class _ClosedPipe(io.StringIO):
    """A stream whose reader went away after its first write."""

    def __init__(self) -> None:
        super().__init__()
        self.tries = 0

    @override
    def write(self, text: str, /) -> int:
        self.tries += 1
        if self.tries > 1:
            raise BrokenPipeError
        return super().write(text)


def test_a_stream_whose_reader_went_away_is_written_no_more() -> None:
    """A broken pipe is noted, and later lines are dropped without a failure."""
    stdout, stderr = _ClosedPipe(), io.StringIO()
    printer = Printer(stdout, stderr)
    printer.out(["first"])
    assert printer.gone == ()
    printer.out(["second"])
    assert printer.gone == (stdout,)
    printer.out(["third"])
    printer.err(["still written"])
    assert stdout.getvalue() == "first\n"
    assert stdout.tries == 2
    assert stderr.getvalue() == "still written\n"
    assert printer.gone == (stdout,)


class _Refusing(io.StringIO):
    """A stream whose every write fails as the system or a closed stream fails it."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.tries = 0

    @override
    def write(self, text: str, /) -> int:
        self.tries += 1
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EBADF, "Bad file descriptor"),
        BrokenPipeError(errno.EPIPE, "Broken pipe"),
        ValueError("I/O operation on closed file."),
    ],
    ids=["full-disk", "closed-descriptor", "broken-pipe", "closed-stream"],
)
def test_a_stream_that_cannot_be_written_is_given_up(error: Exception) -> None:
    """A refused write marks the stream gone, raises nothing, and is not retried."""
    stdout, stderr = _Refusing(error), _Refusing(error)
    printer = Printer(stdout, stderr)
    printer.json({"ok": True})
    printer.out(["again"])
    printer.err(["first"])
    printer.err(["second"])
    assert printer.gone == (stdout, stderr)
    assert (stdout.tries, stderr.tries) == (1, 1)


def test_a_closed_stream_is_given_up() -> None:
    """A stream closed before the tool writes to it."""
    stdout, stderr = io.StringIO(), io.StringIO()
    stdout.close()
    printer = Printer(stdout, stderr)
    printer.out(["lost"])
    printer.err(["kept"])
    assert printer.gone == (stdout,)
    assert stderr.getvalue() == "kept\n"


def test_a_failure_s_object_keeps_its_status_when_standard_output_is_full() -> None:
    """The status is the command's, whatever happens to the object."""
    stdout = _Refusing(OSError(errno.ENOSPC, "No space left on device"))
    printer = Printer(stdout, io.StringIO())
    output = Output(printer, command="verify", json=True)
    assert output.finish(_failure()) == 4
    assert printer.gone == (stdout,)


def test_notices_from_several_threads_keep_whole_lines() -> None:
    """The work's thread and the tool's own write without mixing their lines."""
    printer, _, stderr = _printer()
    output = Output(printer, command="lock", json=False)
    threads = [
        threading.Thread(target=lambda n=n: output.notice(f"notice {n} " + "x" * 50))
        for n in range(20)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    lines = stderr.getvalue().splitlines()
    assert sorted(lines) == sorted(f"notice: notice {n} " + "x" * 50 for n in range(20))


def test_text_output_writes_as_it_comes() -> None:
    """Notices to standard error and the result to standard output, at once."""
    printer, stdout, stderr = _printer()
    output = Output(printer, command="verify", json=False)
    assert not output.json
    output.notice(PROVIDER_NOTE)
    assert stderr.getvalue() == f"notice: {PROVIDER_NOTE_SHOWN}\n"
    output.result([LOCK_NAME, "all ok"], {"items": []})
    assert stdout.getvalue() == f"{LOCK_NAME_SHOWN}\nall ok\n"
    assert output.finish(None) == 0
    assert stdout.getvalue() == f"{LOCK_NAME_SHOWN}\nall ok\n"
    assert stderr.getvalue() == f"notice: {PROVIDER_NOTE_SHOWN}\n"


def test_a_text_failure_names_its_code_and_every_member() -> None:
    """The usage first, then the error's code and message, then the members."""
    printer, stdout, stderr = _printer()
    output = Output(printer, command="lock", json=False)
    failure = _failure(
        code="interrupted",
        message="the run was interrupted",
        members=("interrupted", "store.blob_mismatch", "canceled"),
        exit_status=130,
    )
    assert output.finish(failure, usage=["Usage: provsnap lock", "Try this."]) == 130
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == (
        "Usage: provsnap lock\n"
        "Try this.\n"
        "error: interrupted: the run was interrupted\n"
        "errors raised together: interrupted, store.blob_mismatch, canceled\n"
    )


def test_a_text_failure_without_members_is_one_line() -> None:
    """No line of members when the cause is no group; its message is escaped."""
    printer, _, stderr = _printer()
    output = Output(printer, command="verify", json=False)
    assert output.finish(_failure(message=f"the blob {LOCK_NAME} differs")) == 4
    shown = f"error: integrity: the blob {LOCK_NAME_SHOWN} differs\n"
    assert stderr.getvalue() == shown


def test_json_output_on_success_is_one_object() -> None:
    """`command`, `ok`, `exit_code`, `notices`, and the result, in that order."""
    printer, stdout, stderr = _printer()
    output = Output(printer, command="store rebuild", json=True)
    assert output.json
    output.notice(PROVIDER_NOTE)
    output.notice(CONTACT_NOTICE)
    output.result(["ignored in JSON"], {"skipped": [LOCK_NAME]})
    assert stdout.getvalue() == ""
    assert output.finish(None) == 0
    assert stderr.getvalue() == ""
    text = stdout.getvalue()
    assert text.endswith("\n")
    assert text.count("\n") == 1
    shown = json.loads(text)
    assert list(shown) == ["command", "ok", "exit_code", "notices", "result"]
    assert shown == {
        "command": "store rebuild",
        "ok": True,
        "exit_code": 0,
        "notices": [PROVIDER_NOTE, CONTACT_NOTICE],
        "result": {"skipped": [LOCK_NAME]},
    }


def test_json_output_on_failure_holds_the_error_and_its_members() -> None:
    """`error` with its code, message, and members; no result unless one was given."""
    printer, stdout, stderr = _printer()
    output = Output(printer, command=None, json=True)
    failure = _failure(
        code="interrupted",
        message="the run was interrupted",
        members=("interrupted", "integrity"),
        exit_status=130,
    )
    assert output.finish(failure, usage=["not shown in JSON"]) == 130
    assert stderr.getvalue() == ""
    shown = json.loads(stdout.getvalue())
    assert list(shown) == ["command", "ok", "exit_code", "notices", "error"]
    assert shown == {
        "command": None,
        "ok": False,
        "exit_code": 130,
        "notices": [],
        "error": {
            "code": "interrupted",
            "message": "the run was interrupted",
            "members": ["interrupted", "integrity"],
        },
    }


def test_a_failed_command_may_still_give_its_result() -> None:
    """As `verify` gives its report with its failure."""
    printer, stdout, _ = _printer()
    output = Output(printer, command="verify", json=True)
    output.result([], {"items": [{"status": "mismatch"}]})
    assert output.finish(_failure()) == 4
    shown = json.loads(stdout.getvalue())
    assert list(shown) == ["command", "ok", "exit_code", "notices", "result", "error"]
    assert shown["result"] == {"items": [{"status": "mismatch"}]}


def test_a_result_given_twice_is_a_defect() -> None:
    """A command gives one result."""
    output = Output(_printer()[0], command="lock", json=True)
    output.result([], None)
    with raises_exactly(InternalError, "a command handed on its result twice"):
        output.result([], None)


def test_output_that_ended_cannot_end_again() -> None:
    """The object is written once."""
    printer, stdout, _ = _printer()
    output = Output(printer, command="lock", json=True)
    output.finish(None)
    with raises_exactly(InternalError, "a command's output ended twice"):
        output.finish(None)
    assert stdout.getvalue().count("\n") == 1


def test_the_contact_notice_is_one_line_naming_the_setting() -> None:
    """It names the default contact and the variable that replaces it."""
    assert "\n" not in CONTACT_NOTICE
    assert DEFAULT_CONTACT in CONTACT_NOTICE
    assert "PROVSNAP_CONTACT" in CONTACT_NOTICE


@pytest.mark.parametrize("form", ["text", "json"])
def test_the_contact_notice_comes_with_the_default_contact(form: str) -> None:
    """With the default contact, the notice; with the user's own, none."""
    printer, stdout, stderr = _printer()
    json_output = form == "json"
    output = Output(printer, command="lock", json=json_output)
    contact_notice(output, Settings())
    contact_notice(output, Settings(contact="lab@example.org"))
    output.finish(None)
    if json_output:
        assert json.loads(stdout.getvalue())["notices"] == [CONTACT_NOTICE]
        assert stderr.getvalue() == ""
    else:
        assert stderr.getvalue() == f"notice: {CONTACT_NOTICE}\n"
        assert stdout.getvalue() == ""


def test_the_waiting_notice_hands_on_the_store_s_text() -> None:
    """What the store gives when it waits for its lock reaches the user."""
    printer, _, stderr = _printer()
    output = Output(printer, command="verify", json=False)
    notice = waiting_notice(output)
    notice(WAIT_NOTICE)
    assert stderr.getvalue() == f"notice: {WAIT_NOTICE}\n"


def test_a_result_that_json_cannot_hold_is_reported_as_a_defect() -> None:
    """The object still comes, with the defect in place of the outcome, exit 1."""
    printer, stdout, stderr = _printer()
    output = Output(printer, command="verify", json=True)
    output.notice("kept")
    output.result([], {"ratio": float("nan")})
    assert output.finish(_failure()) == 1
    assert stderr.getvalue() == ""
    assert json.loads(stdout.getvalue()) == {
        "command": "verify",
        "ok": False,
        "exit_code": 1,
        "notices": ["kept"],
        "error": {
            "code": "internal",
            "message": "a command's JSON output holds a value that JSON cannot hold",
            "members": [],
        },
    }


def test_a_successful_command_s_unwritable_result_is_a_defect_too() -> None:
    """No failure, and still exit 1."""
    printer, stdout, _ = _printer()
    output = Output(printer, command="lock", json=True)
    output.result([], {"bytes": untyped(b"x")})
    assert output.finish(None) == 1
    assert json.loads(stdout.getvalue())["error"]["code"] == "internal"


class _Finalized:
    """An object whose `__del__` raises, which Python cannot raise anywhere."""

    def __del__(self) -> None:
        raise ValueError(PROVIDER_NOTE)


def _thread_that_fails() -> None:
    raise RuntimeError(PROVIDER_NOTE)


def test_python_s_writers_of_last_resort_go_through_the_printer() -> None:
    """A warning, a lost exception, a thread's exception, and a stray log record."""
    printer, stdout, stderr = _printer()
    logger = logging.getLogger("tests.cli.last_resort")
    logger.propagate = False
    try:
        with last_resorts(printer):
            with warnings.catch_warnings():
                warnings.simplefilter("always")
                warnings.warn(PROVIDER_NOTE, RuntimeWarning, stacklevel=1)
            _Finalized()
            gc.collect()
            thread = threading.Thread(target=_thread_that_fails)
            thread.start()
            thread.join(timeout=10)
            logger.warning("%s", PROVIDER_NOTE)
    finally:
        logger.propagate = True
    assert stdout.getvalue() == ""
    assert stderr.getvalue().splitlines() == [
        "warning: a warning was issued: RuntimeWarning, from the module builtins",
        "warning: an exception was ignored: ValueError, from the module builtins",
        "warning: an exception ended a thread: RuntimeError, from the module builtins",
        (
            "warning: a log record of level WARNING was written by the logger"
            " tests.cli.last_resort"
        ),
    ]


def test_a_thread_that_exits_is_left_silent() -> None:
    """As Python's own hook leaves it."""
    printer, _, stderr = _printer()
    with last_resorts(printer):
        thread = threading.Thread(target=sys.exit)
        thread.start()
        thread.join(timeout=10)
    assert stderr.getvalue() == ""


def test_the_writers_of_last_resort_are_put_back() -> None:
    """After the block, and after a block that raises."""
    before = (
        warnings.showwarning,
        sys.unraisablehook,
        threading.excepthook,
        logging.lastResort,
    )
    with last_resorts(_printer()[0]):
        assert warnings.showwarning is not before[0]
    with pytest.raises(LookupError), last_resorts(_printer()[0]):
        raise LookupError
    assert (
        warnings.showwarning,
        sys.unraisablehook,
        threading.excepthook,
        logging.lastResort,
    ) == before

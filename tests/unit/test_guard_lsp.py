# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the protocol framing in `tests/_guards/lsp.py`."""

import io
from typing import override

import pytest

from _guards import lsp


def test_a_message_round_trips_through_its_frame() -> None:
    """The header gives the length in bytes of the UTF-8 body, not in characters."""
    message = {"jsonrpc": "2.0", "method": "m", "params": {"text": "café"}}
    framed = lsp.encode(message)
    assert framed.startswith(b"Content-Length: 62\r\n\r\n")
    assert len(framed.decode("utf-8")) == len("Content-Length: 62\r\n\r\n") + 61
    stream = io.BytesIO(framed + framed)
    assert lsp.read_message(stream) == message
    assert lsp.read_message(stream) == message
    assert lsp.read_message(stream) is None


def test_other_headers_are_skipped_and_case_does_not_matter() -> None:
    """A `Content-Type` header may come first."""
    body = b'{"id": 1}'
    stream = io.BytesIO(b"Content-Type: x\r\ncontent-length: 9\r\n\r\n" + body)
    assert lsp.read_message(stream) == {"id": 1}


def test_a_header_without_a_length_is_an_error() -> None:
    """A message cannot be read without its length."""
    with pytest.raises(ValueError, match="Content-Length"):
        lsp.read_message(io.BytesIO(b"Content-Type: x\r\n\r\n{}"))


def test_a_cut_message_ends_the_stream() -> None:
    """A body shorter than its header says is the end of the stream."""
    assert lsp.read_message(io.BytesIO(b"Content-Length: 9\r\n\r\n{}")) is None


def test_columns_count_utf16_units() -> None:
    """A character outside the Basic Multilingual Plane takes two columns."""
    line = "a\U0001d4b3b"
    assert lsp.width(line) == 4
    assert [lsp.index(line, column) for column in range(6)] == [0, 1, 2, 2, 3, 3]


class _Sink(io.BytesIO):
    # A stream that keeps what was written after it is closed.
    @override
    def close(self) -> None:
        self.flush()


class _Gone(io.BytesIO):
    # A stream whose reader has gone.
    @override
    def write(self, data: object, /) -> int:
        raise BrokenPipeError(str(data))


def test_an_outbox_writes_in_order_then_closes() -> None:
    """Messages arrive in the order they were sent."""
    sink = _Sink()
    outbox = lsp.Outbox(sink)
    for number in range(3):
        outbox.send({"id": number})
    outbox.close()
    sink.seek(0)
    assert [lsp.read_message(sink) for _ in range(3)] == [{"id": n} for n in range(3)]


def test_an_outbox_stops_quietly_when_its_reader_has_gone() -> None:
    """A peer that has gone ends the writing, and closing still returns."""
    outbox = lsp.Outbox(_Gone())
    outbox.send({"id": 1})
    outbox.send({"id": 2})
    outbox.close()

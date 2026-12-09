# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Messages of the Language Server Protocol, framed on byte streams.

The protocol sends JSON-RPC messages, each after a `Content-Length` header.
The grammar gate and the Harper proxy both speak it to `harper-ls`.

`harper-ls` can stop reading its input while its handlers wait for the
client to answer its requests, such as `workspace/configuration`. A peer that
wrote to it from the thread that reads its answers could then block on a full
pipe and never answer, so every writer here is an `Outbox`, whose own thread
does the writing.
"""

import contextlib
import json
import queue
import threading
from typing import IO, Any

type Message = dict[str, Any]
"""A JSON-RPC message, as `json` reads it."""

_HEADER = b"Content-Length:"


def width(text: str) -> int:
    """Count the columns that a text takes, as the protocol counts them.

    Args:
        text: Text on one line.

    Returns:
        Its length in UTF-16 code units, the protocol's default unit.
    """
    return len(text.encode("utf-16-le")) // 2


def index(line: str, column: int) -> int:
    """Find the character at a column of a line.

    Args:
        line: One line of text.
        column: A 0-based column, in UTF-16 code units.

    Returns:
        The index into `line` of the character that starts at `column`, or
        its length if the column lies past its end.
    """
    units = 0
    for position, char in enumerate(line):
        if units >= column:
            return position
        units += 2 if ord(char) > 0xFFFF else 1
    return len(line)


def encode(message: Message) -> bytes:
    """Frame one message for the wire.

    Args:
        message: The JSON-RPC message.

    Returns:
        Its header and its UTF-8 JSON body.
    """
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    return b"Content-Length: %d\r\n\r\n%b" % (len(body), body)


def read_message(stream: IO[bytes]) -> Message | None:
    """Read the next message from a stream.

    Args:
        stream: The binary stream the peer writes to.

    Returns:
        The message, or `None` when the stream ends.

    Raises:
        ValueError: If the header names no length.
    """
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in {b"\r\n", b"\n"}:
            break
        if line[: len(_HEADER)].lower() == _HEADER.lower():
            length = int(line[len(_HEADER) :])
    if length is None:
        msg = "a message header names no Content-Length"
        raise ValueError(msg)
    body = stream.read(length)
    if len(body) < length:
        return None
    return json.loads(body)


class Outbox:
    """Writes messages to a stream from a thread of its own, in order."""

    def __init__(self, stream: IO[bytes]) -> None:
        """Start the writer thread.

        Args:
            stream: The binary stream the peer reads from.
        """
        self._stream = stream
        self._queue: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._write, daemon=True)
        self._thread.start()

    def send(self, message: Message) -> None:
        """Queue one message, without waiting for it to be written.

        Args:
            message: The JSON-RPC message.
        """
        self._queue.put(encode(message))

    def close(self, timeout: float | None = None) -> None:
        """Write what is queued, then close the stream.

        Args:
            timeout: The seconds to wait for the writing to finish, or `None`
                to wait for as long as it takes. A peer that has stopped
                reading may never let it finish.
        """
        self._queue.put(None)
        self._thread.join(timeout)

    def _write(self) -> None:
        while (data := self._queue.get()) is not None:
            try:
                self._stream.write(data)
                self._stream.flush()
            except (BrokenPipeError, ValueError):
                # The peer has gone, so nothing more can reach it.
                break
        with contextlib.suppress(BrokenPipeError, ValueError):
            self._stream.close()

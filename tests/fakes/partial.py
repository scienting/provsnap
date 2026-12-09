# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A download sink that holds the partial file in memory (ADR 0008).

The store keeps the bytes of a download in progress in a partial file, and
promotes that file into the store only once the download has returned
(ADR 0037). `InMemoryPartial` holds the same bytes in memory, with the head
that it was last started over with, so that a test can read what a download
wrote and start a download from the bytes that an earlier call left.

It keeps a log of every call the download made, in order, so that a test can
check that the head came before the first body byte and that a resume read
the partial back first. `promote` stands for the store's promotion: a test
calls it only with what a download returned, and it checks that the result
describes the bytes held, as the store does before it keeps a file.
"""

import hashlib
import threading
from collections.abc import Iterator
from dataclasses import dataclass

from provsnap._net.download import Downloaded, FileHead


@dataclass(frozen=True, slots=True)
class StartedOver:
    """A call of `start_over`.

    Attributes:
        head: The head it was given.
        dropped: How many bytes the sink held, which it dropped.
    """

    head: FileHead
    dropped: int


@dataclass(frozen=True, slots=True)
class Appended:
    """A call of `append`.

    Attributes:
        size: How many bytes it added.
    """

    size: int


@dataclass(frozen=True, slots=True)
class ReadBack:
    """A call of `read_back`.

    Attributes:
        size: How many bytes the sink held, which it handed back.
    """

    size: int


type SinkCall = StartedOver | Appended | ReadBack
"""One call that a download made of the sink."""


class InMemoryPartial:
    """A `DownloadSink` whose bytes are held in memory.

    Safe to use from several threads, as when a download calls it from worker
    threads and a test reads it from the event loop.
    """

    def __init__(
        self, data: bytes = b"", *, head: FileHead | None = None, piece: int = 1000
    ) -> None:
        """Start with bytes that an earlier call may have left.

        Args:
            data: The bytes held to begin with.
            head: The head that the earlier call started the sink over with,
                or `None`.
            piece: The size of the pieces that `read_back` hands back.
        """
        self._guard = threading.Lock()
        self._data = bytearray(data)
        self._head = head
        self._piece = piece
        self._calls: list[SinkCall] = []
        self._promoted: bytes | None = None

    def held(self) -> int:
        """Say how many bytes the sink holds.

        Returns:
            The count.
        """
        with self._guard:
            return len(self._data)

    def read_back(self) -> Iterator[bytes]:
        """Hand back the bytes held, in pieces.

        Returns:
            The pieces, in order.
        """
        with self._guard:
            data = bytes(self._data)
            self._calls.append(ReadBack(len(data)))
        return iter(
            [
                data[start : start + self._piece]
                for start in range(0, len(data), self._piece)
            ]
        )

    def append(self, data: bytes) -> None:
        """Add bytes after those held.

        Args:
            data: The bytes.
        """
        with self._guard:
            self._data += data
            self._calls.append(Appended(len(data)))

    def start_over(self, head: FileHead) -> None:
        """Drop the bytes held, and keep the head of the answer that follows.

        Args:
            head: The head.
        """
        with self._guard:
            self._calls.append(StartedOver(head, len(self._data)))
            self._data.clear()
            self._head = head

    @property
    def data(self) -> bytes:
        """The bytes held."""
        with self._guard:
            return bytes(self._data)

    @property
    def head(self) -> FileHead | None:
        """The head that the sink was last started over with, or `None`."""
        with self._guard:
            return self._head

    @property
    def calls(self) -> tuple[SinkCall, ...]:
        """Every call that a download made of the sink, in order."""
        with self._guard:
            return tuple(self._calls)

    @property
    def promoted(self) -> bytes | None:
        """The bytes that `promote` kept, or `None` if it was never called."""
        with self._guard:
            return self._promoted

    def promote(self, result: Downloaded) -> bytes:
        """Keep the bytes held as a whole file, as the store does.

        Args:
            result: What a download into this sink returned.

        Returns:
            The bytes kept.

        Raises:
            AssertionError: If the sink was promoted already, or the result's
                size or digest does not describe the bytes held.
        """
        with self._guard:
            data = bytes(self._data)
            if self._promoted is not None:
                msg = "the partial was promoted already"
                raise AssertionError(msg)
            digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
            if (result.size, result.raw_sha256) != (len(data), digest):
                msg = (
                    f"the download returned {result!r} for a partial of {len(data)}"
                    f" bytes whose digest is {digest}"
                )
                raise AssertionError(msg)
            self._promoted = data
            return data

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An adapter's context in memory, for the tests of `provsnap.sources`.

`FakeContext` answers each URL from a mapping of the bytes it serves, keeps
each body it reads as a blob under its `raw_sha256`, and logs each read, as
the `AdapterContext` port asks. It sends nothing anywhere, and has no
transport or clock to hand out: an adapter of these tests uses neither.
`shipped_answers` maps each URL of the fixture's origin to the bytes of the
data file that the engine's server would answer it with.
"""

from collections.abc import AsyncGenerator, Mapping
from importlib.resources import files

from provsnap._core.artifacts import content_sha256, raw_sha256
from provsnap._core.errors import ProvsnapError
from provsnap._ports import Clock, Transport
from provsnap.sources import ContentEncoding, PlannedRequest, Retrieved
from provsnap.sources.fixture.adapter import ORIGIN

DATA = files("provsnap.sources.fixture").joinpath("data")
"""The fixture's data directory, as the package ships it."""


def shipped_answers() -> dict[str, bytes]:
    """Map each URL of the fixture's origin to the shipped file it names.

    Returns:
        The bytes of each data file, the README aside, by its URL.
    """
    return {
        f"{ORIGIN}/{entry.name}": entry.read_bytes()
        for entry in DATA.iterdir()
        if entry.name != "README.md"
    }


class FakeContext:
    """An adapter's context that answers from memory, as the port asks."""

    def __init__(
        self, answers: Mapping[str, bytes | ProvsnapError], *, chunk: int = 64
    ) -> None:
        """Serve the given answers.

        Args:
            answers: The bytes that each URL answers with, or the error that
                a read of it raises.
            chunk: The size of the chunks in which `read_blob` reads a blob.
        """
        self._answers = dict(answers)
        self._chunk = chunk
        self.blobs: dict[str, bytes] = {}
        self.reads: list[PlannedRequest | str] = []
        self.produced: list[Retrieved] = []

    @property
    def transport(self) -> Transport:
        """No transport: an adapter reads through `read_api` and `download`."""
        msg = "the adapter asked for the transport"
        raise AssertionError(msg)

    @property
    def clock(self) -> Clock:
        """No clock: no adapter of these tests reads the time."""
        msg = "the adapter asked for the clock"
        raise AssertionError(msg)

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a stored blob in chunks.

        Args:
            raw_sha256: The blob's digest.

        Yields:
            The blob's bytes, in chunks of the context's size.
        """
        data = self.blobs[raw_sha256]
        for start in range(0, len(data), self._chunk):
            yield data[start : start + self._chunk]

    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        """Read a URL whole, keep its body, and hand it back.

        Args:
            request: A planned request, or the URL of a read outside the plan.
            body: Optional POST request body bytes.
            content_type: Optional Content-Type header value.

        Returns:
            The retrieved response, with its body.
        """
        _ = (body, content_type)
        self.reads.append(request)
        if isinstance(request, PlannedRequest):
            return self._retrieved(request, request.url, keep_body=True)
        return self._retrieved(None, request, keep_body=True)

    async def download(self, request: PlannedRequest) -> Retrieved:
        """Download a planned file, and keep it as a blob.

        Args:
            request: The planned request.

        Returns:
            The retrieved file, without its body.
        """
        self.reads.append(request)
        return self._retrieved(request, request.url, keep_body=False)

    def _retrieved(
        self, request: PlannedRequest | None, url: str, *, keep_body: bool
    ) -> Retrieved:
        answer = self._answers.get(url)
        if answer is None:
            msg = f"the fake context serves no answer for {url}"
            raise AssertionError(msg)
        if isinstance(answer, ProvsnapError):
            raise answer
        raw = raw_sha256([answer])
        self.blobs[raw] = answer
        retrieved = Retrieved(
            request=request,
            shown_url=url,
            raw_sha256=raw,
            content_sha256=content_sha256([answer]),
            size=len(answer),
            content_encoding=ContentEncoding.IDENTITY,
            body=answer if keep_body else None,
        )
        self.produced.append(retrieved)
        return retrieved

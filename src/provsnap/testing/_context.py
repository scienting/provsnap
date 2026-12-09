# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fake context in which the contract suite runs an adapter.

`FakeContext` implements the `AdapterContext` port of `provsnap._ports` in
memory: it answers each URL from bytes that its caller gives, keeps each body
that it reads as a blob under its `raw_sha256`, and opens no file, socket, or
process. It refuses, before it answers, every URL that does not start with one
of the adapter's declared hosts and `/`, and keeps a violation for each
refusal (ADR 0031, ADR 0084). It also remembers each `Retrieved` that it made,
so that the suite can tell one that the adapter made itself by identity.
"""

from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Self

import anyio.lowlevel

from provsnap._core import artifacts
from provsnap._core.adapters import is_host
from provsnap._core.errors import InternalError, UpstreamError, UsageError
from provsnap._core.schema import Schema
from provsnap._core.urls import (
    ParsedUrl,
    UrlOrigin,
    origin_from_text,
    parse_https_url,
    redact_url,
)
from provsnap._ports import (
    Clock,
    ContentEncoding,
    Headers,
    PlannedRequest,
    Request,
    Response,
    ResponseClass,
    Retrieved,
    Transport,
)

__all__ = ["CHUNK_SIZE", "START", "FakeContext"]

CHUNK_SIZE = 64 * 1024
"""The most bytes of one chunk of a blob or a body that the fake context hands
out."""

START = datetime(2026, 1, 1, tzinfo=UTC)
"""The wall-clock time at which the fake clock starts, fixed so that no run of
the suite reads a real clock."""

_OK = 200
_NOT_FOUND = 404


type AnswerKey = str | tuple[str, bytes]
"""A key in a fake context's answers: a URL for GET, or `(url, body)` for POST."""

type AnswerMap = (
    Mapping[str, bytes] | Mapping[tuple[str, bytes], bytes] | Mapping[AnswerKey, bytes]
)
"""A mapping of URLs and/or `(url, body)` pairs to response bytes."""


def _valid_answer_key(key: object) -> bool:
    return type(key) is str or (
        type(key) is tuple
        and len(key) == 2  # noqa: PLR2004 - `(url, body)`
        and type(key[0]) is str
        and type(key[1]) is bytes
    )


SqlRunner = Callable[
    [bytes, Sequence[tuple[str, str, Schema]]], dict[str, list[dict[str, object]]]
]


class FakeContext:
    """An adapter's context held in memory, with a bound transport, blobs, and a clock.

    It parses and canonicalizes each URL through `provsnap._core.urls`, the
    same rules that the network edge and the engine enforce (ADR 0032,
    ADR 0092). It answers a request with the bytes that `answers` gives for
    its canonical URL text. A URL that breaks the URL rules or names an origin
    outside the adapter's declared hosts is refused before anything is
    answered, with an `InternalError`, as the engine's context refuses it. The
    refusal is kept as a violation, even when the adapter catches the error. A
    valid URL of a declared origin that `answers` lacks gets the answer of a
    host that has no such file: an `UpstreamError` with the status 404 from
    `read_api` and `download`, and a response with that status from the
    transport.

    `read_api` and `download` store each body as a blob, and `read_blob`
    hands a blob back in chunks of at most `CHUNK_SIZE` bytes. Each body is
    served as is, with the content encoding `identity`; the URL that a
    `Retrieved` shows is redacted with `provsnap._core.urls.redact_url`, so
    that it shows no query value. The fake does not check a download against
    its declared size. The clock starts at `START` and moves only when the
    adapter waits on it.
    """

    def __init__(
        self,
        *,
        hosts: Iterable[str],
        answers: AnswerMap,
        sql_runner: SqlRunner | None = None,
    ) -> None:
        """Make the context.

        Args:
            hosts: The adapter's declared hosts, each `https://<host>` or
                `https://<host>:<port>`.
            answers: The bytes that answer each URL (a string) or read-only
                POST request (a `(url, body)` pair), matched by canonical URL
                text.
            sql_runner: Optional callback executing ChEMBL queries over an
                in-memory SQLite archive blob.

        Raises:
            UsageError: If a host is not of a host's form, or `answers` does
                not map strings or `(url, body)` pairs to `bytes`.
        """
        declared = tuple(hosts)
        if not all(is_host(host) for host in declared):
            msg = (
                "a fake context's hosts are each https://<host> or"
                " https://<host>:<port>"
            )
            raise UsageError(msg)
        if not isinstance(answers, Mapping) or not all(
            _valid_answer_key(key) and type(body) is bytes
            for key, body in answers.items()
        ):
            msg = "a fake context's answers map each URL, a string, to its bytes"
            raise UsageError(msg)
        origins: list[UrlOrigin] = []
        for host in declared:
            origin = origin_from_text(host)
            if origin is None:  # pragma: no cover - `is_host` already checked it
                msg = (
                    "a fake context's hosts are each https://<host> or"
                    " https://<host>:<port>"
                )
                raise UsageError(msg)
            origins.append(origin)
        self._origins = frozenset(origins)
        canonical_answers: dict[AnswerKey, bytes] = {}
        for key, body in answers.items():
            if isinstance(key, str):
                parsed = parse_https_url(key)
                if isinstance(parsed, ParsedUrl):
                    canonical_answers[parsed.text] = body
            else:
                url, req_body = key
                parsed = parse_https_url(url)
                if isinstance(parsed, ParsedUrl):
                    canonical_answers[(parsed.text, req_body)] = body
        self._answers: Mapping[AnswerKey, bytes] = MappingProxyType(canonical_answers)
        self._blobs: dict[str, bytes] = {}
        # Each artifact made, by its `id`; holding it keeps the `id` unique.
        self._made: dict[int, Retrieved] = {}
        self._violations: list[str] = []
        self._transport = _FakeTransport(self._admit, self._answers)
        self._clock = _FakeClock()
        self._sql_runner = sql_runner

    @property
    def transport(self) -> Transport:
        """The transport, bound to the declared hosts."""
        return self._transport

    @property
    def clock(self) -> Clock:
        """The fake clock, which starts at `START`."""
        return self._clock

    @property
    def violations(self) -> tuple[str, ...]:
        """One violation for each URL refused so far, in order."""
        return tuple(self._violations)

    def produced(self, retrieved: object) -> bool:
        """Say whether this context made a retrieved artifact.

        Args:
            retrieved: Anything, such as an item that `fetch` returned.

        Returns:
            Whether it is, by identity, a `Retrieved` that `read_api` or
            `download` of this context returned; an equal copy is not.
        """
        return self._made.get(id(retrieved)) is retrieved

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a stored blob's bytes in chunks.

        Args:
            raw_sha256: The digest of the blob's bytes as served, as a
                `Retrieved` of this context gives it.

        Yields:
            The blob's bytes, in order, in chunks of at most `CHUNK_SIZE`
            bytes; no chunk for an empty blob.

        Raises:
            InternalError: If the context stored no blob under the digest.
        """
        data = self._blobs.get(raw_sha256)
        if data is None:
            msg = "the fake context holds no blob under that digest"
            raise InternalError(msg)
        for start in range(0, len(data), CHUNK_SIZE):
            await anyio.lowlevel.checkpoint()
            yield data[start : start + CHUNK_SIZE]

    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        """Read one API response whole, store its body, and hand it back.

        Args:
            request: A planned request whose response class is `api`, or the
                URL of a read outside the plan.
            body: Optional request body bytes for a read-only POST outside the
                plan; must be `None` when `request` is a `PlannedRequest`.
            content_type: Optional `Content-Type` header sent with `body`; must
                be `None` when `body` is `None`.

        Returns:
            The retrieved response, with its body, and the planned request
            when one was given.

        Raises:
            InternalError: If `request` is neither a planned request of the
                class `api` nor a string, its URL is outside the declared
                hosts, or `body`/`content_type` break their rules.
            UpstreamError: If the URL (or `(url, body)` pair) has no answer,
                with the status 404.
            InvalidGzipError: If the body starts as gzip and is not.
        """
        if type(request) is PlannedRequest:
            if request.response_class is not ResponseClass.API:
                msg = "read_api reads a planned request whose response class is api"
                raise InternalError(msg)
            if body is not None or content_type is not None:
                msg = (
                    "read_api takes body and content_type only with a URL, not a"
                    " PlannedRequest"
                )
                raise InternalError(msg)
            url, planned, req_body = request.url, request, request.body
        elif type(request) is str:
            if body is not None and type(body) is not bytes:
                msg = "read_api body must be bytes or None"
                raise InternalError(msg)
            if content_type is not None and (
                body is None or type(content_type) is not str or not content_type
            ):
                msg = "read_api content_type is a non-empty string given with a body"
                raise InternalError(msg)
            url, planned, req_body = request, None, body
        else:
            msg = "read_api reads a planned request or a URL"
            raise InternalError(msg)
        await anyio.lowlevel.checkpoint()
        parsed = self._admit(url, "read_api")
        return self._store(planned, parsed, self._answer(parsed.text, req_body))

    async def download(self, request: PlannedRequest) -> Retrieved:
        """Download one file, store it, and hand back its blob.

        Args:
            request: A planned request whose response class is `file`.

        Returns:
            The retrieved file, without a body: `read_blob` reads it.

        Raises:
            InternalError: If `request` is not a planned request of the class
                `file`, or its URL breaks the URL rules or is outside the
                declared hosts.
            UpstreamError: If the URL has no answer, with the status 404.
            InvalidGzipError: If the file starts as gzip and is not.
        """
        if (
            type(request) is not PlannedRequest
            or request.response_class is not ResponseClass.FILE
        ):
            msg = "download takes a planned request whose response class is file"
            raise InternalError(msg)
        await anyio.lowlevel.checkpoint()
        parsed = self._admit(request.url, "download")
        return self._store(request, parsed, self._answer(parsed.text))

    async def query_sqlite(
        self,
        retrieved: Retrieved,
        queries: Sequence[tuple[str, str, Schema]],
    ) -> dict[str, list[dict[str, object]]]:
        """Run queries against an in-memory SQLite archive blob via `sql_runner`."""
        await anyio.lowlevel.checkpoint()
        if self._sql_runner is None:
            msg = "FakeContext has no sql_runner configured for query_sqlite"
            raise InternalError(msg)
        data = self._blobs.get(retrieved.raw_sha256)
        if data is None:
            msg = "FakeContext holds no blob for the retrieved SQLite artifact"
            raise InternalError(msg)
        return self._sql_runner(data, queries)

    def _admit(self, url: str, channel: str) -> ParsedUrl:
        # The refusal of ADR 0031 and ADR 0032: parse through the shared core
        # URL rules and require the canonical origin to be one declared by the
        # adapter.
        parsed = parse_https_url(url)
        if not isinstance(parsed, ParsedUrl) or parsed.origin not in self._origins:
            self._violations.append(
                f"undeclared_host: {channel} was given a URL outside the adapter's"
                " declared hosts"
            )
            msg = "the fake context refuses a URL outside the adapter's declared hosts"
            raise InternalError(msg)
        return parsed

    def _answer(self, url: str, body: bytes | None = None) -> bytes:
        found: bytes | None = None
        if body is not None:
            found = self._answers.get((url, body))
        if found is None:
            found = self._answers.get(url)
        if found is None:
            msg = "the scenario answers no request to that URL"
            raise UpstreamError(msg, status=_NOT_FOUND)
        return found

    def _store(
        self, request: PlannedRequest | None, parsed: ParsedUrl, body: bytes
    ) -> Retrieved:
        # A file's body is read back through `read_blob`; an API response
        # carries it, as the engine's context hands it on.
        is_file = request is not None and request.response_class is ResponseClass.FILE
        content = artifacts.content_sha256([body])
        raw = artifacts.raw_sha256([body])
        self._blobs[raw] = body
        retrieved = Retrieved(
            request=request,
            shown_url=redact_url(parsed),
            raw_sha256=raw,
            content_sha256=content,
            size=len(body),
            content_encoding=ContentEncoding.IDENTITY,
            body=None if is_file else body,
        )
        self._made[id(retrieved)] = retrieved
        return retrieved


class _FakeTransport:
    """The fake context's transport: one answer for each URL, from memory."""

    def __init__(
        self, admit: Callable[[str, str], ParsedUrl], answers: Mapping[AnswerKey, bytes]
    ) -> None:
        self._admit = admit
        self._answers = answers

    @asynccontextmanager
    async def send(self, request: Request) -> AsyncGenerator[Response]:
        """Answer one request, as a transport bound to the declared hosts would.

        Args:
            request: The request, whose URL is canonicalized through
                `provsnap._core.urls`.

        Yields:
            The response: 200 with the answer's bytes, or 404 with none.

        Raises:
            InternalError: If the URL breaks the URL rules or is outside the
                declared hosts.
        """
        await anyio.lowlevel.checkpoint()
        parsed = self._admit(request.url, "the transport")
        body: bytes | None = None
        if request.body is not None:
            body = self._answers.get((parsed.text, request.body))
        if body is None:
            body = self._answers.get(parsed.text)
        status, data = (_NOT_FOUND, b"") if body is None else (_OK, body)
        yield Response(
            status=status,
            headers=Headers([("content-length", str(len(data)))]),
            content_encoding=ContentEncoding.IDENTITY,
            body=_Chunks(data),
            attempts_used=1,
            url=parsed.text,
        )


class _Chunks:
    """A response's body, handed out in chunks.

    An iterator, not an async generator, so that a body left unread needs no
    closing.
    """

    def __init__(self, data: bytes) -> None:
        self._chunks = [
            data[start : start + CHUNK_SIZE]
            for start in range(0, len(data), CHUNK_SIZE)
        ]

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        await anyio.lowlevel.checkpoint()
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


class _FakeClock:
    """A clock on virtual time, which moves only when someone waits."""

    def __init__(self) -> None:
        self._now = 0.0

    def monotonic(self) -> float:
        return self._now

    def wall(self) -> datetime:
        return START + timedelta(seconds=self._now)

    async def wait_until(self, when: float) -> None:
        await anyio.lowlevel.checkpoint()
        self._now = max(self._now, when)

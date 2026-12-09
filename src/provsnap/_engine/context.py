# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The context that an adapter works through, bound to its own hosts.

ADR 0031 gives an adapter a context, and the engine makes one for each
adapter of a run, over the run's one client and its one store.
`RunContext` implements `provsnap._ports.AdapterContext`:

- `transport` is the run's client, bound to the hosts that the adapter
  declares. A request for any other origin is refused with
  `net.url_not_allowed` before it reaches the client. Each request names
  the adapter's hosts as its origins, so the client refuses, before sending
  it, a redirect hop to any other host, another adapter's included, with
  `net.redirect_refused`, an upstream failure, since the provider chose it.
  So no adapter reaches another adapter's hosts through the client they
  share, even by a redirect (ADR 0032).
- `read_api` reads one API response whole, under the caps of its limit
  group's policy and with the policy's `api_deadline`, and stores its body
  as served, with `BlobStore.put_body`. A status other than 200 delivers no
  body to read, and is an upstream error, exit 6, that carries the status,
  as a download's is.
- `download` downloads one file into the store through the store's partial
  file, and revalidates a blob that the store holds for the request with
  the ETag that the file was served with (ADR 0077). The file's declared
  size caps it, and a file of unknown size is capped at the run's byte
  ceiling. Its deadline is `file_deadline` of its declared size.
- `read_blob` reads a stored blob, hashed on every read (ADR 0072), and
  `clock` is the run's clock.

So each response that an adapter reads through its context lands in the
store as a blob, and each read is recorded as a `Retrieval`, a row of the run's
retrieval manifest. Its kind is that of the phase that read it: every read
before the engine calls `begin_fetch`, as `resolve` and `plan` make them,
is a `planning` read, whether `read_api` took a URL or a planned request
and `download` too. A later read of a request that names an artifact is a
`pinned` one, and any other an `observed` one; only a pinned read records
its artifact's name. A promotion that healed a blob is recorded too, so
that the run can report it.

`origin_of` gives the canonical origin of a planned request, as the
network edge writes it, so that the core counts a plan's requests by host
against the declared ceilings (ADR 0062). `issued` says whether a retrieved
artifact is one that the context returned, so that no body escapes the
store. The context keeps each artifact that it returned until it is
dropped at the run's end, so that the check is by identity. A URL that the
context refuses holds a secret only in redacted form, in its error as
everywhere.
"""

from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final

from anyio import to_thread

from provsnap._core.adapters import (
    ContentEncoding,
    PlannedRequest,
    ResponseClass,
    Retrieved,
)
from provsnap._core.canonical import misuse
from provsnap._core.errors import InternalError, UpstreamError
from provsnap._core.schema import Schema
from provsnap._net.body import read_api as read_whole
from provsnap._net.download import download as download_file
from provsnap._net.errors import RedactedUrl
from provsnap._net.policy import GroupPolicy, PolicyTable
from provsnap._net.urls import (
    ParsedUrl,
    UrlOrigin,
    origin_from_text,
    parse_url,
    redact_url,
)
from provsnap._ports import (
    BlobRecord,
    BlobStore,
    Clock,
    Headers,
    Method,
    NotModified,
    Request,
    Response,
    Transport,
)
from provsnap._store.sandbox import extract_sqlite_archive, run_sandboxed_query

__all__ = [
    "FILE_DEADLINE",
    "FILE_DEADLINE_STEP",
    "UNKNOWN_SIZE_DEADLINE",
    "Retrieval",
    "RetrievalKind",
    "RunContext",
    "file_deadline",
]

FILE_DEADLINE: Final = 600.0
"""The seconds that a request for a file may take, before its size adds more."""

FILE_DEADLINE_STEP: Final = 256 * 1024
"""The declared bytes of a file that add one second to its deadline."""

UNKNOWN_SIZE_DEADLINE: Final = 3600.0
"""The seconds that a request for a file of unknown size may take."""

_OK = 200


def file_deadline(size: int | None) -> float:
    """Return the deadline of a request for a file, from its declared size.

    Args:
        size: The bytes that the file is declared to have, or `None` when its
            size is unknown.

    Returns:
        `FILE_DEADLINE` seconds and one more for each `FILE_DEADLINE_STEP`
        bytes declared, or `UNKNOWN_SIZE_DEADLINE` for an unknown size.

    Examples:
        >>> file_deadline(512 * 1024)
        602.0
        >>> file_deadline(None)
        3600.0
    """
    if size is None:
        return UNKNOWN_SIZE_DEADLINE
    return FILE_DEADLINE + size / FILE_DEADLINE_STEP


class RetrievalKind(StrEnum):
    """What a read of a run was, as the retrieval manifest records it."""

    PINNED = "pinned"
    """A read after planning, of a request for an artifact that the lock pins."""

    OBSERVED = "observed"
    """A read after planning, of a response that the lock does not pin."""

    PLANNING = "planning"
    """A read while planning, as `resolve` and `plan` make."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Retrieval:
    """One read of a run, whose body the store holds as a blob.

    Attributes:
        source: The source ID of the adapter that read it.
        kind: Whether it was a pinned, an observed, or a planning read.
        url: The URL in redacted form.
        raw_sha256: The digest of the blob's bytes as served.
        content_sha256: The digest of the blob's content.
        size: The blob's size in bytes.
        content_encoding: The content encoding that it was served with.
        artifact: The name of the pinned artifact, or `None` for any other
            kind of read.
        started_at: When the read began.
        finished_at: When its body was stored.
        healed: Whether storing it healed a blob that failed its check.
    """

    source: str
    kind: RetrievalKind
    url: RedactedUrl
    raw_sha256: str
    content_sha256: str
    size: int
    content_encoding: ContentEncoding
    artifact: str | None
    started_at: datetime
    finished_at: datetime
    healed: bool


class _BoundTransport:
    """The run's client, refusing every origin but an adapter's own."""

    def __init__(self, client: Transport, origins: frozenset[UrlOrigin]) -> None:
        self._client = client
        self._origins = origins

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        parse_url(request.url, self._origins)
        # The client holds the request and each of its hops to these origins:
        # the adapter's, or those of the adapter's own that the request names.
        origins = (
            self._origins
            if request.origins is None
            else request.origins & self._origins
        )
        async with self._client.send(replace(request, origins=origins)) as response:
            yield response


class RunContext:
    """One adapter's context for one run: `provsnap._ports.AdapterContext`."""

    def __init__(  # noqa: PLR0913 - the run's parts, each a keyword
        self,
        *,
        source: str,
        hosts: Iterable[str],
        client: Transport,
        policies: PolicyTable,
        blobs: BlobStore,
        clock: Clock,
        max_bytes: int,
    ) -> None:
        """Bind a context to an adapter's hosts.

        Args:
            source: The adapter's source ID.
            hosts: The hosts that the adapter declares, each the canonical
                text of an origin, as discovery checked them.
            client: The run's one client.
            policies: The policies that the client was built with, which give
                each origin's limit group.
            blobs: The run's blob store.
            clock: The run's clock.
            max_bytes: The most bytes that a file of unknown size may have:
                the byte ceiling of the adapter's run.

        Raises:
            InternalError: If a host is not the canonical text of an origin,
                or `max_bytes` is not a count of bytes.
        """
        origins = frozenset(_origin(host) for host in hosts)
        if type(max_bytes) is not int or max_bytes < 0:
            msg = "a context's byte ceiling is a whole number of bytes, zero or more"
            raise InternalError(msg)
        self._source = source
        self._origins = origins
        self._bound = _BoundTransport(client, origins)
        self._policies = policies
        self._blobs = blobs
        self._clock = clock
        self._max_bytes = max_bytes
        self._retrievals: list[Retrieval] = []
        self._fetching = False
        # Each artifact that the context returned, by identity, kept alive so
        # that no other object can take its `id`.
        self._issued: dict[int, Retrieved] = {}

    @property
    def transport(self) -> Transport:
        """The run's client, bound to the adapter's hosts."""
        return self._bound

    @property
    def clock(self) -> Clock:
        """The run's clock."""
        return self._clock

    @property
    def retrievals(self) -> tuple[Retrieval, ...]:
        """Each read that the context stored, in the order it finished."""
        return tuple(self._retrievals)

    def begin_fetch(self) -> None:
        """End the planning phase: each later read is a pinned or an observed one.

        Raises:
            InternalError: If the fetch has already begun.
        """
        if self._fetching:
            msg = "a context's fetch begins once"
            raise InternalError(msg)
        self._fetching = True

    def origin_of(self, request: PlannedRequest) -> str:
        """Return the canonical origin of a planned request, as a declared host.

        Args:
            request: The planned request.

        Returns:
            The origin's text, `https://<host>` or `https://<host>:<port>`, in
            the canonical form of the network edge.

        Raises:
            UrlNotAllowedError: If the URL breaks the URL rules or names an
                origin that the adapter does not declare.
        """
        if type(request) is not PlannedRequest:
            raise misuse(request, "a PlannedRequest")
        return str(self._parse(request.url).origin)

    def issued(self, retrieved: Retrieved) -> bool:
        """Say whether a retrieved artifact is one that this context returned.

        Args:
            retrieved: The retrieved artifact, as `fetch` handed it back.

        Returns:
            Whether it is the very object that `read_api` or `download`
            returned.
        """
        return self._issued.get(id(retrieved)) is retrieved

    def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a stored blob's bytes in chunks, hashed on every read (ADR 0072).

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            The chunks, as `BlobStore.read_blob` yields them.
        """
        return self._blobs.read_blob(raw_sha256)

    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        """Read one API response whole, store its body, and hand it back.

        When `request` carries a `body` (or `body` is given with a URL), it
        sends a read-only `POST` with `reads_only=True` and the optional
        `Content-Type` header (ADR 0093); otherwise it sends `GET`.

        Args:
            request: A planned request whose response class is `api`, or the
                URL of a read outside the plan.
            body: The request body bytes for a read-only `POST` outside the
                plan; must be `None` when `request` is a `PlannedRequest`.
            content_type: The `Content-Type` header value sent with `body`;
                must be `None` when `body` is `None`.

        Returns:
            The retrieved response, with its decoded body.

        Raises:
            InternalError: If the request is neither a planned `api` request
                nor a URL, or `body`/`content_type` break their rules.
            UrlNotAllowedError: If the URL breaks the URL rules or names an
                origin that the adapter does not declare; nothing is sent.
            RedirectRefusedError: If a redirect hop leads to a host that the
                adapter does not declare; the hop is not sent.
            UpstreamError: If the response's status is not 200; its `status`
                is that status, and nothing is stored.
            ProvsnapError: Each error of the network edge's API read and of
                the store's `put_body`.
        """
        planned, url, req_body, req_content_type = _api_request(
            request, body=body, content_type=content_type
        )
        parsed = self._parse(url)
        policy = self._policies.group_for(parsed.origin)
        shown = redact_url(parsed, policy.safe_params)
        started = self._clock.wall()
        if req_body is None:
            sent = Request(
                method=Method.GET,
                url=parsed.text,
                response_class=ResponseClass.API,
                deadline=policy.numbers.api_deadline,
            )
        else:
            headers = (
                Headers([("content-type", req_content_type)])
                if req_content_type is not None
                else Headers()
            )
            sent = Request(
                method=Method.POST,
                url=parsed.text,
                response_class=ResponseClass.API,
                reads_only=True,
                headers=headers,
                body=req_body,
                deadline=policy.numbers.api_deadline,
            )
        response_body = await read_whole(
            self._bound,
            sent,
            policy=policy,
        )
        if response_body.status != _OK:
            msg = (
                f'the API read of "{shown}" was answered with status'
                f" {response_body.status}, which it cannot use"
            )
            raise UpstreamError(msg, status=response_body.status)
        stored = await self._blobs.put_body(
            response_body.served, response_body.content_encoding
        )
        return self._record(
            planned,
            shown,
            stored.blob,
            encoding=response_body.content_encoding,
            body=response_body.decoded,
            started=started,
            healed=stored.healed,
        )

    async def download(self, request: PlannedRequest) -> Retrieved:
        """Download one file into the store, and hand back its blob.

        Args:
            request: A planned request whose response class is `file`.

        Returns:
            The retrieved file, without a body: its bytes are read with
            `read_blob`.

        Raises:
            InternalError: If the request is not a planned `file` request.
            UrlNotAllowedError: If the URL breaks the URL rules or names an
                origin that the adapter does not declare; nothing is sent.
            RedirectRefusedError: If a redirect hop leads to a host that the
                adapter does not declare; the hop is not sent.
            ProvsnapError: Each error of the network edge's download and of
                the store's side of it.
        """
        if type(request) is not PlannedRequest:
            raise misuse(request, "a PlannedRequest")
        if request.response_class is not ResponseClass.FILE:
            msg = (
                "download takes a file request, not one of class"
                f" {request.response_class}"
            )
            raise InternalError(msg)
        parsed = self._parse(request.url)
        policy = self._policies.group_for(parsed.origin)
        started = self._clock.wall()
        blob, encoding, healed = await self._download(parsed, policy, request)
        return self._record(
            request,
            redact_url(parsed, policy.safe_params),
            blob,
            encoding=encoding,
            body=None,
            started=started,
            healed=healed,
        )

    async def _download(
        self, url: ParsedUrl, policy: GroupPolicy, request: PlannedRequest
    ) -> tuple[BlobRecord, ContentEncoding, bool]:
        limit = self._max_bytes if request.size is None else request.size
        sent = Request(
            method=Method.GET,
            url=url.text,
            response_class=ResponseClass.FILE,
            deadline=file_deadline(request.size),
        )
        async with self._blobs.open_download(
            url, policy=policy, unpacked=request.unpacked
        ) as opened:
            answer = await download_file(
                self._bound,
                sent,
                policy=policy,
                sink=opened.sink,
                limit=limit,
                partial=opened.partial,
                revalidate=opened.etag,
            )
            if isinstance(answer, NotModified):
                # A request for a file asks for its bytes as served, in `identity`,
                # and a blob is revalidated only for the file download that
                # stored it.
                stored = await opened.take_stored(answer)
                return stored, ContentEncoding.IDENTITY, False
            promoted = await opened.promote(answer)
            return promoted.blob, answer.content_encoding, promoted.healed

    async def query_sqlite(
        self,
        retrieved: Retrieved,
        queries: Sequence[tuple[str, str, Schema]],
    ) -> dict[str, list[dict[str, object]]]:
        """Unpack a verified SQLite archive blob once and run sandboxed queries.

        Args:
            retrieved: The downloaded ChEMBL SQLite `.tar.gz` artifact.
            queries: Sequence of `(query_name, sql, schema)` tuples.

        Returns:
            Mapping from `query_name` to list of typed row dictionaries.
        """
        with TemporaryDirectory(prefix="provsnap-sqlite-") as tmp:
            tmp_dir = Path(tmp)
            archive_path = tmp_dir / "release.tar.gz"
            with archive_path.open("wb") as sink:
                async for chunk in self.read_blob(retrieved.raw_sha256):
                    sink.write(chunk)
            return await to_thread.run_sync(
                lambda: _run_archive_queries(archive_path, tmp_dir, queries)
            )

    def _parse(self, url: str) -> ParsedUrl:
        return parse_url(url, self._origins)

    def _record(  # noqa: PLR0913 - what one read came to, each a keyword after the first three
        self,
        request: PlannedRequest | None,
        shown: RedactedUrl,
        blob: BlobRecord,
        *,
        encoding: ContentEncoding,
        body: bytes | None,
        started: datetime,
        healed: bool,
    ) -> Retrieved:
        retrieved = Retrieved(
            request=request,
            shown_url=shown,
            raw_sha256=blob.raw_sha256,
            content_sha256=blob.content_sha256,
            size=blob.size,
            content_encoding=encoding,
            body=body,
        )
        self._issued[id(retrieved)] = retrieved
        kind = _kind(request) if self._fetching else RetrievalKind.PLANNING
        self._retrievals.append(
            Retrieval(
                source=self._source,
                kind=kind,
                url=shown,
                raw_sha256=blob.raw_sha256,
                content_sha256=blob.content_sha256,
                size=blob.size,
                content_encoding=encoding,
                artifact=(
                    request.artifact
                    if request is not None and kind is RetrievalKind.PINNED
                    else None
                ),
                started_at=started,
                finished_at=self._clock.wall(),
                healed=healed,
            )
        )
        return retrieved


def _run_archive_queries(
    archive_path: Path,
    tmp_dir: Path,
    queries: Sequence[tuple[str, str, Schema]],
) -> dict[str, list[dict[str, object]]]:
    db_path = extract_sqlite_archive(archive_path, tmp_dir)
    return {
        name: run_sandboxed_query(db_path, sql, schema) for name, sql, schema in queries
    }


def _origin(host: object) -> UrlOrigin:
    origin = origin_from_text(host) if type(host) is str else None
    if origin is None:
        msg = "a context's hosts are each the canonical text of an origin"
        raise InternalError(msg)
    return origin


def _api_request(
    request: object,
    *,
    body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[PlannedRequest | None, str, bytes | None, str | None]:
    if type(request) is str:
        if body is not None and type(body) is not bytes:
            msg = "read_api body must be bytes or None"
            raise InternalError(msg)
        if content_type is not None:
            if body is None:
                msg = "read_api content_type is given only with a body"
                raise InternalError(msg)
            if type(content_type) is not str or not content_type:
                msg = "read_api content_type must be a non-empty string"
                raise InternalError(msg)
        return None, request, body, content_type
    if type(request) is not PlannedRequest:
        raise misuse(request, "a PlannedRequest or a URL")
    if request.response_class is not ResponseClass.API:
        msg = (
            f"read_api takes an api request, not one of class {request.response_class}"
        )
        raise InternalError(msg)
    if body is not None or content_type is not None:
        msg = (
            "read_api takes body and content_type only with a URL, not a PlannedRequest"
        )
        raise InternalError(msg)
    return request, request.url, request.body, request.content_type


def _kind(request: PlannedRequest | None) -> RetrievalKind:
    # The kind of a read in the fetch phase.
    if request is not None and request.artifact is not None:
        return RetrievalKind.PINNED
    return RetrievalKind.OBSERVED

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The in-process server of the files that the fixture adapter reads.

The fixture adapter reads files that ship with provsnap, and it reads them
as any adapter reads upstream: through its context, the run's one client,
and the store (ADR 0031). So its requests pass the URL rules, the ceilings,
the journal, revalidation, and the store like any other, and no adapter
touches the disk. Its one origin, `FIXTURE_ORIGIN`, lies under the
top-level name `.invalid`, which RFC 2606 reserves for names that are sure
to be invalid, and no request to it reaches the network: the routing
transport of `provsnap._engine.routing` sends each one here.

`FixtureServer` is a `Transport` that answers from the files under a data
root that its caller gives it: the package's own data in a run, and a tree
of a test's own in the tests.

- Like every transport, it refuses with `UrlNotAllowedError`, before it
  opens anything, a URL that breaks the URL rules or names another origin.
- It answers `GET` only; any other method gets 405, with `Allow: GET`.
- The URL's path gives a file under the root, its escapes decoded, and the
  query is ignored, as a server of static files ignores it. The file is
  opened by the walk of `provsnap._engine.inputs`, which follows no link at
  any part. The walk refuses a path that could leave the root, with `..` as
  a part, as it refuses a FIFO, a device, or a directory. In a run the
  server serves provsnap's own data alone, so such a refusal is a defect in
  what provsnap ships, raised as an `InternalError`, exit 1 (ADR 0013), and
  no status hides it.
- 200 with the file's bytes, its `Content-Length`, and a strong `ETag`, the
  SHA-256 of its bytes in hexadecimal, quoted.
- 304 with that `ETag` and no body when `If-None-Match` names it, so that a
  stored file is revalidated as on any host (ADR 0077).
- 404 for a path with no file, a path that runs through a file included.

Every answer is in the `identity` encoding, uses one attempt, and states
the request's URL in its canonical form. A file is read whole, at most the
cap of a file that a recipe names, in a worker thread that polls for
cancellation between chunks, and so is its digest (ADR 0009).
"""

import hashlib
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Final, Self
from urllib.parse import unquote

import anyio.lowlevel
from anyio import from_thread, to_thread

from provsnap._core.errors import InputFileRefusedError, InternalError
from provsnap._engine.inputs import CHUNK, read_tree_file
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import ContentEncoding, Headers, Method, Request, Response

__all__ = ["FIXTURE_HOST", "FIXTURE_ORIGIN", "FixtureServer"]

FIXTURE_ORIGIN: Final = UrlOrigin("fixtures.provsnap.invalid")
"""The fixture adapter's one origin."""

FIXTURE_HOST: Final = str(FIXTURE_ORIGIN)
"""The fixture adapter's one origin, as an adapter declares a host."""

_OK = 200
_NOT_MODIFIED = 304
_NOT_FOUND = 404
_NOT_ALLOWED = 405
# An entity tag of RFC 9110, weak or strong, as `If-None-Match` lists them.
_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')


class FixtureServer:
    """A `Transport` that answers `GET` from the files under a data root."""

    def __init__(self, root: Path) -> None:
        """Serve the files under a data root.

        Args:
            root: The data root, a directory, which is opened, following
                links, for each request.
        """
        self._root = root
        self._origins = frozenset({FIXTURE_ORIGIN})

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Answer one request from the data root.

        Args:
            request: The request.

        Returns:
            A context that yields the answer. Entering it raises
            `UrlNotAllowedError` for a URL that the URL rules refuse or whose
            origin is not `FIXTURE_ORIGIN`, and `InternalError` for a path
            that the walk refuses.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        url = parse_url(request.url, self._origins)
        if request.method is not Method.GET:
            yield _answer(url.text, _NOT_ALLOWED, (("Allow", "GET"),), b"")
            return
        # The path is canonical, so every escape in it is well formed; one that
        # is not UTF-8 decodes to the bytes it names, as a filename may hold.
        path = unquote(url.path.removeprefix("/"), errors="surrogateescape")
        try:
            data = await read_tree_file(self._root, path)
        except InputFileRefusedError as error:
            raise InternalError(str(error)) from error
        if data is None:
            yield _answer(url.text, _NOT_FOUND, (), b"")
            return
        etag = await to_thread.run_sync(lambda: _etag(data))
        if _names(request.headers.get("If-None-Match"), etag):
            yield _answer(url.text, _NOT_MODIFIED, (("ETag", etag),), None)
            return
        yield _answer(url.text, _OK, (("ETag", etag),), data)


def _answer(
    url: str, status: int, fields: Sequence[tuple[str, str]], data: bytes | None
) -> Response:
    # A body of `None` has no `Content-Length`, as a 304 has none.
    length = () if data is None else (("Content-Length", str(len(data))),)
    return Response(
        status=status,
        headers=Headers((*length, *fields)),
        content_encoding=ContentEncoding.IDENTITY,
        body=_Chunks(data or b""),
        attempts_used=1,
        url=url,
    )


def _etag(data: bytes) -> str:
    hasher = hashlib.sha256()
    view = memoryview(data)
    for start in range(0, len(view), CHUNK):
        from_thread.check_cancelled()
        hasher.update(view[start : start + CHUNK])
    return f'"{hasher.hexdigest()}"'


def _names(value: str | None, etag: str) -> bool:
    # `If-None-Match` compares entity tags weakly (RFC 9110), and `*` names
    # any current file. A request sets the field once at most.
    if value is None:
        return False
    if value.strip() == "*":
        return True
    return any(tag.removeprefix("W/") == etag for tag in _ENTITY_TAG.findall(value))


class _Chunks:
    """A body held in memory, handed on in chunks, each after a checkpoint."""

    def __init__(self, data: bytes) -> None:
        self._view = memoryview(data)
        self._at = 0

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        await anyio.lowlevel.checkpoint()
        if self._at >= len(self._view):
            raise StopAsyncIteration
        chunk = bytes(self._view[self._at : self._at + CHUNK])
        self._at += len(chunk)
        return chunk

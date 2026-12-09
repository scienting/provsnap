# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the fixture adapter's server, `provsnap._engine.fixture_server`.

Each test serves a data tree of its own, never the package's data. The
tests check each status that the server answers with, and each path that it
refuses: a link, a path that leaves the root, a directory, and a FIFO. In a
run the tree is provsnap's own data, so each refusal is an `InternalError`.
"""

import contextlib
import hashlib
import os
import threading
from pathlib import Path

import pytest
from exact_errors import raises_exactly

from provsnap._core.errors import InternalError
from provsnap._engine.fixture_server import FIXTURE_HOST, FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.inputs import CHUNK
from provsnap._net.errors import UrlNotAllowedError
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    Request,
    ResponseClass,
    Transport,
)

pytestmark = pytest.mark.anyio

CANARY = b"AWS_SECRET_ACCESS_KEY=canary-7f3a9c2e51d84b06\n"
"""A line of a secret, as a file outside the data root would hold it."""

DATA = b'{"releases": ["2026-01", "2026-02"]}\n'
WAIT = 5.0
"""The seconds that the test of a FIFO gives the server, before freeing its read."""


def _request(
    path: str, *, method: Method = Method.GET, headers: Headers | None = None
) -> Request:
    return Request(
        method=method,
        url=f"{FIXTURE_HOST}{path}",
        response_class=ResponseClass.FILE,
        headers=Headers() if headers is None else headers,
    )


def _etag(data: bytes) -> str:
    return f'"{hashlib.sha256(data).hexdigest()}"'


async def _exchange(
    transport: Transport, request: Request
) -> tuple[int, list[tuple[str, str]], bytes]:
    async with transport.send(request) as response:
        assert response.content_encoding is ContentEncoding.IDENTITY
        assert response.attempts_used == 1
        body = b"".join([chunk async for chunk in response.body])
        return response.status, list(response.headers), body


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A data tree of the test's own, with one file in a subdirectory."""
    tree = tmp_path / "data"
    (tree / "releases").mkdir(parents=True)
    (tree / "releases" / "listing.json").write_bytes(DATA)
    return tree


def test_the_origin_is_reserved_never_to_resolve() -> None:
    """RFC 2606 reserves `.invalid`, and the host is its canonical text."""
    assert FIXTURE_HOST == "https://fixtures.provsnap.invalid"
    assert str(FIXTURE_ORIGIN) == FIXTURE_HOST


async def test_a_file_is_served_with_its_length_and_strong_etag(root: Path) -> None:
    """200, the bytes, `Content-Length`, and the quoted SHA-256 as `ETag`."""
    served = await _exchange(FixtureServer(root), _request("/releases/listing.json"))
    assert served == (
        200,
        [("Content-Length", str(len(DATA))), ("ETag", _etag(DATA))],
        DATA,
    )


async def test_the_response_states_the_canonical_url(root: Path) -> None:
    """The host's case is folded, and the query is ignored, as a static server does."""
    request = Request(
        method=Method.GET,
        url="https://FIXTURES.provsnap.invalid/releases/listing.json?as_of=x",
        response_class=ResponseClass.FILE,
    )
    async with FixtureServer(root).send(request) as response:
        assert response.status == 200
        assert response.url == f"{FIXTURE_HOST}/releases/listing.json?as_of=x"


async def test_a_large_file_is_served_in_chunks(root: Path) -> None:
    """The body is read whole and handed on in chunks of at most `CHUNK`."""
    data = os.urandom(CHUNK * 2 + 1)
    (root / "big.bin").write_bytes(data)
    async with FixtureServer(root).send(_request("/big.bin")) as response:
        chunks = [chunk async for chunk in response.body]
    assert [len(chunk) for chunk in chunks] == [CHUNK, CHUNK, 1]
    assert b"".join(chunks) == data


async def test_an_escaped_path_names_its_file(root: Path) -> None:
    """Escapes are decoded, an escaped slash among them."""
    (root / "a b.json").write_bytes(DATA)
    (root / "\xe9.json").write_bytes(DATA)
    for path in ("/a%20b.json", "/%C3%A9.json", "/releases%2Flisting.json"):
        status, _, body = await _exchange(FixtureServer(root), _request(path))
        assert (status, body) == (200, DATA)


@pytest.mark.parametrize(
    "tags",
    ["{etag}", "W/{etag}", '"other", {etag}', '"other",W/{etag}', "*"],
    ids=["strong", "weak", "list", "weak-in-list", "any"],
)
async def test_a_named_etag_is_not_modified(root: Path, tags: str) -> None:
    """304 with the `ETag` and no body, compared weakly as `If-None-Match` is."""
    headers = Headers([("If-None-Match", tags.format(etag=_etag(DATA)))])
    served = await _exchange(
        FixtureServer(root), _request("/releases/listing.json", headers=headers)
    )
    assert served == (304, [("ETag", _etag(DATA))], b"")


async def test_another_etag_gets_the_file(root: Path) -> None:
    """A changed file is served whole."""
    headers = Headers([("If-None-Match", _etag(b"before"))])
    status, _, body = await _exchange(
        FixtureServer(root), _request("/releases/listing.json", headers=headers)
    )
    assert (status, body) == (200, DATA)


@pytest.mark.parametrize(
    "path",
    [
        "/absent.json",
        "/absent/listing.json",
        "/%ff",
        "/releases/listing.json/x",
        "/releases/listing.json/x/y.json",
    ],
)
async def test_a_path_with_no_file_is_not_found(root: Path, path: str) -> None:
    """404 with no body, whichever part is missing or is a file."""
    served = await _exchange(FixtureServer(root), _request(path))
    assert served == (404, [("Content-Length", "0")], b"")


@pytest.mark.parametrize("method", [Method.HEAD, Method.POST])
async def test_a_method_other_than_get_is_not_allowed(
    root: Path, method: Method
) -> None:
    """405, naming `GET` in `Allow`."""
    served = await _exchange(
        FixtureServer(root), _request("/releases/listing.json", method=method)
    )
    assert served == (405, [("Content-Length", "0"), ("Allow", "GET")], b"")


async def test_a_link_is_refused(tmp_path: Path, root: Path) -> None:
    """A link to a file outside the root is never followed, at any part."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(CANARY)
    (root / "secret.txt").symlink_to(outside / "secret.txt")
    (root / "linked").symlink_to(outside)
    with raises_exactly(
        InternalError,
        "the file 'secret.txt' of the data tree is refused: it is a link",
    ):
        await _exchange(FixtureServer(root), _request("/secret.txt"))
    with raises_exactly(
        InternalError,
        "the file 'linked/secret.txt' of the data tree is refused: its part"
        " 'linked' is a link",
    ):
        await _exchange(FixtureServer(root), _request("/linked/secret.txt"))


async def test_a_path_that_leaves_the_root_is_refused(
    tmp_path: Path, root: Path
) -> None:
    """Dot segments are removed from the URL, and an escaped `..` is refused."""
    (tmp_path / "secret.txt").write_bytes(CANARY)
    status, _, _ = await _exchange(FixtureServer(root), _request("/releases/../x"))
    assert status == 404
    with raises_exactly(
        InternalError,
        "the file 'releases/../../secret.txt' of the data tree is refused: it has"
        " .. as a part, which could leave its directory",
    ):
        await _exchange(
            FixtureServer(root), _request("/releases%2F..%2F..%2Fsecret.txt")
        )


@pytest.mark.parametrize(
    ("path", "reason"),
    [("/releases", "it is a directory"), ("/", "it ends in a directory")],
)
async def test_a_directory_is_refused(root: Path, path: str, reason: str) -> None:
    """No directory is listed."""
    shown = path.removeprefix("/")
    with raises_exactly(
        InternalError,
        f"the file {shown!r} of the data tree is refused: {reason}",
    ):
        await _exchange(FixtureServer(root), _request(path))


async def test_a_fifo_is_refused(root: Path) -> None:
    """Opening it never waits for a writer.

    A read that waited would block its worker thread, which no cancellation
    reaches. After `WAIT` seconds, opening the write end of the FIFO frees it, and
    the test fails rather than hangs.
    """
    fifo = root / "pipe"
    os.mkfifo(fifo)
    freed = threading.Event()

    def free() -> None:
        freed.set()
        # With no reader waiting, the open fails with `ENXIO`.
        with contextlib.suppress(OSError):
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    timer = threading.Timer(WAIT, free)
    timer.start()
    try:
        with raises_exactly(
            InternalError,
            "the file 'pipe' of the data tree is refused: it is a FIFO",
        ):
            await _exchange(FixtureServer(root), _request("/pipe"))
    finally:
        timer.cancel()
        timer.join()
    assert not freed.is_set(), "the read waited for a writer of the FIFO"


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "https://example.org/x?token=abc",
            (
                'the URL "https://example.org/x?token=REDACTED" is not allowed: its'
                " origin is not one that this client may reach"
            ),
        ),
        (
            "http://fixtures.provsnap.invalid/x",
            (
                'the URL "http://fixtures.provsnap.invalid/x" is not allowed: its'
                " scheme is not https"
            ),
        ),
    ],
)
async def test_another_url_is_not_allowed(root: Path, url: str, message: str) -> None:
    """Refused before the root is opened, with the URL redacted."""
    request = Request(method=Method.GET, url=url, response_class=ResponseClass.FILE)
    with raises_exactly(UrlNotAllowedError, message):
        await _exchange(FixtureServer(root / "absent"), request)

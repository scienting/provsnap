# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the routing transport, `provsnap._engine.routing`.

The fixture's origin goes to the fixture server, on a data tree of the
test's own, and every other origin of the run to the network's transport.
Here that is a recording transport of the test's own, which answers every
request with 204. An origin outside the run reaches neither.
"""

from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import override

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.errors import InternalError
from provsnap._engine.fixture_server import FIXTURE_HOST, FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.routing import RoutingTransport
from provsnap._net.errors import UrlNotAllowedError
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
    Transport,
)

pytestmark = pytest.mark.anyio

NETWORK = UrlOrigin("data.example.org")
OUTSIDE = UrlOrigin("outside.example.org")
DATA = b"served from the data tree\n"


class Network:
    """The network's transport, as a test sees it: it records and answers 204.

    It serves one origin, `NETWORK`, and states the URL in its canonical form,
    as every transport does.
    """

    def __init__(self) -> None:
        """Start with no request."""
        self.urls: list[str] = []

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Record the request and answer it.

        Args:
            request: The request.

        Returns:
            The exchange.
        """
        self.urls.append(request.url)
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        yield Response(
            status=204,
            headers=Headers(),
            content_encoding=ContentEncoding.IDENTITY,
            body=_empty(),
            attempts_used=1,
            url=parse_url(request.url, {NETWORK}).text,
        )


async def _empty() -> AsyncIterator[bytes]:
    for chunk in ():
        yield chunk


def _get(url: str) -> Request:
    return Request(method=Method.GET, url=url, response_class=ResponseClass.FILE)


async def _status(transport: Transport, url: str) -> tuple[int, bytes]:
    async with transport.send(_get(url)) as response:
        return response.status, b"".join([chunk async for chunk in response.body])


def _routing(
    root: Path, network: Network, local: Mapping[UrlOrigin, Transport] | None = None
) -> RoutingTransport:
    return RoutingTransport(
        network,
        local={FIXTURE_ORIGIN: FixtureServer(root)} if local is None else local,
        origins=(FIXTURE_ORIGIN, NETWORK),
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A data tree of the test's own."""
    (tmp_path / "file.txt").write_bytes(DATA)
    return tmp_path


async def test_the_fixture_origin_is_served_locally(root: Path) -> None:
    """The fixture server answers, and nothing reaches the network."""
    network = Network()
    routing = _routing(root, network)
    assert await _status(routing, f"{FIXTURE_HOST}/file.txt") == (200, DATA)
    assert await _status(routing, f"{FIXTURE_HOST}/absent.txt") == (404, b"")
    assert network.urls == []


async def test_every_other_origin_of_the_run_goes_to_the_network(root: Path) -> None:
    """In its canonical form or not, as the network's transport parses it again."""
    network = Network()
    routing = _routing(root, network)
    assert await _status(routing, f"{NETWORK}/file.txt") == (204, b"")
    assert await _status(routing, "https://DATA.example.org:443/x") == (204, b"")
    assert network.urls == [f"{NETWORK}/file.txt", "https://DATA.example.org:443/x"]


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            f"{OUTSIDE}/file.txt?token=secret",
            (
                f'the URL "{OUTSIDE}/file.txt?token=REDACTED" is not allowed: its'
                " origin is not one that this client may reach"
            ),
        ),
        (
            "http://fixtures.provsnap.invalid/file.txt",
            (
                'the URL "http://fixtures.provsnap.invalid/file.txt" is not allowed:'
                " its scheme is not https"
            ),
        ),
    ],
)
async def test_a_url_outside_the_run_reaches_neither(
    root: Path, url: str, message: str
) -> None:
    """Refused before either transport is chosen."""
    network = Network()
    recorded: list[str] = []

    class Local(FixtureServer):
        @override
        def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
            recorded.append(request.url)
            return super().send(request)

    routing = _routing(root, network, {FIXTURE_ORIGIN: Local(root)})
    with raises_exactly(UrlNotAllowedError, message):
        await _status(routing, url)
    assert (network.urls, recorded) == ([], [])


def test_a_local_origin_is_one_of_the_run() -> None:
    """The run's origins bound every route."""
    with raises_exactly(
        InternalError, "a routing transport serves locally only origins of its own"
    ):
        RoutingTransport(
            Network(),
            local={OUTSIDE: Network()},
            origins=(FIXTURE_ORIGIN, NETWORK),
        )
    with raises_exactly(InternalError, "a routing transport's origins are UrlOrigin"):
        RoutingTransport(
            Network(), local={}, origins=(FIXTURE_ORIGIN, untyped(FIXTURE_HOST))
        )

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The transport that sends each origin of a run to the transport that serves it.

A run has one polite client, whose sink is the run's journal, and the client
sends through one transport. Most origins are reached over the network, by
`provsnap._net.transport.HttpTransport`; the fixture adapter's origin is
served in the process by `provsnap._engine.fixture_server.FixtureServer`.
`RoutingTransport` joins them, so that one client, with its ceilings, its
journal, and its politeness, serves every adapter of a run. It sends a
request for an origin that it serves locally to that origin's transport,
and every other request to the network's.

Like every transport, it refuses with `UrlNotAllowedError`, before anything
is sent, a URL that breaks the URL rules or names an origin that it was not
built for, and the transport that it chose checks the request again.
"""

from collections.abc import AsyncGenerator, Collection, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from provsnap._core.errors import InternalError
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import Request, Response, Transport

__all__ = ["RoutingTransport"]


class RoutingTransport:
    """A `Transport` that sends some origins to transports of their own."""

    def __init__(
        self,
        remote: Transport,
        *,
        local: Mapping[UrlOrigin, Transport],
        origins: Collection[UrlOrigin],
    ) -> None:
        """Route the run's origins.

        Args:
            remote: The transport of every origin that `local` does not name,
                which reaches the network.
            local: The transport of each origin that is served in the process.
            origins: Every origin of the run, those of `local` included.

        Raises:
            InternalError: If an origin is not a `UrlOrigin`, or `local` names
                an origin outside `origins`.
        """
        bound = frozenset(origins)
        if any(type(origin) is not UrlOrigin for origin in bound):
            msg = "a routing transport's origins are UrlOrigin"
            raise InternalError(msg)
        if not set(local) <= bound:
            msg = "a routing transport serves locally only origins of its own"
            raise InternalError(msg)
        self._remote = remote
        self._local = dict(local)
        self._origins = bound

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send one request through the transport of its origin.

        Args:
            request: The request.

        Returns:
            The context of the chosen transport's exchange. Entering it raises
            `UrlNotAllowedError`, before anything is sent, for a URL that the
            URL rules refuse or whose origin is not one of the run's.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        origin = parse_url(request.url, self._origins).origin
        chosen = self._local.get(origin, self._remote)
        async with chosen.send(request) as response:
            yield response

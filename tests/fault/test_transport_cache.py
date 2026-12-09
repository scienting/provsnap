# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""What the HTTP library keeps of provsnap's URLs in its cache of parsed URLs.

From 2.17.0, `httpx2` keeps its 128 most recent parses of plain URL strings
for the whole process, with no call to empty the cache. The transport hands
the library URLs built from their parts, which never enter it, and a
proxy's URL the same way. Two kinds of string enter it whatever provsnap
does, and the threat model accepts both. One is the `Location` of a
redirect, which the library parses even though it follows nothing. The
other, for a `Location` that is empty or a fragment alone, is the request's
own URL joined to it. These
tests show each case through the cache's own counters, so they name the
library's private cache on purpose: a release that moves it fails them.
The declared floor, 2.16.2, has no such cache, which they show too.
"""

from typing import Protocol, cast

import anyio
import httpx2
import httpx2._urlparse
import pytest

from fault.harness import HANG_GUARD, StartServer
from fault.scenarios import (
    LOCALHOST,
    Origin,
    OriginUrl,
    Proxy,
    Reply,
    Route,
    Scenario,
    redirect,
)
from fault.server import Certificates, FaultServer
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin
from provsnap._ports import Method, Request, ResponseClass

CANARY = "canary-cache-7c05"
FLOOR = "2.16.2"
"""The declared floor of `httpx2`, which has no cache of parsed URLs."""


class _Counts(Protocol):
    """The counters that a cache of `functools.lru_cache` reports."""

    @property
    def hits(self) -> int:
        """Lookups that found their key."""
        ...

    @property
    def misses(self) -> int:
        """Lookups that did not."""
        ...


class _Cache(Protocol):
    """A function cached by `functools.lru_cache`, as the library's parser is."""

    def __call__(self, url: str, /) -> object:
        """Parse a URL, or return its cached parse."""
        ...

    def cache_info(self) -> _Counts:
        """Return the cache's counters."""
        ...


def _cache() -> _Cache | None:
    found = getattr(httpx2._urlparse, "_cached_urlparse", None)  # noqa: SLF001 - the cache is private, and the test names it on purpose
    return cast("_Cache | None", found)


def _is_cached(cache: _Cache, text: str) -> bool:
    # A lookup of a cached string is a hit, and of any other a miss.
    hits = cache.cache_info().hits
    cache(text)
    return cache.cache_info().hits == hits + 1


def _scenario(*routes: Route) -> Scenario:
    return Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=routes,
        proxies=(Proxy("proxy", credentials=("user", CANARY)),),
    )


def _main(server: FaultServer) -> UrlOrigin:
    return UrlOrigin(LOCALHOST, server.port("main"))


async def _fetch(transport: HttpTransport, url: str) -> int:
    request = Request(method=Method.GET, url=url, response_class=ResponseClass.FILE)
    with anyio.fail_after(HANG_GUARD):
        async with transport.send(request) as response:
            async for _ in response.body:
                pass
    return response.status


def _misses(cache: _Cache) -> int:
    return cache.cache_info().misses


def test_the_floor_of_the_library_has_no_cache_of_urls() -> None:
    """Only 2.17.0 and later cache parsed URLs; the lowest-version gate runs 2.16.2."""
    cache = _cache()
    assert (cache is None) is (httpx2.__version__ == FLOOR)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("location", "kept"),
    [
        (OriginUrl("other", f"/next?token={CANARY}"), "the location"),
        ("", "the request"),
        ("#part", "the request and the fragment"),
    ],
    ids=["absolute", "empty", "fragment-only"],
)
async def test_what_the_library_keeps_of_an_exchange(
    fault_server: StartServer,
    fault_certificates: Certificates,
    location: OriginUrl | str,
    kept: str,
) -> None:
    """A plain request adds nothing; a redirect adds what its `Location` names."""
    target = f"/x?api_key={CANARY}"
    server = fault_server(
        _scenario(
            Route("main", "GET", "/plain", (Reply(200),)),
            Route("main", "GET", target, (redirect(302, location),)),
        )
    )
    cache = _cache()
    if cache is None:
        assert httpx2.__version__ == FLOOR
        return
    main = _main(server)
    async with HttpTransport(
        [main], environ={}, ca_bundle=fault_certificates.authority
    ) as transport:
        misses = _misses(cache)
        assert await _fetch(transport, f"{main}/plain") == 200
        assert _misses(cache) == misses
        assert await _fetch(transport, f"{main}{target}") == 302
    expected: dict[str, str] = {
        "the location": server.url("other", f"/next?token={CANARY}"),
        "the request": f"{main}{target}",
        "the request and the fragment": f"{main}{target}#part",
    }
    assert _is_cached(cache, expected[kept])


@pytest.mark.anyio
async def test_the_environment_s_proxy_url_never_enters_the_cache(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Building a transport and sending through a proxy parse no new string.

    The proxy is in use, with credentials that hold the canary. Building the
    transport parses two strings, the client's empty base URL and the
    mount's pattern, and neither holds a secret. They are parsed first,
    since an earlier test may have left them in the cache or may not. So a
    proxy URL handed to the library as a string is the one parse that could
    be counted.
    """
    server = fault_server(_scenario(Route("main", "GET", "/plain", (Reply(200),))))
    cache = _cache()
    if cache is None:
        assert httpx2.__version__ == FLOOR
        return
    main = _main(server)
    cache("")
    cache(str(main))
    environ = {"HTTPS_PROXY": server.proxy_url("proxy", ("user", CANARY))}
    misses = _misses(cache)
    async with HttpTransport(
        [main], environ=environ, ca_bundle=fault_certificates.authority
    ) as transport:
        assert _misses(cache) == misses
        assert await _fetch(transport, f"{main}/plain") == 200
        assert _misses(cache) == misses
    assert transport.info.proxies[0].proxy_host == LOCALHOST
    assert [arrival.method for arrival in server.at("proxy")] == ["CONNECT"]

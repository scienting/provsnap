# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Fault tests of one exchange through the real transport, `provsnap._net.transport`.

Each test runs the transport against the fault server, on asyncio and on
trio, and reads what arrived at the server's end. They cover what the
contract suite leaves to this module. First come the identifying header on
every kind of request and the contact it carries, encodings that were not
asked for, a gzip body handed on as served, and cookies. Then come a stall
at each phase of an exchange, a trickle without end, a body whose
connection never closes, kept-alive connections, the second layer, and the
transport's own life.

A stall ends by a short timeout of the test's own policy, never by a
measured duration. The tests of the request hook that need no server call
it the way the library does, with a request that the library made.
"""

import contextlib
import gc
import re
from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path
from typing import override

import anyio
import anyio.lowlevel
import httpx2
import pytest
from exact_errors import raises_exactly, untyped

import provsnap
from fault.harness import HANG_GUARD, StartServer, eventually, origins_of
from fault.scenarios import (
    End,
    File,
    Framing,
    OnConnect,
    Origin,
    OriginUrl,
    Phase,
    Reply,
    Route,
    Scenario,
    Stall,
    Trickle,
    redirect,
    set_cookie,
    strong_etag,
)
from fault.server import Certificates, Closer, FaultServer
from provsnap._core.errors import InternalError
from provsnap._net import transport as transport_module
from provsnap._net.errors import (
    EncodingRefusedError,
    NetworkError,
    PhaseTimeoutError,
    SecondLayerRefusedError,
)
from provsnap._net.policy import (
    DEFAULT,
    DefaultPolicy,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    PolicyTable,
    Timeouts,
)
from provsnap._net.transport import DEFAULT_CONTACT, HttpTransport
from provsnap._net.urls import ParsedUrl, UrlOrigin, parse_url
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    Request,
    ResponseClass,
)

SHORT = Numbers(timeouts=Timeouts(connect=0.25, read=0.25, write=0.25, pool=0.25))
"""Numbers with short timeouts, for the tests in which a stall must end."""

CANARY = "canary-exchange-51c9"
QUERY = f"/x?api_key={CANARY}"
SHOWN = "/x?api_key=REDACTED"

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "provsnap"


def _identity(contact: str = DEFAULT_CONTACT) -> str:
    return (
        f"provsnap/{provsnap.__version__}"
        f" (+https://github.com/scienting/provsnap; {contact})"
    )


def _policies(
    origins: dict[str, UrlOrigin],
    *,
    api: Collection[str] = (),
    numbers: Numbers | None = None,
    connections: int = DEFAULT.connections,
) -> PolicyTable:
    chosen = numbers or Numbers()
    groups = ()
    if api:
        hosts = tuple(
            Host(host=origins[name].host, port=origins[name].port, kind=HostKind.API)
            for name in sorted(api)
        )
        groups = (
            GroupPolicy(
                name="exchange-api",
                hosts=hosts,
                rate=DEFAULT.rate,
                connections=connections,
                numbers=chosen,
            ),
        )
    default = DefaultPolicy(rate=DEFAULT.rate, connections=connections, numbers=chosen)
    return PolicyTable(groups=groups, default=default)


@asynccontextmanager
async def _opened(  # noqa: PLR0913 - the transport's settings, each a keyword
    server: FaultServer,
    certificates: Certificates,
    *,
    allowed: Collection[str] | None = None,
    api: Collection[str] = (),
    numbers: Numbers | None = None,
    connections: int = DEFAULT.connections,
    contact: str | None = None,
    kind: type[HttpTransport] = HttpTransport,
) -> AsyncGenerator[tuple[HttpTransport, dict[str, UrlOrigin]]]:
    origins = origins_of(server.ports)
    names = origins if allowed is None else allowed
    async with kind(
        [origins[name] for name in names],
        environ={},
        policies=_policies(origins, api=api, numbers=numbers, connections=connections),
        contact=contact,
        ca_bundle=certificates.authority,
    ) as transport:
        yield transport, origins


def _get(
    url: str,
    *,
    method: Method = Method.GET,
    response_class: ResponseClass = ResponseClass.FILE,
    headers: tuple[tuple[str, str], ...] = (),
    body: bytes | None = None,
) -> Request:
    return Request(
        method=method,
        url=url,
        response_class=response_class,
        reads_only=method is Method.POST,
        headers=Headers(headers),
        body=body,
    )


async def _read(transport: HttpTransport, request: Request) -> tuple[int, bytes]:
    with anyio.fail_after(HANG_GUARD):
        async with transport.send(request) as response:
            body = b"".join([piece async for piece in response.body])
    return response.status, body


def _one(*routes: Route) -> Scenario:
    return Scenario(origins=(Origin("main"), Origin("other")), routes=routes)


# The identifying header and the contact


@pytest.mark.anyio
async def test_every_kind_of_request_carries_exactly_its_headers(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A GET, a HEAD, a POST with no body, and a range request, each in full."""
    content = bytes(range(64))
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/a", (Reply(200, body=b"a"),)),
            Route("main", "HEAD", "/a", (Reply(200),)),
            Route("main", "POST", "/q", (Reply(200, body=b"{}"),)),
            Route("main", "GET", "/f", (File(content, etag=strong_etag("v")),)),
        ),
    )
    server = fault_server(scenario)
    contact = "lab@example.org"
    async with _opened(server, fault_certificates, api=("main",), contact=contact) as (
        transport,
        origins,
    ):
        url = str(origins["main"])
        await _read(transport, _get(f"{url}/a", response_class=ResponseClass.API))
        await _read(transport, _get(f"{url}/a", method=Method.HEAD))
        await _read(
            transport,
            _get(f"{url}/q", method=Method.POST, response_class=ResponseClass.API),
        )
        status, body = await _read(
            transport,
            _get(
                f"{url}/f",
                response_class=ResponseClass.API,
                headers=(("Range", "bytes=60-"),),
            ),
        )
    assert (status, body) == (206, content[60:])
    host = ("host", origins["main"].authority)
    agent = ("user-agent", _identity(contact))
    expected = [
        {host, agent, ("accept-encoding", "gzip")},
        {host, agent, ("accept-encoding", "identity")},
        {host, agent, ("accept-encoding", "gzip"), ("content-length", "0")},
        {host, agent, ("accept-encoding", "identity"), ("range", "bytes=60-")},
    ]
    assert [set(arrival.header_set()) for arrival in server.arrivals] == expected
    assert [len(arrival.headers) for arrival in server.arrivals] == [3, 3, 4, 4]


@pytest.mark.parametrize(
    ("contact", "default"),
    [(None, True), (DEFAULT_CONTACT, True), ("lab@example.org", False)],
)
def test_the_contact_and_whether_it_is_the_default_are_reported(
    contact: str | None, *, default: bool
) -> None:
    """The `opened` event's facts name the contact that the header carries."""
    transport = HttpTransport([], environ={}, contact=contact)
    assert transport.info.contact == (contact or DEFAULT_CONTACT)
    assert transport.info.default_contact is default
    assert transport.info.library == "httpx2"


@pytest.mark.parametrize(
    "contact",
    ["", "a(b", "a)b", "a;b", "a\\b", "a\nb", "a\tb", "café", "x" * 129],
    ids=[
        "empty",
        "open-paren",
        "close-paren",
        "semicolon",
        "backslash",
        "line-break",
        "tab",
        "not-ascii",
        "too-long",
    ],
)
def test_a_contact_outside_its_grammar_is_misuse(contact: str) -> None:
    """The contact goes into a header comment, so its grammar is checked first."""
    with raises_exactly(
        InternalError,
        "the contact must be 1 to 128 printable ASCII characters with no"
        " parenthesis, semicolon, or backslash",
    ):
        HttpTransport([], environ={}, contact=contact)


@pytest.mark.parametrize("contact", ["x" * 128, "Lab Team <lab@example.org>", "~"])
def test_a_contact_inside_its_grammar_is_carried(contact: str) -> None:
    """Spaces and angle brackets are printable ASCII, and 128 is the longest."""
    assert HttpTransport([], environ={}, contact=contact).info.contact == contact


def test_the_identifying_header_is_named_by_the_transport_alone() -> None:
    """No other module of provsnap names the header, so none can write it."""
    pattern = re.compile(r"user-agent", re.IGNORECASE)
    named = {
        path.relative_to(_SOURCE).as_posix()
        for path in _SOURCE.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    }
    assert named == {"_net/transport.py"}


# Encodings


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("headers", "response_class", "range_header"),
    [
        ((("Content-Encoding", "gzip"),), ResponseClass.API, True),
        ((("Content-Encoding", "gzip, gzip"),), ResponseClass.API, False),
        (
            (("Content-Encoding", "gzip"), ("Content-Encoding", "gzip")),
            ResponseClass.API,
            False,
        ),
        ((("Content-Encoding", "deflate"),), ResponseClass.API, False),
        ((("Content-Encoding", "x-gzip"),), ResponseClass.API, False),
        ((("Content-Encoding", "GZIP"),), ResponseClass.FILE, False),
    ],
    ids=[
        "gzip-on-a-range",
        "a-list",
        "two-headers",
        "deflate",
        "x-gzip",
        "gzip-on-a-file",
    ],
)
async def test_an_encoding_that_was_not_asked_for_hands_on_no_byte(
    fault_server: StartServer,
    fault_certificates: Certificates,
    headers: tuple[tuple[str, str], ...],
    response_class: ResponseClass,
    *,
    range_header: bool,
) -> None:
    """The refusal comes before the body, so not one byte reaches the caller."""
    reply = Reply(200, headers=headers, body=b"body bytes")
    server = fault_server(_one(Route("main", "GET", QUERY, (reply,))))
    async with _opened(server, fault_certificates, api=("main",)) as (
        transport,
        origins,
    ):
        shown = f"{origins['main']}{SHOWN}"
        request = _get(
            f"{origins['main']}{QUERY}",
            response_class=response_class,
            headers=(("Range", "bytes=0-"),) if range_header else (),
        )
        received: list[bytes] = []
        with raises_exactly(
            EncodingRefusedError,
            f'the response to "{shown}" has a content encoding that was not asked for',
        ):
            async with transport.send(request) as response:
                received.extend([piece async for piece in response.body])
    assert received == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("value", "expected"),
    [("GZIP", ContentEncoding.GZIP), (" identity ", ContentEncoding.IDENTITY)],
)
async def test_an_encoding_is_read_without_regard_to_case(
    fault_server: StartServer,
    fault_certificates: Certificates,
    value: str,
    expected: ContentEncoding,
) -> None:
    """A gzip that was asked for, and `identity`, in any case and spacing."""
    reply = Reply(200, headers=(("Content-Encoding", value),), body=b"as served")
    server = fault_server(_one(Route("main", "GET", "/x", (reply,))))
    async with _opened(server, fault_certificates, api=("main",)) as (
        transport,
        origins,
    ):
        request = _get(f"{origins['main']}/x", response_class=ResponseClass.API)
        async with transport.send(request) as response:
            body = b"".join([piece async for piece in response.body])
    assert (response.content_encoding, body) == (expected, b"as served")


@pytest.mark.anyio
async def test_a_gzip_body_is_never_given_to_the_library_s_decoder(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Bytes that no gzip decoder takes arrive as served, so none was reached."""
    served = b"\x1f\x8b these bytes are not a gzip stream at all"
    reply = Reply(200, headers=(("Content-Encoding", "gzip"),), body=served)
    server = fault_server(_one(Route("main", "GET", "/x", (reply,))))
    async with _opened(server, fault_certificates, api=("main",)) as (
        transport,
        origins,
    ):
        request = _get(f"{origins['main']}/x", response_class=ResponseClass.API)
        async with transport.send(request) as response:
            body = b"".join([piece async for piece in response.body])
    assert (response.content_encoding, body) == (ContentEncoding.GZIP, served)


# Cookies


@pytest.mark.anyio
async def test_no_cookie_is_ever_sent_back(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Cookies on a response and on a redirect reach no later request.

    The client's jar stores none of them either. The transport builds each
    request itself, with no cookie, so the jar is a second line, and the
    test reads it, a private part of the transport, to see it stays empty.
    """
    scenario = Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(
            Route(
                "main",
                "GET",
                "/a",
                (
                    Reply(
                        200,
                        headers=(
                            set_cookie(),
                            ("Set-Cookie", "plain=1"),
                            ("Set-Cookie", "scoped=2; Domain=localhost; Path=/"),
                        ),
                    ),
                ),
            ),
            Route(
                "main",
                "GET",
                "/b",
                (
                    redirect(
                        302, OriginUrl("other", "/c"), headers=(set_cookie("hop"),)
                    ),
                ),
            ),
            Route("other", "GET", "/c", (Reply(200),)),
            Route("main", "GET", "/d", (Reply(200),)),
        ),
    )
    server = fault_server(scenario)
    async with _opened(server, fault_certificates) as (transport, origins):
        for target in ("/a", "/b"):
            await _read(transport, _get(f"{origins['main']}{target}"))
        await _read(transport, _get(f"{origins['other']}/c"))
        await _read(transport, _get(f"{origins['main']}/d"))
        assert list(transport._client.cookies.jar) == []  # noqa: SLF001 - the jar is the control under test
    assert [arrival.target for arrival in server.arrivals] == ["/a", "/b", "/c", "/d"]
    assert [arrival.header("Cookie") for arrival in server.arrivals] == [None] * 4


# Stalls, trickles, and bodies that never end


def _phase_scenario(phase: str) -> Scenario:
    if phase == "connect":
        return Scenario(
            origins=(Origin("main", connections=(OnConnect.STALL,)),),
            routes=(Route("main", "GET", QUERY, (Reply(200),)),),
        )
    if phase == "write":
        step = Stall(Phase.REQUEST_BODY)
        return Scenario(
            origins=(Origin("main"),), routes=(Route("main", "POST", QUERY, (step,)),)
        )
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", QUERY, (Stall(),)),)
    )


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["connect", "write", "read"])
async def test_a_stall_at_each_phase_meets_its_timeout(
    fault_server: StartServer, fault_certificates: Certificates, phase: str
) -> None:
    """A handshake, a request body, and a response head that never come."""
    server = fault_server(_phase_scenario(phase))
    async with _opened(server, fault_certificates, numbers=SHORT) as (
        transport,
        origins,
    ):
        url = f"{origins['main']}{QUERY}"
        request = (
            _get(url, method=Method.POST, body=bytes(64 * 1024 * 1024))
            if phase == "write"
            else _get(url)
        )
        seen: list[NetworkError] = []
        with raises_exactly(
            PhaseTimeoutError,
            f'the {phase} timeout passed for "{origins["main"]}{SHOWN}"',
        ):
            try:
                await _read(transport, request)
            except NetworkError as error:
                seen.append(error)
                raise
    (error,) = seen
    assert (error.attempts_used, error.library_error) == (
        0,
        f"{phase.capitalize()}Timeout",
    )
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.anyio
async def test_a_request_that_waits_for_a_connection_meets_the_pool_timeout(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """An origin's pool holds its group's connections and no more."""
    held = Reply(200, body=b"x" * 100, send=10, end=End.HOLD)
    server = fault_server(
        Scenario(
            origins=(Origin("main"),), routes=(Route("main", "GET", QUERY, (held,)),)
        )
    )
    async with _opened(server, fault_certificates, numbers=SHORT, connections=2) as (
        transport,
        origins,
    ):
        request = _get(f"{origins['main']}{QUERY}")
        async with transport.send(request), transport.send(request):
            with raises_exactly(
                PhaseTimeoutError,
                f'the pool timeout passed for "{origins["main"]}{SHOWN}"',
            ):
                async with transport.send(request):
                    pass
            assert len(server.connections) == 2
    await eventually(
        lambda: (
            [record.closed_by for record in server.connections] == [Closer.CLIENT] * 2
        )
    )


@pytest.mark.anyio
async def test_a_trickle_without_end_is_handed_on_until_its_caller_stops(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Bytes keep coming, so only the caller's deadline ends it; then it is released.

    The polite client's overall deadline turns that end into its typed
    error; the transport takes no deadline of its own.
    """
    trickle = Trickle(interval=0.001)
    server = fault_server(
        Scenario(
            origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (trickle,)),)
        )
    )
    async with _opened(server, fault_certificates) as (transport, origins):
        received = bytearray()
        with anyio.fail_after(HANG_GUARD), anyio.CancelScope() as scope:
            async with transport.send(_get(f"{origins['main']}/x")) as response:
                async for piece in response.body:
                    received += piece
                    if len(received) >= 50:
                        scope.cancel()
        assert scope.cancelled_caught
        assert bytes(received[:50]) == b"." * 50
        await eventually(
            lambda: (
                [record.closed_by for record in server.connections] == [Closer.CLIENT]
            )
        )


class _LeftEarlyError(Exception):
    """What a caller raises between two reads of a body."""


class _Stop(StrEnum):
    """How a caller stops reading a body right after a chunk was handed over."""

    BREAK = "break"
    RAISE = "raise"
    CANCEL = "cancel"


async def _stop_after_one_chunk(
    transport: HttpTransport, url: str, how: _Stop
) -> bytes:
    received = bytearray()
    with (
        anyio.fail_after(HANG_GUARD),
        anyio.CancelScope() as scope,
        contextlib.suppress(_LeftEarlyError),
    ):
        async with transport.send(_get(url)) as response:
            async for piece in response.body:
                received += piece
                if how is _Stop.BREAK:
                    break
                if how is _Stop.RAISE:
                    raise _LeftEarlyError
                scope.cancel()
                # The cancellation lands here, between two reads.
                await anyio.lowlevel.checkpoint()
    assert scope.cancelled_caught is (how is _Stop.CANCEL)
    return bytes(received)


@pytest.mark.anyio
@pytest.mark.parametrize("how", list(_Stop))
@pytest.mark.parametrize("framing", [Framing.CLOSE, Framing.CHUNKED])
async def test_a_body_left_between_two_reads_is_closed_whole(
    fault_server: StartServer,
    fault_certificates: Certificates,
    framing: Framing,
    how: _Stop,
) -> None:
    """A break, an error, or a cancellation right after a chunk closes every reader.

    The library reads a body through a chain of generators, and every one of
    them is closed here, not left to the garbage collector, which on trio
    reports one left open as a `ResourceWarning`. The rest of the body never
    comes, so the server sees the transport itself close the connection.
    """
    step = Reply(200, body=b"x" * 64, framing=framing, chunk=8, send=32, end=End.HOLD)
    server = fault_server(
        Scenario(
            origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (step,)),)
        )
    )
    async with _opened(server, fault_certificates) as (transport, origins):
        received = await _stop_after_one_chunk(transport, f"{origins['main']}/x", how)
        assert received
        assert received == b"x" * len(received)
        await eventually(
            lambda: (
                [record.closed_by for record in server.connections] == [Closer.CLIENT]
            )
        )
        gc.collect()


@pytest.mark.anyio
async def test_a_body_whose_connection_never_closes_meets_the_read_timeout(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A body framed by the end of its connection, which the server holds open."""
    step = Reply(200, body=b"x" * 20, framing=Framing.CLOSE, end=End.HOLD)
    server = fault_server(
        Scenario(
            origins=(Origin("main"),), routes=(Route("main", "GET", QUERY, (step,)),)
        )
    )
    async with _opened(server, fault_certificates, numbers=SHORT) as (
        transport,
        origins,
    ):
        received = bytearray()
        with raises_exactly(
            PhaseTimeoutError, f'the read timeout passed for "{origins["main"]}{SHOWN}"'
        ):
            async with transport.send(_get(f"{origins['main']}{QUERY}")) as response:
                async for piece in response.body:
                    received += piece
    assert bytes(received) == b"x" * 20


# The second layer


class _FirstLayerOff(HttpTransport):
    """The transport with its first layer reading every origin as allowed."""

    every: frozenset[UrlOrigin] = frozenset()

    @override
    def _first_layer(self, url: str) -> ParsedUrl:
        return parse_url(url, self.every)


class _BothLayersOff(_FirstLayerOff):
    """The transport with its first layer and its request hook disabled."""

    @override
    async def _second_layer(self, request: object) -> None:
        pass


def _two_origins() -> Scenario:
    return Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(
            Route("main", "GET", "/x", (Reply(200),)),
            Route("other", "GET", QUERY, (Reply(200),)),
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (_FirstLayerOff, "its origin is not one that this transport may reach"),
        (_BothLayersOff, "no mounted transport serves its origin"),
    ],
    ids=["request-hook", "default-transport"],
)
async def test_the_second_layer_refuses_before_a_connection_opens(
    fault_server: StartServer,
    fault_certificates: Certificates,
    kind: type[_FirstLayerOff],
    reason: str,
) -> None:
    """With the first layer disabled, the hook refuses, and behind it the default.

    The transport is built for one origin and asked for the other, as a
    redirect hop to another server would ask, and that server's log stays
    empty.
    """
    server = fault_server(_two_origins())
    async with _opened(server, fault_certificates, allowed=("main",), kind=kind) as (
        transport,
        origins,
    ):
        assert isinstance(transport, _FirstLayerOff)
        transport.every = frozenset(origins.values())
        shown = f"{origins['other']}{SHOWN}"
        with raises_exactly(
            SecondLayerRefusedError, f'the second layer refused "{shown}": {reason}'
        ):
            await _read(transport, _get(f"{origins['other']}{QUERY}"))
        assert await _read(transport, _get(f"{origins['main']}/x")) == (200, b"")
    assert [record.origin for record in server.connections] == ["main"]
    assert [arrival.origin for arrival in server.arrivals] == ["main"]


def _library_request(host: str, port: int, target: str = "/x") -> httpx2.Request:
    # A request of the library's own, built from parts, as the hook sees one.
    url = httpx2.URL(scheme="https", host=host, port=port, raw_path=target.encode())
    return httpx2.Request("GET", url)


@pytest.mark.anyio
async def test_the_hook_alone_refuses_another_port_of_an_origin_on_443() -> None:
    """The mount of an origin on port 443 matches every port of its host.

    So the request hook is the only second layer that keeps a request for
    another port of that host off the origin's own connections.
    """
    transport = HttpTransport([UrlOrigin("data.rcsb.org")], environ={})
    hook = transport._second_layer  # noqa: SLF001 - the hook is the subject
    client = transport._client  # noqa: SLF001 - its routing shows why the hook matters
    other = _library_request("data.rcsb.org", 8443, QUERY)
    assert client._transport_for_url(other.url) is not client._transport  # noqa: SLF001 - the library's routing
    await hook(_library_request("data.rcsb.org", 443))
    with raises_exactly(
        SecondLayerRefusedError,
        'the second layer refused "https://data.rcsb.org:8443/x?api_key=REDACTED":'
        " its origin is not one that this transport may reach",
    ):
        await hook(other)


@pytest.mark.anyio
async def test_the_hook_reads_a_host_as_it_is_sent() -> None:
    """An allowlisted host with an `xn--` label passes, in the form sent."""
    transport = HttpTransport([UrlOrigin("xn--bcher-kva.example")], environ={})
    hook = transport._second_layer  # noqa: SLF001 - the hook is the subject
    request = _library_request("xn--bcher-kva.example", 443)
    assert request.url.host == "bücher.example"
    await hook(request)
    with raises_exactly(
        SecondLayerRefusedError,
        'the second layer refused "https://xn--bcher-kva.example:8443/x":'
        " its origin is not one that this transport may reach",
    ):
        await hook(_library_request("xn--bcher-kva.example", 8443))


# The transport's life


@pytest.mark.anyio
async def test_a_transport_sends_only_while_it_is_open(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Before it opens and after it closes, a request is misuse; it opens once."""
    server = fault_server(_two_origins())
    origins = origins_of(server.ports)
    transport = HttpTransport(
        [origins["main"]], environ={}, ca_bundle=fault_certificates.authority
    )
    request = _get(f"{origins['main']}/x")
    closed = "a transport sends requests only while it is open"
    with raises_exactly(InternalError, closed):
        await _read(transport, request)
    async with transport:
        assert await _read(transport, request) == (200, b"")
        with raises_exactly(InternalError, "a transport is opened once"):
            await transport.__aenter__()
    with raises_exactly(InternalError, closed):
        await _read(transport, request)
    with raises_exactly(InternalError, "a transport is opened once"):
        await transport.__aenter__()
    assert [arrival.target for arrival in server.arrivals] == ["/x"]


@pytest.mark.anyio
async def test_a_transport_is_closed_once_and_only_after_it_opens() -> None:
    """Closing it again, or before it opens, is misuse that changes nothing."""
    unopened = HttpTransport([UrlOrigin("data.rcsb.org")], environ={})
    message = "a transport is closed once, and only after it opens"
    with raises_exactly(InternalError, message):
        await unopened.__aexit__(None, None, None)
    async with HttpTransport([UrlOrigin("data.rcsb.org")], environ={}) as opened:
        pass
    with raises_exactly(InternalError, message):
        await opened.__aexit__(None, None, None)


def test_a_request_s_record_never_shows_its_query() -> None:
    """The library's request, whose `repr` holds the whole URL, is left out."""
    transport = HttpTransport([UrlOrigin("data.rcsb.org")], environ={})
    sent = transport._prepare(_get(f"https://data.rcsb.org{QUERY}"))  # noqa: SLF001 - the private record is the subject
    assert CANARY not in repr(sent)
    assert SHOWN in repr(sent)


class _ReaderThatFailsToClose:
    """A raw reader whose close raises an error of the library."""

    async def aclose(self) -> None:
        msg = "the reader would not close"
        raise httpx2.CloseError(msg)


class _ResponseThatRecordsItsClose:
    """A library response, as the body uses one, that records its close."""

    def __init__(self) -> None:
        self.closed = False

    def aiter_raw(self) -> _ReaderThatFailsToClose:
        return _ReaderThatFailsToClose()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_a_reader_that_fails_to_close_still_lets_its_response_close() -> None:
    """Each close has its own guard, so the connection is still given back."""
    transport = HttpTransport([UrlOrigin("data.rcsb.org")], environ={})
    sent = transport._prepare(_get("https://data.rcsb.org/x"))  # noqa: SLF001 - the private record that a body carries
    response = _ResponseThatRecordsItsClose()
    body = transport_module._Body(untyped(response), sent)  # noqa: SLF001 - the private body is the subject
    await body.close(sent.grace)
    assert response.closed


# Kept-alive connections


@pytest.mark.anyio
@pytest.mark.parametrize(("expiry", "connections"), [(3600.0, [0, 0]), (1e-9, [0, 1])])
async def test_an_idle_connection_is_kept_for_its_group_s_expiry(
    fault_server: StartServer,
    fault_certificates: Certificates,
    expiry: float,
    connections: list[int],
) -> None:
    """A connection idle longer than the policy's expiry is not used again.

    The shorter expiry passes before the second request is sent, however
    fast it comes, and the longer one never does within a test.
    """
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/a", (Reply(200, body=b"a"),)),
            Route("main", "GET", "/b", (Reply(200, body=b"b"),)),
        ),
    )
    server = fault_server(scenario)
    async with _opened(
        server, fault_certificates, numbers=Numbers(keepalive_expiry=expiry)
    ) as (transport, origins):
        assert await _read(transport, _get(f"{origins['main']}/a")) == (200, b"a")
        assert await _read(transport, _get(f"{origins['main']}/b")) == (200, b"b")
    assert [arrival.connection for arrival in server.arrivals] == connections

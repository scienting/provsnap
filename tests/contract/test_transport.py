# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The contract of the `Transport` port, run against every implementation.

Every test runs once for each implementation that `conftest.TRANSPORTS`
lists, on asyncio and on trio (ADR 0008, ADR 0009). A test opens the
implementation for a scenario of the fault server, sends requests, and
reads what arrived at the other end: the server's log, or the fake's, which
has the same form.

The suite covers one exchange and nothing above it. It checks refusals
before connecting, the exact headers of a request, bodies handed on as
served, and statuses passed through. It also checks that no redirect is
followed and no cookie returned, the typed errors, and a connection released
on cancellation. Retries, pauses, and hops are the polite client's, and its
own tests cover them.

Every negative test names the exact error class and the whole message. A
stall is tested by a wait that a short timeout of the test's own policy
ends, never by a measured duration.
"""

import contextlib
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum

import anyio
import anyio.lowlevel
import pytest
from exact_errors import raises_exactly

import provsnap
from fakes.transport import FakeTransport
from fault.harness import HANG_GUARD, Exchange, OpenTransport, eventually
from fault.scenarios import (
    Drop,
    End,
    File,
    Framing,
    OnConnect,
    Origin,
    OriginUrl,
    Phase,
    Raw,
    Reply,
    Route,
    Scenario,
    Stall,
    Step,
    Tls,
    Trickle,
    gzip_members,
    gzip_trailed,
    html_page,
    redirect,
    retry_after,
    set_cookie,
    strong_etag,
)
from fault.server import Closer, Handshake
from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    ConnectFailedError,
    EncodingRefusedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.policy import Numbers, Timeouts
from provsnap._ports import (
    ContentEncoding,
    Credential,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
)

pytestmark = pytest.mark.anyio

SHORT = Numbers(timeouts=Timeouts(connect=0.25, read=0.25, write=0.25, pool=0.25))
"""Numbers with short timeouts, for the tests in which a stall must end."""

DEFAULT_CONTACT = "hello@scient.ing"
CANARY = "canary-secret-7f3a"
QUERY = f"/x?api_key={CANARY}"
"""A target whose query holds a secret, which every message must redact."""
SHOWN = "/x?api_key=REDACTED"
"""The same target as an error shows it."""


def _identity(contact: str = DEFAULT_CONTACT) -> str:
    return (
        f"provsnap/{provsnap.__version__}"
        f" (+https://github.com/scienting/provsnap; {contact})"
    )


def _get(
    url: str,
    *,
    method: Method = Method.GET,
    response_class: ResponseClass = ResponseClass.FILE,
    headers: tuple[tuple[str, str], ...] = (),
    credential: Credential | None = None,
) -> Request:
    return Request(
        method=method,
        url=url,
        response_class=response_class,
        headers=Headers(headers),
        credential=credential,
    )


@dataclass(frozen=True, slots=True)
class _Read:
    status: int
    headers: Headers
    encoding: ContentEncoding
    body: bytes
    attempts: int
    url: str


async def _fetch(exchange: Exchange, request: Request) -> _Read:
    # The guard turns a body that never ends into a failure, not a hang.
    with anyio.fail_after(HANG_GUARD):
        async with exchange.transport.send(request) as response:
            body = b"".join([piece async for piece in response.body])
    return _Read(
        response.status,
        response.headers,
        response.content_encoding,
        body,
        response.attempts_used,
        response.url,
    )


async def _read(
    exchange: Exchange,
    request: Request,
    into: bytearray | None = None,
    seen: list[NetworkError] | None = None,
) -> None:
    # Send and read the whole body, keeping the bytes and the typed error,
    # under a guard that turns a body that never ends into a failure.
    try:
        with anyio.fail_after(HANG_GUARD):
            async with exchange.transport.send(request) as response:
                async for piece in response.body:
                    if into is not None:
                        into += piece
    except NetworkError as error:
        if seen is not None:
            seen.append(error)
        raise


def _check_error(seen: list[NetworkError], shown: str) -> None:
    # The error holds the URL redacted, and no count of attempts: a transport
    # does not know the call's count, and the polite client adds it.
    (error,) = seen
    assert error.url == shown
    assert error.attempts_used == 0
    assert CANARY not in str(error)
    assert CANARY not in (error.url or "")


def _one(path: str, *steps: Step) -> Scenario:
    return Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(Route("main", "GET", path, steps),),
    )


# Refusals before connecting


async def test_an_http_url_is_refused_before_connecting(
    transport: OpenTransport,
) -> None:
    """A URL whose scheme is not `https` never reaches a connection."""
    async with transport(_one("/x", Reply(200))) as exchange:
        url = exchange.url("main", "/x").replace("https://", "http://", 1)
        with raises_exactly(
            UrlNotAllowedError,
            f'the URL "{url}" is not allowed: its scheme is not https',
        ):
            async with exchange.transport.send(_get(url)):
                pass
        assert exchange.peer.connections == ()


async def test_an_undeclared_host_is_refused_before_connecting(
    transport: OpenTransport,
) -> None:
    """A host that no origin of the transport names never reaches a connection."""
    async with transport(_one("/x", Reply(200))) as exchange:
        url = "https://evil.example/x"
        message = (
            f'the URL "{url}" is not allowed: its origin is not one that this client'
            " may reach"
        )
        with raises_exactly(UrlNotAllowedError, message):
            async with exchange.transport.send(_get(url)):
                pass
        assert exchange.peer.connections == ()


async def test_an_origin_the_transport_was_not_built_for_is_refused(
    transport: OpenTransport,
) -> None:
    """Another port of the same host is another origin, and is refused."""
    async with transport(_one("/x", Reply(200)), allowed=("main",)) as exchange:
        url = exchange.url("other", "/x")
        message = (
            f'the URL "{url}" is not allowed: its origin is not one that this client'
            " may reach"
        )
        with raises_exactly(UrlNotAllowedError, message):
            async with exchange.transport.send(_get(url)):
                pass
        assert exchange.peer.connections == ()


async def test_a_url_with_user_info_is_refused_and_not_shown(
    transport: OpenTransport,
) -> None:
    """User-info is refused, and the error shows the URL without it."""
    async with transport(_one("/x", Reply(200))) as exchange:
        url = exchange.url("main", "/x")
        secret = url.replace("https://", f"https://user:{CANARY}@", 1)
        with raises_exactly(
            UrlNotAllowedError, f'the URL "{url}" is not allowed: it holds user-info'
        ):
            async with exchange.transport.send(_get(secret)):
                pass
        assert exchange.peer.connections == ()


async def test_a_credential_for_another_origin_is_refused(
    transport: OpenTransport,
) -> None:
    """A credential goes only to its own origin, so the request is not sent."""
    async with transport(_one(QUERY, Reply(200))) as exchange:
        url = exchange.url("main", QUERY)
        credential = Credential(exchange.origins["other"], "X-Api-Key", CANARY)
        shown = exchange.url("main", SHOWN)
        message = (
            f"the credential for {exchange.origins['other']} may not be sent to"
            f' "{shown}"'
        )
        seen: list[NetworkError] = []
        with raises_exactly(UrlNotAllowedError, message):
            await _read(exchange, _get(url, credential=credential), seen=seen)
        _check_error(seen, shown)
        assert exchange.peer.connections == ()


async def test_a_credential_as_the_identifying_header_is_refused(
    transport: OpenTransport,
) -> None:
    """The transport writes that header itself, and the message does not name it."""
    async with transport(_one("/x", Reply(200))) as exchange:
        credential = Credential(exchange.origins["main"], "User-Agent", CANARY)
        request = _get(exchange.url("main", "/x"), credential=credential)
        with raises_exactly(
            InternalError,
            "a credential may not be sent as the identifying header, which the"
            " transport sets",
        ):
            await _read(exchange, request)
        assert exchange.peer.connections == ()


# The exact headers


async def test_a_file_request_sends_exactly_its_headers(
    transport: OpenTransport,
) -> None:
    """The host, the identifying header, and `identity`: nothing else."""
    async with transport(_one("/x", Reply(200))) as exchange:
        await _fetch(exchange, _get(exchange.url("main", "/x")))
        (arrival,) = exchange.peer.arrivals
        assert len(arrival.headers) == 3
        assert arrival.header_set() == {
            ("host", exchange.origins["main"].authority),
            ("user-agent", _identity()),
            ("accept-encoding", "identity"),
        }
        assert (arrival.method, arrival.target, arrival.body) == ("GET", "/x", b"")


async def test_an_api_request_to_an_api_host_asks_for_gzip(
    transport: OpenTransport,
) -> None:
    """Only an API request to a host that the policy marks as an API host."""
    async with transport(_one("/x", Reply(200)), api=("main",)) as exchange:
        request = _get(
            exchange.url("main", "/x"),
            response_class=ResponseClass.API,
            headers=(("Accept", "application/json"),),
        )
        await _fetch(exchange, request)
        (arrival,) = exchange.peer.arrivals
        assert len(arrival.headers) == 4
        assert arrival.header_set() == {
            ("host", exchange.origins["main"].authority),
            ("user-agent", _identity()),
            ("accept-encoding", "gzip"),
            ("accept", "application/json"),
        }


async def test_an_api_request_to_a_file_host_asks_for_identity(
    transport: OpenTransport,
) -> None:
    """A host that the policy does not mark as an API host never gets `gzip`."""
    async with transport(_one("/x", Reply(200))) as exchange:
        request = _get(exchange.url("main", "/x"), response_class=ResponseClass.API)
        await _fetch(exchange, request)
        (arrival,) = exchange.peer.arrivals
        assert arrival.header("Accept-Encoding") == "identity"


async def test_a_range_request_asks_for_identity(transport: OpenTransport) -> None:
    """A `Range` turns even an API request to an API host to `identity`."""
    content = bytes(range(32))
    file = File(content, etag=strong_etag("v1"))
    async with transport(_one("/x", file), api=("main",)) as exchange:
        request = _get(
            exchange.url("main", "/x"),
            response_class=ResponseClass.API,
            headers=(("Range", "bytes=10-"), ("If-Range", strong_etag("v1"))),
        )
        read = await _fetch(exchange, request)
        (arrival,) = exchange.peer.arrivals
        assert len(arrival.headers) == 5
        assert arrival.header_set() == {
            ("host", exchange.origins["main"].authority),
            ("user-agent", _identity()),
            ("accept-encoding", "identity"),
            ("range", "bytes=10-"),
            ("if-range", strong_etag("v1")),
        }
        assert (read.status, read.body) == (206, content[10:])
        assert read.headers.get("Content-Range") == "bytes 10-31/32"


async def test_a_post_sends_its_body_its_length_and_its_credential(
    transport: OpenTransport,
) -> None:
    """A POST that only reads carries its body, its length, and its credential."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "POST", "/query", (Reply(200, body=b"{}"),)),),
    )
    async with transport(scenario, api=("main",)) as exchange:
        origin = exchange.origins["main"]
        body = b'{"query": "egfr"}'
        request = Request(
            method=Method.POST,
            url=exchange.url("main", "/query"),
            response_class=ResponseClass.API,
            reads_only=True,
            headers=Headers((("Content-Type", "application/json"),)),
            body=body,
            credential=Credential(origin, "X-Api-Key", CANARY),
        )
        read = await _fetch(exchange, request)
        (arrival,) = exchange.peer.arrivals
        assert len(arrival.headers) == 6
        assert arrival.header_set() == {
            ("host", origin.authority),
            ("user-agent", _identity()),
            ("accept-encoding", "gzip"),
            ("content-type", "application/json"),
            ("content-length", str(len(body))),
            ("x-api-key", CANARY),
        }
        assert (arrival.method, arrival.body, read.body) == ("POST", body, b"{}")


async def test_an_override_changes_only_the_contact(transport: OpenTransport) -> None:
    """The identifying header carries the contact that the transport was given."""
    async with transport(_one("/x", Reply(200)), contact="lab@example.org") as exchange:
        await _fetch(exchange, _get(exchange.url("main", "/x")))
        (arrival,) = exchange.peer.arrivals
        assert arrival.header("User-Agent") == _identity("lab@example.org")


async def test_a_response_names_the_url_that_was_sent(transport: OpenTransport) -> None:
    """The final URL is the one sent, with its query; its `repr` redacts it."""
    async with transport(_one(QUERY, Reply(200))) as exchange:
        with anyio.fail_after(HANG_GUARD):
            async with exchange.transport.send(
                _get(exchange.url("main", QUERY))
            ) as response:
                assert response.url == exchange.url("main", QUERY)
                assert CANARY not in repr(response)
                assert exchange.url("main", SHOWN) in repr(response)


async def test_what_is_sent_is_the_url_as_parsed(transport: OpenTransport) -> None:
    """The request goes out rebuilt from its parsed parts, not as written."""
    async with transport(_one("/a/c?q=1", Reply(200))) as exchange:
        written = exchange.url("main", "/a/./b/../c?q=1#part").replace(
            "localhost", "LOCALHOST.", 1
        )
        read = await _fetch(exchange, _get(written))
        (arrival,) = exchange.peer.arrivals
        assert arrival.target == "/a/c?q=1"
        assert arrival.header("Host") == exchange.origins["main"].authority
        assert read.url == exchange.url("main", "/a/c?q=1")


# Bodies as served


async def test_a_gzip_body_arrives_as_served(transport: OpenTransport) -> None:
    """Bytes are handed on as served, members and trailing bytes untouched."""
    served = gzip_members(b"a" * 1000, b"b" * 10) + gzip_trailed(b"c")
    reply = Reply(200, headers=(("Content-Encoding", "gzip"),), body=served)
    async with transport(_one("/x", reply), api=("main",)) as exchange:
        request = _get(exchange.url("main", "/x"), response_class=ResponseClass.API)
        read = await _fetch(exchange, request)
    assert (read.status, read.encoding, read.body) == (
        200,
        ContentEncoding.GZIP,
        served,
    )
    assert read.headers.get("Content-Encoding") == "gzip"


async def test_an_identity_encoding_is_accepted(transport: OpenTransport) -> None:
    """A `Content-Encoding` of `identity` is the absent encoding."""
    reply = Reply(200, headers=(("Content-Encoding", "identity"),), body=b"plain")
    async with transport(_one("/x", reply)) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
    assert (read.encoding, read.body) == (ContentEncoding.IDENTITY, b"plain")


@pytest.mark.parametrize(
    "reply",
    [
        Reply(200, body=bytes(range(256)) * 40, framing=Framing.CHUNKED, chunk=1000),
        Reply(200, body=bytes(range(256)) * 40, framing=Framing.CLOSE),
        Reply(200, body=bytes(range(256)) * 40, chunk=7),
    ],
    ids=["chunked", "no-length", "in-pieces"],
)
async def test_a_body_arrives_whole_however_it_is_framed(
    transport: OpenTransport, reply: Reply
) -> None:
    """Chunks, a body that ends with the connection, and small writes alike."""
    async with transport(_one("/x", reply)) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
    assert (read.status, read.body) == (200, reply.body)


@pytest.mark.parametrize(
    "trickle",
    [
        Trickle(interval=0.001, framing=Framing.LENGTH, declared_length=5),
        Trickle(interval=0.001),
        Trickle(interval=0.001, framing=Framing.CHUNKED),
    ],
    ids=["length", "no-length", "chunked"],
)
async def test_a_head_request_to_a_trickle_has_no_body(
    transport: OpenTransport, trickle: Trickle
) -> None:
    """A HEAD gets the head of the trickle, and none of its bytes."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "HEAD", "/x", (trickle,)),),
    )
    async with transport(scenario) as exchange:
        read = await _fetch(
            exchange, _get(exchange.url("main", "/x"), method=Method.HEAD)
        )
        assert (read.status, read.body) == (200, b"")
        assert exchange.peer.arrivals[0].body_sent == 0


async def test_a_head_request_has_no_body(transport: OpenTransport) -> None:
    """A HEAD gets the head that a GET would, and no body."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "HEAD", "/x", (File(b"0123456789", etag='"v"'),)),),
    )
    async with transport(scenario) as exchange:
        read = await _fetch(
            exchange, _get(exchange.url("main", "/x"), method=Method.HEAD)
        )
    assert (read.status, read.body) == (200, b"")
    assert read.headers.get("Content-Length") == "10"
    assert read.headers.get("ETag") == '"v"'


# Statuses passed through


@pytest.mark.parametrize("status", [200, 204, 400, 404, 410, 429, 500, 502, 503, 504])
async def test_a_status_is_returned_as_a_response(
    transport: OpenTransport, status: int
) -> None:
    """Every status, an error's included, is a response with its body as served."""
    body = b"" if status == 204 else html_page(status)
    reply = Reply(status, headers=(("Content-Type", "text/html"),), body=body)
    async with transport(_one("/x", reply)) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
    assert (read.status, read.body, read.attempts) == (status, body, 1)
    assert read.headers.get("Content-Type") == "text/html"


async def test_headers_are_handed_on_as_served(transport: OpenTransport) -> None:
    """Repeated headers stay apart, and a `Retry-After` is not acted on."""
    reply = Reply(
        429,
        headers=(
            retry_after(120),
            ("X-Note", "first"),
            ("x-note", "second"),
            set_cookie("a", "1"),
            set_cookie("b", "2"),
        ),
        body=html_page(429),
    )
    async with transport(_one("/x", reply)) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
        assert len(exchange.peer.arrivals) == 1
    assert read.status == 429
    assert read.headers.get("Retry-After") == "120"
    assert read.headers.get_all("X-NOTE") == ("first", "second")
    assert len(read.headers.get_all("Set-Cookie")) == 2


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_is_returned_and_not_followed(
    transport: OpenTransport, status: int
) -> None:
    """A redirect is the caller's to follow: its target sees nothing."""
    scenario = Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(
            Route("main", "GET", "/x", (redirect(status, OriginUrl("other", "/y")),)),
            Route("other", "GET", "/y", (Reply(200),)),
        ),
    )
    async with transport(scenario) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
        assert (read.status, read.body) == (status, html_page(status))
        assert read.url == exchange.url("main", "/x")
        assert read.headers.get("Location") == exchange.url("other", "/y")
        assert [arrival.origin for arrival in exchange.peer.arrivals] == ["main"]
        assert {record.origin for record in exchange.peer.connections} == {"main"}


async def test_no_cookie_is_returned(transport: OpenTransport) -> None:
    """After a `Set-Cookie`, the next request carries no `Cookie`."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/a", (Reply(200, headers=(set_cookie(),)),)),
            Route("main", "GET", "/b", (Reply(200),)),
        ),
    )
    async with transport(scenario) as exchange:
        await _fetch(exchange, _get(exchange.url("main", "/a")))
        await _fetch(exchange, _get(exchange.url("main", "/b")))
        first, second = exchange.peer.arrivals
        assert (first.target, second.target) == ("/a", "/b")
        assert first.header("Cookie") is None
        assert second.header("Cookie") is None


# The typed errors
#
# Each error is checked on a URL whose query holds a secret: the message and
# the error's URL show it redacted, and the error carries no count of
# attempts, which the polite client adds.


async def test_an_encoding_that_was_not_asked_for_is_refused(
    transport: OpenTransport,
) -> None:
    """A response may carry only an encoding that its request asked for."""
    encodings = ((ResponseClass.API, "br"), (ResponseClass.FILE, "gzip"))
    for response_class, encoding in encodings:
        reply = Reply(200, headers=(("Content-Encoding", encoding),), body=b"x")
        async with transport(_one(QUERY, reply), api=("main",)) as exchange:
            shown = exchange.url("main", SHOWN)
            message = (
                f'the response to "{shown}" has a content encoding that was not'
                " asked for"
            )
            request = _get(exchange.url("main", QUERY), response_class=response_class)
            seen: list[NetworkError] = []
            with raises_exactly(EncodingRefusedError, message):
                await _read(exchange, request, seen=seen)
            _check_error(seen, shown)


@pytest.mark.parametrize("tls", [Tls.UNTRUSTED, Tls.WRONG_NAME])
async def test_a_certificate_that_does_not_verify_fails(
    transport: OpenTransport, tls: Tls
) -> None:
    """An authority that nothing trusts, and a name the certificate lacks."""
    scenario = Scenario(
        origins=(Origin("main", tls=tls),),
        routes=(Route("main", "GET", QUERY, (Reply(200),)),),
    )
    async with transport(scenario) as exchange:
        shown = exchange.url("main", SHOWN)
        origin = exchange.origins["main"]
        seen: list[NetworkError] = []
        with raises_exactly(
            TlsFailedError, f'the certificate of {origin} did not verify for "{shown}"'
        ):
            await _read(exchange, _get(exchange.url("main", QUERY)), seen=seen)
        _check_error(seen, shown)
        await eventually(
            lambda: (
                [
                    (record.handshake, record.closed_by)
                    for record in exchange.peer.connections
                ]
                == [(Handshake.FAILED, Closer.CLIENT)]
            )
        )
        assert exchange.peer.arrivals == ()


@pytest.mark.parametrize(
    "origin",
    [
        Origin("main", listening=False),
        Origin("main", connections=(OnConnect.RESET,)),
        Origin("main", connections=(OnConnect.CLOSE,)),
    ],
    ids=["refused", "reset", "closed"],
)
async def test_a_connection_that_cannot_be_made_fails(
    transport: OpenTransport, origin: Origin
) -> None:
    """A port that refuses, and a connection ended in its handshake."""
    scenario = Scenario(
        origins=(origin,), routes=(Route("main", "GET", QUERY, (Reply(200),)),)
    )
    async with transport(scenario) as exchange:
        shown = exchange.url("main", SHOWN)
        seen: list[NetworkError] = []
        with raises_exactly(
            ConnectFailedError,
            f'could not connect to {exchange.origins["main"]} for "{shown}"',
        ):
            await _read(exchange, _get(exchange.url("main", QUERY)), seen=seen)
        _check_error(seen, shown)
        assert exchange.peer.arrivals == ()
        expected = [] if origin.connections == () else [Closer.SERVER]
        # The server ends the connection before it logs the end, so the log is
        # read once it has caught up.
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections] == expected
            )
        )


async def test_a_handshake_that_never_ends_times_out(transport: OpenTransport) -> None:
    """A server that never answers the handshake meets the connect timeout."""
    scenario = Scenario(
        origins=(Origin("main", connections=(OnConnect.STALL,)),),
        routes=(Route("main", "GET", QUERY, (Reply(200),)),),
    )
    async with transport(scenario, numbers=SHORT) as exchange:
        shown = exchange.url("main", SHOWN)
        seen: list[NetworkError] = []
        with raises_exactly(
            PhaseTimeoutError, f'the connect timeout passed for "{shown}"'
        ):
            await _read(exchange, _get(exchange.url("main", QUERY)), seen=seen)
        _check_error(seen, shown)
        assert exchange.peer.arrivals == ()


@pytest.mark.parametrize(
    "step",
    [
        Stall(),
        Reply(200, body=b"x" * 20, send=10, end=End.HOLD),
        Reply(200, body=b"x" * 20, send=10, end=End.KEEP),
        Reply(200, body=b"x" * 20, framing=Framing.CHUNKED, send=10, end=End.KEEP),
        Reply(200, body=b"x" * 20, framing=Framing.CLOSE, send=10, end=End.HOLD),
    ],
    ids=["no-head", "held", "kept-short", "kept-chunks", "never-closed"],
)
async def test_bytes_that_stop_coming_meet_the_read_timeout(
    transport: OpenTransport, step: Stall | Reply
) -> None:
    """No head, or a body whose rest never comes and whose connection stays."""
    async with transport(_one(QUERY, step), numbers=SHORT) as exchange:
        shown = exchange.url("main", SHOWN)
        received = bytearray()
        seen: list[NetworkError] = []
        with raises_exactly(
            PhaseTimeoutError, f'the read timeout passed for "{shown}"'
        ):
            await _read(exchange, _get(exchange.url("main", QUERY)), received, seen)
        _check_error(seen, shown)
        assert bytes(received) == (b"" if isinstance(step, Stall) else b"x" * 10)
        # A request that gets no answer shows the client nothing of the server's
        # log, which the server may write after the client has timed out.
        await eventually(lambda: len(exchange.peer.arrivals) == 1)
        assert len(exchange.peer.arrivals) == 1


@pytest.mark.parametrize(
    ("size", "phase"),
    [(1024, "read"), (64 * 1024, "read"), (64 * 1024 * 1024, "write")],
)
async def test_a_request_body_that_is_never_read_times_out(
    transport: OpenTransport, size: int, phase: str
) -> None:
    """A body that socket buffers take waits for the head; a larger one stalls."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "POST", QUERY, (Stall(Phase.REQUEST_BODY),)),),
    )
    async with transport(scenario, numbers=SHORT) as exchange:
        shown = exchange.url("main", SHOWN)
        request = Request(
            method=Method.POST,
            url=exchange.url("main", QUERY),
            response_class=ResponseClass.API,
            reads_only=True,
            body=bytes(size),
        )
        seen: list[NetworkError] = []
        with raises_exactly(
            PhaseTimeoutError, f'the {phase} timeout passed for "{shown}"'
        ):
            await _read(exchange, request, seen=seen)
        _check_error(seen, shown)
        # A request that gets no answer shows the client nothing of the server's
        # log, which the server may write after the client has timed out.
        await eventually(lambda: len(exchange.peer.arrivals) == 1)
        (arrival,) = exchange.peer.arrivals
        assert (arrival.body, arrival.body_read) == (b"", False)


@pytest.mark.parametrize(
    "step",
    [
        Reply(200, body=b"x" * 20, declared_length=40),
        Reply(200, body=b"x" * 20, framing=Framing.CHUNKED, send=10),
        Reply(200, body=b"x" * 20, send=10, end=End.RESET),
        Reply(200, body=b"x" * 20, framing=Framing.CLOSE, end=End.RESET),
        Reply(200, body=b"x" * 300_000, framing=Framing.CLOSE, end=End.RESET),
        Drop(reset=True),
        Drop(reset=False),
        Raw(b"NOT HTTP AT ALL\r\n\r\n"),
        Reply(700, body=b"x"),
    ],
    ids=[
        "short",
        "chunks-cut",
        "short-reset",
        "no-length-reset",
        "long-no-length-reset",
        "dropped-reset",
        "dropped-closed",
        "not-http",
        "status-700",
    ],
)
async def test_a_broken_response_fails(
    transport: OpenTransport, step: Reply | Drop | Raw
) -> None:
    """No head, a malformed one, or a body that ends before it is whole."""
    async with transport(_one(QUERY, step)) as exchange:
        shown = exchange.url("main", SHOWN)
        received = bytearray()
        seen: list[NetworkError] = []
        with raises_exactly(
            ProtocolError, f'the response to "{shown}" broke the HTTP protocol'
        ):
            await _read(exchange, _get(exchange.url("main", QUERY)), received, seen)
        _check_error(seen, shown)
        sent = step.body if isinstance(step, Reply) else b""
        # A reset drops what the client has not read, so only a prefix is sure.
        assert sent.startswith(bytes(received))
        assert len(exchange.peer.arrivals) == 1


async def test_a_body_framed_by_a_length_may_trickle_to_its_end(
    transport: OpenTransport,
) -> None:
    """A slow body arrives whole once its declared length has come."""
    trickle = Trickle(interval=0.005, framing=Framing.LENGTH, declared_length=5)
    async with transport(_one("/x", trickle)) as exchange:
        read = await _fetch(exchange, _get(exchange.url("main", "/x")))
        assert (read.status, read.body) == (200, b".....")
        assert read.headers.get("Content-Length") == "5"
        # The server counts a byte once it has sent it, so the client can hold
        # the last byte before the count does; the server closes the connection
        # only after it has counted every byte.
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.SERVER]
            )
        )
        assert exchange.peer.arrivals[0].body_sent == 5


# Cancellation and the release of a connection


class _AbandonedError(Exception):
    """What a caller raises while it holds a response."""


class _Leave(StrEnum):
    """How a caller leaves a response's context without reading its body."""

    CANCELED = "canceled"
    RAISED = "raised"
    UNREAD = "unread"


async def _raise_inside(exchange: Exchange, request: Request) -> None:
    async with exchange.transport.send(request):
        raise _AbandonedError


async def _leave(exchange: Exchange, how: _Leave) -> None:
    request = _get(exchange.url("main", "/x"))
    match how:
        case _Leave.CANCELED:
            with anyio.CancelScope() as scope:
                async with exchange.transport.send(request):
                    scope.cancel()
                    # The cancellation lands here, in the caller's own code.
                    await anyio.sleep(HANG_GUARD)
            assert scope.cancelled_caught
        case _Leave.RAISED:
            with pytest.raises(_AbandonedError):
                await _raise_inside(exchange, request)
        case _Leave.UNREAD:
            async with exchange.transport.send(request):
                pass


_HELD = Reply(200, body=b"x" * 100, send=10, end=End.HOLD)
"""A body whose rest never comes, on a connection the server holds, so the
connection ends only when the client closes it."""


async def _check_released(
    exchange: Exchange, how: _Leave, *, guard: float = HANG_GUARD
) -> None:
    await _leave(exchange, how)
    await eventually(
        lambda: (
            [record.closed_by for record in exchange.peer.connections]
            == [Closer.CLIENT]
        ),
        guard=guard,
    )


@pytest.mark.parametrize("how", list(_Leave))
async def test_a_response_left_unread_releases_its_connection(
    transport: OpenTransport, how: _Leave
) -> None:
    """Canceled in the caller's code, left by an error, or left normally."""
    async with transport(_one("/x", _HELD)) as exchange:
        await _check_released(exchange, how)


class _NeverCloses:
    """A broken transport that never closes a response, to test the test."""

    def __init__(self, inner: FakeTransport) -> None:
        self._inner = inner
        self.held: list[AsyncExitStack] = []

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        return self._send(request)

    @asynccontextmanager
    async def _send(self, request: Request) -> AsyncGenerator[Response]:
        stack = AsyncExitStack()
        self.held.append(stack)
        yield await stack.enter_async_context(self._inner.send(request))


@pytest.mark.parametrize("how", list(_Leave))
async def test_the_release_check_fails_a_transport_that_never_closes(
    how: _Leave,
) -> None:
    """The check of the release is not vacuous: it fails without a close."""
    scenario = _one("/x", _HELD)
    fake = FakeTransport(scenario)
    broken = _NeverCloses(fake)
    exchange = Exchange(broken, fake, {"main": fake.origin("main")})
    with pytest.raises(TimeoutError):
        await _check_released(exchange, how, guard=0.05)
    assert [record.closed_by for record in fake.connections] == [None]
    for stack in broken.held:
        await stack.aclose()
    assert [record.closed_by for record in fake.connections] == [Closer.CLIENT]


async def test_a_canceled_body_releases_its_connection(
    transport: OpenTransport,
) -> None:
    """A read canceled in the middle of a body closes its connection."""
    async with transport(_one("/x", _HELD)) as exchange:
        received = bytearray()
        with anyio.CancelScope() as scope:
            async with exchange.transport.send(
                _get(exchange.url("main", "/x"))
            ) as response:
                async for piece in response.body:
                    received += piece
                    if len(received) >= 10:
                        scope.cancel()
        assert scope.cancelled_caught
        assert bytes(received) == b"x" * 10
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.CLIENT]
            )
        )


class _Stop(StrEnum):
    """How a caller leaves a body right after a chunk was handed over."""

    BREAK = "break"
    RAISE = "raise"
    CANCEL = "cancel"


@pytest.mark.parametrize("how", list(_Stop))
async def test_a_body_left_between_two_reads_releases_its_connection(
    transport: OpenTransport, how: _Stop
) -> None:
    """A break, an error, or a cancellation in the caller's own code, mid-body.

    Each leaves the transport holding a chunk it handed over, with the rest
    still to come, and the transport closes everything it was reading with.
    """
    async with transport(_one("/x", _HELD)) as exchange:
        received = bytearray()
        with anyio.CancelScope() as scope, contextlib.suppress(_AbandonedError):
            await _leave_after_one_chunk(exchange, received, scope, how)
        assert scope.cancelled_caught is (how is _Stop.CANCEL)
        assert bytes(received) == b"x" * 10
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.CLIENT]
            )
        )


async def _leave_after_one_chunk(
    exchange: Exchange, received: bytearray, scope: anyio.CancelScope, how: _Stop
) -> None:
    async with exchange.transport.send(_get(exchange.url("main", "/x"))) as response:
        async for piece in response.body:
            received += piece
            if how is _Stop.BREAK:
                break
            if how is _Stop.RAISE:
                raise _AbandonedError
            scope.cancel()
            # The cancellation lands here, in the caller's own code.
            await anyio.lowlevel.checkpoint()


async def test_a_canceled_wait_for_the_head_releases_its_connection(
    transport: OpenTransport,
) -> None:
    """A request canceled while it waits for its head closes its connection."""
    async with transport(_one("/x", Stall())) as exchange:
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as group:

                async def cancel_once_it_arrived() -> None:
                    await eventually(lambda: len(exchange.peer.arrivals) == 1)
                    scope.cancel()

                group.start_soon(cancel_once_it_arrived)
                async with exchange.transport.send(_get(exchange.url("main", "/x"))):
                    pass
        assert scope.cancelled_caught
        await eventually(
            lambda: (
                [record.closed_by for record in exchange.peer.connections]
                == [Closer.CLIENT]
            )
        )


async def test_a_response_read_whole_keeps_its_connection(
    transport: OpenTransport,
) -> None:
    """Two requests in turn share one kept-alive connection."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/a", (Reply(200, body=b"a"),)),
            Route("main", "GET", "/b", (Reply(200, body=b"b"),)),
        ),
    )
    async with transport(scenario) as exchange:
        await _fetch(exchange, _get(exchange.url("main", "/a")))
        await _fetch(exchange, _get(exchange.url("main", "/b")))
        assert [arrival.connection for arrival in exchange.peer.arrivals] == [0, 0]
        assert len(exchange.peer.connections) == 1

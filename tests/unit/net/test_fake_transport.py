# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the in-memory transport of the tests, `fakes.transport`.

The contract suite holds the fake to everything every transport does. These
tests cover what is the fake's own: its ports, its pool of kept-alive
connections, its clock, and the faults that have no settled error. They also
cover how it maps the server's stalls and ends onto the errors that a real
connection would meet.
"""

from datetime import UTC, datetime

import anyio
import pytest
from exact_errors import raises_exactly

import provsnap
from fakes.clock import FakeClock
from fakes.transport import (
    DEFAULT_CONTACT,
    FIRST_PORT,
    FakeTransport,
    UnsettledFaultError,
    fake_ports,
    user_agent,
)
from fault.harness import origins_of, policy_table
from fault.scenarios import (
    LOCALHOST,
    DateAfter,
    Drop,
    End,
    File,
    Framing,
    OnConnect,
    Origin,
    Phase,
    Proxy,
    Reply,
    Route,
    Scenario,
    Stall,
    Trickle,
    retry_after,
)
from fault.server import Closer, Handshake
from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    ConnectFailedError,
    EncodingRefusedError,
    PhaseTimeoutError,
    ProtocolError,
)
from provsnap._net.policy import Numbers, Timeouts
from provsnap._net.urls import UrlOrigin
from provsnap._ports import (
    ContentEncoding,
    Credential,
    Headers,
    Method,
    Request,
    ResponseClass,
)

pytestmark = pytest.mark.anyio

SHORT = Numbers(timeouts=Timeouts(connect=0.01, read=0.01, write=0.01, pool=0.01))


def _scenario(*routes: Route, origin: Origin | None = None) -> Scenario:
    return Scenario(origins=(origin or Origin("main"),), routes=routes)


def _fake(scenario: Scenario, *, api: tuple[str, ...] = ()) -> FakeTransport:
    ports = fake_ports(scenario)
    origins = origins_of(
        {origin.name: ports[origin.name] for origin in scenario.origins}
    )
    return FakeTransport(
        scenario, ports=ports, policies=policy_table(origins, api=api, numbers=SHORT)
    )


def _get(
    url: str, *, credential: Credential | None = None, headers: Headers | None = None
) -> Request:
    return Request(
        method=Method.GET,
        url=url,
        response_class=ResponseClass.FILE,
        headers=headers or Headers(),
        credential=credential,
    )


async def _read_into(fake: FakeTransport, request: Request, into: bytearray) -> None:
    async with fake.send(request) as response:
        async for piece in response.body:
            into += piece


async def _read(fake: FakeTransport, request: Request) -> bytes:
    async with fake.send(request) as response:
        return b"".join([piece async for piece in response.body])


def test_the_fake_numbers_its_ports_and_identifies_itself() -> None:
    """Ports follow the scenario's names; the header carries the contact."""
    scenario = Scenario(origins=(Origin("b"), Origin("a")), proxies=(Proxy("p"),))
    assert fake_ports(scenario) == {
        "b": FIRST_PORT,
        "a": FIRST_PORT + 1,
        "p": FIRST_PORT + 2,
    }
    fake = FakeTransport(scenario)
    assert fake.origin("a") == UrlOrigin(LOCALHOST, FIRST_PORT + 1)
    assert fake.url("a", "/x") == f"https://localhost:{FIRST_PORT + 1}/x"
    assert fake.ports == fake_ports(scenario)
    assert user_agent() == (
        f"provsnap/{provsnap.__version__}"
        f" (+https://github.com/scienting/provsnap; {DEFAULT_CONTACT})"
    )


@pytest.mark.parametrize("contact", ["", "a" * 129, "me (lab)", "a;b", "a\\b", "é"])
def test_a_contact_outside_its_grammar_is_misuse(contact: str) -> None:
    """It could not be a header comment."""
    with raises_exactly(
        InternalError,
        "the contact must be 1 to 128 printable ASCII characters with no"
        " parenthesis, semicolon, or backslash",
    ):
        FakeTransport(_scenario(), contact=contact)


async def test_a_credential_as_the_identifying_header_is_misuse() -> None:
    """The transport writes that header itself, whatever its case."""
    fake = _fake(_scenario(Route("main", "GET", "/x", (Reply(200),))))
    credential = Credential(fake.origin("main"), "user-AGENT", "secret")
    with raises_exactly(
        InternalError,
        "a credential may not be sent as the identifying header, which the"
        " transport sets",
    ):
        await _read(fake, _get(fake.url("main", "/x"), credential=credential))
    assert fake.connections == ()


async def test_each_new_connection_takes_the_origin_s_next_behavior() -> None:
    """A kept connection is reused, so the behaviors count new ones alone."""
    origin = Origin("main", connections=(OnConnect.RESET, OnConnect.SERVE))
    route = Route("main", "GET", "/x", (Reply(200, body=b"a"),))
    closing = Route("main", "GET", "/close", (Reply(200, end=End.CLOSE),))
    fake = _fake(_scenario(route, closing, origin=origin))
    url = fake.url("main", "/x")
    with raises_exactly(
        ConnectFailedError, f'could not connect to {fake.origin("main")} for "{url}"'
    ):
        await _read(fake, _get(url))
    assert await _read(fake, _get(url)) == b"a"
    assert await _read(fake, _get(url)) == b"a"
    await _read(fake, _get(fake.url("main", "/close")))
    await _read(fake, _get(url))
    assert [a.connection for a in fake.arrivals] == [1, 1, 1, 2]
    assert [(c.handshake, c.closed_by) for c in fake.connections] == [
        (Handshake.NONE, Closer.SERVER),
        (Handshake.DONE, Closer.SERVER),
        (Handshake.DONE, None),
    ]


async def test_a_response_left_unread_closes_its_connection() -> None:
    """Only a body read to its end leaves its connection for the next request."""
    fake = _fake(_scenario(Route("main", "GET", "/x", (Reply(200, body=b"abc"),))))
    async with fake.send(_get(fake.url("main", "/x"))):
        pass
    await _read(fake, _get(fake.url("main", "/x")))
    assert [c.closed_by for c in fake.connections] == [Closer.CLIENT, None]


async def test_an_allowed_origin_that_the_scenario_lacks_refuses_connections() -> None:
    """Nothing listens there."""
    scenario = _scenario()
    other = UrlOrigin(LOCALHOST, 9)
    fake = FakeTransport(scenario, allowed=[other])
    url = f"{other}/x"
    with raises_exactly(
        ConnectFailedError, f'could not connect to {other} for "{url}"'
    ):
        await _read(fake, _get(url))


async def test_an_unread_body_whose_phase_the_machine_decides_is_unsettled() -> None:
    """Between what socket buffers surely take and surely do not, no answer."""
    scenario = _scenario(Route("main", "POST", "/q", (Stall(Phase.REQUEST_BODY),)))
    fake = _fake(scenario)
    url = fake.url("main", "/q")
    for size in (64 * 1024 + 1, 2 * 1024 * 1024, 64 * 1024 * 1024 - 1):
        request = Request(
            method=Method.POST,
            url=url,
            response_class=ResponseClass.API,
            body=bytes(size),
        )
        with pytest.raises(UnsettledFaultError) as caught:
            await _read(fake, request)
        assert str(caught.value) == (
            "no typed error is settled for a request body from 64 KiB to 64 MiB that"
            " the server never reads, whose stall may come in the write phase or the"
            f" read phase, at {url}"
        )
    assert [c.closed_by for c in fake.connections] == [Closer.CLIENT] * 3


@pytest.mark.parametrize(
    ("size", "phase"), [(64 * 1024, "read"), (64 * 1024 * 1024, "write")]
)
async def test_an_unread_request_body_stalls_by_its_size(size: int, phase: str) -> None:
    """A body that socket buffers would hold stalls the read, a larger one the write."""
    scenario = _scenario(Route("main", "POST", "/q", (Stall(Phase.REQUEST_BODY),)))
    fake = _fake(scenario)
    url = fake.url("main", "/q")
    request = Request(
        method=Method.POST, url=url, response_class=ResponseClass.API, body=bytes(size)
    )
    with raises_exactly(PhaseTimeoutError, f'the {phase} timeout passed for "{url}"'):
        await _read(fake, request)
    (arrival,) = fake.arrivals
    assert (arrival.body, arrival.body_read) == (b"", False)
    assert fake.connections[0].closed_by is Closer.CLIENT


async def test_a_connection_that_ends_without_a_whole_response_is_broken() -> None:
    """A drop before the head, and a reset that ends a body with no length.

    The connection that a drop ends is the server's, and the one that a broken
    body leaves is the client's to close.
    """
    scenario = _scenario(
        Route("main", "GET", "/drop", (Drop(),)),
        Route(
            "main",
            "GET",
            "/reset",
            (Reply(200, body=b"ab", framing=Framing.CLOSE, end=End.RESET),),
        ),
    )
    fake = _fake(scenario)
    url = fake.url("main", "/drop")
    with raises_exactly(
        ProtocolError, f'the response to "{url}" broke the HTTP protocol'
    ):
        await _read(fake, _get(url))
    received = bytearray()
    url = fake.url("main", "/reset")
    with raises_exactly(
        ProtocolError, f'the response to "{url}" broke the HTTP protocol'
    ):
        await _read_into(fake, _get(url), received)
    assert bytes(received) == b"ab"
    assert [c.closed_by for c in fake.connections] == [Closer.SERVER, Closer.CLIENT]


async def test_a_body_cut_short_on_a_kept_connection_waits_for_the_rest() -> None:
    """The server keeps the connection and sends nothing, so the read times out."""
    reply = Reply(200, body=b"abcd", send=2, end=End.KEEP)
    fake = _fake(_scenario(Route("main", "GET", "/x", (reply,))))
    url = fake.url("main", "/x")
    received = bytearray()
    with raises_exactly(PhaseTimeoutError, f'the read timeout passed for "{url}"'):
        await _read_into(fake, _get(url), received)
    assert bytes(received) == b"ab"
    assert fake.connections[0].closed_by is Closer.CLIENT


async def test_a_trickle_framed_by_a_length_ends_at_it() -> None:
    """The fake ends the body where the server does, and the server closes."""
    trickle = Trickle(interval=0.001, framing=Framing.LENGTH, declared_length=3)
    fake = _fake(_scenario(Route("main", "GET", "/x", (trickle,))))
    assert await _read(fake, _get(fake.url("main", "/x"))) == b"..."
    assert fake.arrivals[0].body_sent == 3
    assert fake.connections[0].closed_by is Closer.SERVER


async def test_a_reset_after_a_whole_file_is_refused() -> None:
    """The step's reading refuses it, and the fake ends the connection."""
    scenario = _scenario(
        Route("main", "GET", "/f", (File(b"0123", send=4, end=End.RESET),))
    )
    fake = _fake(scenario)
    with pytest.raises(ValueError, match=r"^a reset after a whole response may"):
        await _read(fake, _get(fake.url("main", "/f")))
    assert fake.connections[0].closed_by is Closer.SERVER


async def test_a_body_held_open_after_its_bytes_times_out() -> None:
    """A body that ends with the connection, which never ends."""
    reply = Reply(200, body=b"ab", framing=Framing.CLOSE, end=End.HOLD)
    fake = _fake(_scenario(Route("main", "GET", "/x", (reply,))))
    url = fake.url("main", "/x")
    received = bytearray()
    with raises_exactly(PhaseTimeoutError, f'the read timeout passed for "{url}"'):
        async with fake.send(_get(url)) as response:
            async for piece in response.body:
                received += piece
    assert bytes(received) == b"ab"
    assert fake.arrivals[0].body_sent == 2


async def test_a_body_longer_than_declared_is_read_as_far_as_declared() -> None:
    """The extra bytes never reach the response, and the connection is not kept."""
    reply = Reply(200, body=b"abcdef", declared_length=3)
    fake = _fake(_scenario(Route("main", "GET", "/x", (reply,))))
    assert await _read(fake, _get(fake.url("main", "/x"))) == b"abc"
    assert fake.connections[0].closed_by is Closer.SERVER


async def test_a_chunked_body_cut_short_is_broken() -> None:
    """Its last chunk never comes."""
    reply = Reply(200, body=b"abcdef", framing=Framing.CHUNKED, chunk=2, send=4)
    fake = _fake(_scenario(Route("main", "GET", "/x", (reply,))))
    url = fake.url("main", "/x")
    with raises_exactly(
        ProtocolError, f'the response to "{url}" broke the HTTP protocol'
    ):
        await _read(fake, _get(url))


async def test_a_trickle_yields_a_byte_at_a_time_until_canceled() -> None:
    """It never ends of itself."""
    fake = _fake(_scenario(Route("main", "GET", "/x", (Trickle(interval=0.001),))))
    received = bytearray()
    with anyio.CancelScope() as scope:
        async with fake.send(_get(fake.url("main", "/x"))) as response:
            async for piece in response.body:
                received += piece
                if len(received) == 3:
                    scope.cancel()
    assert bytes(received) == b"..."
    assert fake.arrivals[0].body_sent == 3
    assert fake.connections[0].closed_by is Closer.CLIENT


async def test_the_fake_stamps_and_renders_with_its_clock() -> None:
    """Arrival times and `DateAfter` follow the clock it was given."""
    clock = FakeClock(monotonic=7.0, wall=datetime(2026, 3, 1, tzinfo=UTC))
    scenario = _scenario(
        Route("main", "GET", "/x", (Reply(429, headers=(retry_after(DateAfter(5)),)),))
    )
    fake = FakeTransport(scenario, clock=clock)
    async with fake.send(_get(fake.url("main", "/x"))) as response:
        assert response.headers.get("Retry-After") == "Sun, 01 Mar 2026 00:00:05 GMT"
    assert fake.arrivals[0].time == 7.0
    assert fake.connections[0].time == 7.0


async def test_the_fake_checks_its_arrivals_as_the_server_does() -> None:
    """An unscripted request is answered with a 404 and fails the check."""
    fake = _fake(_scenario())
    async with fake.send(_get(fake.url("main", "/nowhere"))) as response:
        assert response.status == 404
    with pytest.raises(AssertionError) as caught:
        fake.check()
    assert str(caught.value) == (
        "the fake transport saw an unscripted GET /nowhere at main"
    )


@pytest.mark.parametrize(
    ("encodings", "encoding"),
    [
        ((), ContentEncoding.IDENTITY),
        (("GZIP",), ContentEncoding.GZIP),
        ((" gzip ",), ContentEncoding.GZIP),
        (("Identity",), ContentEncoding.IDENTITY),
    ],
)
async def test_content_encodings_are_compared_without_regard_to_case(
    encodings: tuple[str, ...], encoding: ContentEncoding
) -> None:
    """RFC 9110 reads a content encoding without regard to case."""
    headers = tuple(("Content-Encoding", value) for value in encodings)
    scenario = _scenario(Route("main", "GET", "/x", (Reply(200, headers=headers),)))
    fake = _fake(scenario, api=("main",))
    request = Request(
        method=Method.GET, url=fake.url("main", "/x"), response_class=ResponseClass.API
    )
    async with fake.send(request) as response:
        assert response.content_encoding is encoding


async def test_two_content_encodings_are_never_one_that_was_asked_for() -> None:
    """A list of encodings, even of `gzip` twice, is refused."""
    headers = (("Content-Encoding", "gzip"), ("Content-Encoding", "gzip"))
    scenario = _scenario(Route("main", "GET", "/x", (Reply(200, headers=headers),)))
    fake = _fake(scenario, api=("main",))
    url = fake.url("main", "/x")
    request = Request(method=Method.GET, url=url, response_class=ResponseClass.API)
    message = f'the response to "{url}" has a content encoding that was not asked for'
    with raises_exactly(EncodingRefusedError, message):
        async with fake.send(request):
            pass


async def test_a_post_without_a_body_declares_none() -> None:
    """A POST always states its length, which may be zero."""
    scenario = _scenario(Route("main", "POST", "/q", (Reply(200),)))
    fake = _fake(scenario)
    request = Request(
        method=Method.POST, url=fake.url("main", "/q"), response_class=ResponseClass.API
    )
    await _read(fake, request)
    assert fake.arrivals[0].header("Content-Length") == "0"
    assert fake.arrivals[0].headers[-1] == ("Content-Length", "0")
    assert Headers(fake.arrivals[0].headers).get("Accept-Encoding") == "identity"


async def test_a_file_answers_ranges_as_the_server_does() -> None:
    """The fake reads a `File` with the server's one reading."""
    scenario = _scenario(Route("main", "GET", "/f", (File(b"0123456789", etag='"v"'),)))
    fake = _fake(scenario)
    request = _get(fake.url("main", "/f"), headers=Headers((("Range", "bytes=4-"),)))
    async with fake.send(request) as response:
        assert response.status == 206
        assert response.headers.get("Content-Range") == "bytes 4-9/10"
        assert b"".join([piece async for piece in response.body]) == b"456789"

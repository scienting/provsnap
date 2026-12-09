# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the fault server, `fault.server`, through a client of its own.

The client here is the standard library's raw TLS sockets, with a small
reader of responses. These tests show what the server puts on the wire for
each kind of step and each behavior on connecting, and what its log
records. They also show that its proxy tunnels, and that closing it ends
every thread, even in the middle of a stall. What each step means is pinned
by the tests of `fault.scenarios`; here it is shown to be sent.

A socket timeout guards each client against a defect that would hang the
test. Where a test shows that something never comes, it waits on what the
server's own log records, or on a read that no byte ends.
"""

import contextlib
import json
import os
import socket
import ssl
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fault.harness import StartChildServer, StartServer
from fault.scenarios import (
    LOCALHOST,
    DateAfter,
    Drop,
    End,
    File,
    Framing,
    Incoming,
    OnConnect,
    Origin,
    OriginUrl,
    Phase,
    Proxy,
    Raw,
    Reply,
    Route,
    Scenario,
    Stall,
    Tls,
    Trickle,
    retry_after,
    strong_etag,
)
from fault.server import (
    TESTS_ROOT,
    ArrivalLog,
    Certificates,
    Closer,
    FaultServer,
    Handshake,
    LogSnapshot,
    child_server_environment,
    environment_with_paths,
    installs_the_guard,
    make_certificates,
)

GUARD = 10.0
"""The socket timeout that turns a hang of a defect into a failure."""


class _Stamps:
    """A clock whose time a test sets."""

    def __init__(self, now: float) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


@contextmanager
def _tls(
    certificates: Certificates,
    port: int,
    *,
    address: str = LOCALHOST,
    family: socket.AddressFamily = socket.AF_UNSPEC,
) -> Generator[ssl.SSLSocket]:
    context = ssl.create_default_context(cafile=certificates.authority)
    if family is socket.AF_UNSPEC:
        raw = socket.create_connection((address, port), timeout=GUARD)
    else:
        raw = socket.socket(family, socket.SOCK_STREAM)
        raw.settimeout(GUARD)
        raw.connect((address, port))
    with raw, context.wrap_socket(raw, server_hostname=LOCALHOST) as sock:
        yield sock


@contextmanager
def _started(server: FaultServer) -> Generator[FaultServer]:
    # Started and closed, without the check that leaving the server's own
    # context runs, for the tests of that check.
    server.start()
    try:
        yield server
    finally:
        server.close()


def _handshake(certificates: Certificates, port: int) -> None:
    with _tls(certificates, port):
        pass


def _request(
    method: str = "GET",
    target: str = "/x",
    headers: tuple[tuple[str, str], ...] = (),
    body: bytes = b"",
) -> bytes:
    lines = [
        f"{method} {target} HTTP/1.1",
        "Host: localhost",
        *(f"{n}: {v}" for n, v in headers),
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def _until_end(sock: socket.socket) -> bytes:
    # The socket timeout ends a silence; the deadline ends bytes that keep
    # coming, so a body that never ends fails the test and does not hang it.
    deadline = time.monotonic() + GUARD
    data = bytearray()
    while chunk := sock.recv(65536):
        data += chunk
        if time.monotonic() > deadline:
            msg = f"the connection still sent bytes after {GUARD} s"
            raise AssertionError(msg)
    return bytes(data)


def _until_end_or_reset(sock: socket.socket) -> bytes:
    # Over TLS a reset may read as an end, since the server never sends a
    # closing alert, and it discards whatever the client had not read yet.
    deadline = time.monotonic() + GUARD
    data = bytearray()
    with contextlib.suppress(ConnectionResetError):
        while chunk := sock.recv(65536):
            data += chunk
            if time.monotonic() > deadline:
                msg = f"the connection still sent bytes after {GUARD} s"
                raise AssertionError(msg)
    return bytes(data)


class _Response:
    """A response read off a socket, with no buffered file that keeps it open."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buffer = bytearray()
        lines = self._until(b"\r\n\r\n").decode("latin-1").split("\r\n")
        self.status = int(lines[0].split(" ")[1])
        self.headers = [line.split(": ", 1) for line in lines[1:] if line]

    def _fill(self) -> bool:
        data = self._sock.recv(65536)
        self._buffer += data
        return bool(data)

    def _until(self, marker: bytes) -> bytes:
        while (end := self._buffer.find(marker)) < 0:
            if not self._fill():
                msg = "the connection ended early"
                raise EOFError(msg)
        found = bytes(self._buffer[: end + len(marker)])
        del self._buffer[: end + len(marker)]
        return found

    def getheader(self, name: str) -> str | None:
        return next((v for n, v in self.headers if n.lower() == name.lower()), None)

    def read(self, count: int | None = None) -> bytes:
        if count is None:
            length = self.getheader("Content-Length")
            if self.getheader("Transfer-Encoding") == "chunked":
                return self._chunks()
            if length is None:
                while self._fill():
                    pass
                count = len(self._buffer)
            else:
                count = int(length)
        while len(self._buffer) < count and self._fill():
            pass
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def _chunks(self) -> bytes:
        body = bytearray()
        while size := int(self._until(b"\r\n")[:-2], 16):
            body += self.read(size)
            self._until(b"\r\n")
        self._until(b"\r\n")
        return bytes(body)


def _response(sock: socket.socket) -> _Response:
    return _Response(sock)


def _silent_raw(sock: socket.socket) -> bool:
    # No byte and no end come within a short wait.
    sock.settimeout(0.2)
    try:
        sock.recv(1)
    except TimeoutError:
        return True
    finally:
        sock.settimeout(GUARD)
    return False


def _silent(sock: ssl.SSLSocket) -> bool:
    # Over TLS 1.3 the server's session tickets make the socket readable, so
    # the check reads: no application byte comes within a short wait.
    sock.settimeout(0.2)
    try:
        sock.recv(1)
    except TimeoutError:
        return True
    finally:
        sock.settimeout(GUARD)
    return False


def _one(
    step: Reply | File | Trickle | Stall | Drop | Raw, target: str = "/x"
) -> Scenario:
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", target, (step,)),)
    )


def _closed_by(server: FaultServer, closer: Closer, connection: int = 0) -> bool:
    return server.wait_until(
        lambda: (
            len(server.connections) > connection
            and server.connections[connection].closed_by is closer
        )
    )


# Certificates and listening


def test_the_certificates_verify_as_their_names_say(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The test authority's `localhost` passes; another name or authority fails."""
    scenario = Scenario(
        origins=(
            Origin("good"),
            Origin("named", tls=Tls.WRONG_NAME),
            Origin("stranger", tls=Tls.UNTRUSTED),
        )
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("good")) as sock:
        assert sock.version() in {"TLSv1.2", "TLSv1.3"}
        assert sock.selected_alpn_protocol() is None
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
        _handshake(fault_certificates, server.port("named"))
    with pytest.raises(ssl.SSLCertVerificationError, match="local issuer"):
        _handshake(fault_certificates, server.port("stranger"))
    # A client finishes its handshake before the server logs that it did, so
    # the log is read once the server has recorded the end of each one.
    for connection in (0, 1, 2):
        assert _closed_by(server, Closer.CLIENT, connection)
    assert [(c.origin, c.handshake, c.requests) for c in server.connections] == [
        ("good", Handshake.DONE, 0),
        ("named", Handshake.FAILED, 0),
        ("stranger", Handshake.FAILED, 0),
    ]


def test_the_authority_is_trusted_through_a_directory_too(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The directory holds the authority under its hash, as `SSL_CERT_DIR` reads it."""
    server = fault_server(Scenario(origins=(Origin("main"),)))
    context = ssl.create_default_context(capath=fault_certificates.authority_directory)
    with (
        socket.create_connection(
            (LOCALHOST, server.port("main")), timeout=GUARD
        ) as raw,
        context.wrap_socket(raw, server_hostname=LOCALHOST) as sock,
    ):
        assert sock.version() is not None
    assert [
        path.suffix for path in fault_certificates.authority_directory.iterdir()
    ] == [".0"]


def test_certificates_need_openssl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the program on the path, no certificate is made."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(
        RuntimeError, match=r"^making the fault server's certificates needs"
    ):
        make_certificates(tmp_path)


def test_an_origin_listens_on_each_loopback_address(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Either address of `localhost` reaches the same origin."""
    scenario = Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (Reply(200),)),)
    )
    server = fault_server(scenario)
    addresses = [("127.0.0.1", socket.AF_INET)]
    if socket.has_ipv6 and any(
        info[0] is socket.AF_INET6 for info in socket.getaddrinfo(LOCALHOST, None)
    ):
        addresses.append(("::1", socket.AF_INET6))
    for address, family in addresses:
        with _tls(
            fault_certificates, server.port("main"), address=address, family=family
        ) as sock:
            sock.sendall(_request())
            assert _response(sock).status == 200
    assert len(server.arrivals) == len(addresses)


# Replies and the log


def test_a_reply_is_sent_as_scripted_and_logged(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The exact bytes on the wire, and every field of the arrival."""
    stamps = _Stamps(12.5)
    reply = Reply(201, headers=(("X-A", "1"), ("x-a", "2")), body=b"hello")
    server = fault_server(_one(reply, "/x?y=1"), clock=stamps)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request(target="/x?y=1", headers=(("User-Agent", "test"),)))
        expected = (
            b"HTTP/1.1 201 Created\r\nX-A: 1\r\nx-a: 2\r\nContent-Length: 5\r\n\r\n"
            b"hello"
        )
        received = b""
        while len(received) < len(expected):
            received += sock.recv(1000)
        assert received == expected
        stamps.now = 20.0
    assert _closed_by(server, Closer.CLIENT)
    (arrival,) = server.arrivals
    assert arrival.seq == 0
    assert arrival.time == 12.5
    assert (arrival.connection, arrival.origin, arrival.method, arrival.target) == (
        0,
        "main",
        "GET",
        "/x?y=1",
    )
    assert arrival.headers == (("Host", "localhost"), ("User-Agent", "test"))
    assert arrival.header_set() == {("host", "localhost"), ("user-agent", "test")}
    assert arrival.header("user-agent") == "test"
    assert (arrival.body, arrival.body_read, arrival.body_sent) == (b"", True, 5)
    assert (arrival.scripted, arrival.route, arrival.step) == (True, 0, 0)
    (connection,) = server.connections
    assert (connection.time, connection.handshake, connection.requests) == (
        12.5,
        Handshake.DONE,
        1,
    )
    assert server.at("main") == (arrival,)


def test_steps_answer_in_order_on_one_kept_connection(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Each arrival takes the next step, and the last one repeats."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (Reply(503), Reply(200, body=b"ok"))),),
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("main")) as sock:
        statuses = []
        for _ in range(3):
            sock.sendall(_request())
            response = _response(sock)
            response.read()
            statuses.append(response.status)
    assert statuses == [503, 200, 200]
    assert [(a.connection, a.step) for a in server.arrivals] == [(0, 0), (0, 1), (0, 1)]
    assert [a.seq for a in server.arrivals] == [0, 1, 2]
    assert server.connections[0].requests == 3


def test_an_unscripted_request_gets_a_404_and_fails_the_check(
    fault_certificates: Certificates,
) -> None:
    """Past a route that does not repeat, or on no route at all."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (Reply(200),), repeat=False),),
    )
    server = FaultServer(scenario, fault_certificates)
    statuses = []
    with _started(server), _tls(fault_certificates, server.port("main")) as sock:
        for target in ("/x", "/x", "/y"):
            sock.sendall(_request(target=target))
            response = _response(sock)
            response.read()
            statuses.append(response.status)
    assert statuses == [200, 404, 404]
    with pytest.raises(AssertionError) as caught:
        server.check()
    assert str(caught.value) == (
        "the fault server saw an unscripted GET /x at main;"
        " an unscripted GET /y at main"
    )
    assert [arrival.scripted for arrival in server.arrivals] == [True, False, False]


def test_a_request_body_is_read_by_its_length_or_its_chunks(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The log holds the body as received, after the chunks are joined."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "POST", "/q", (Reply(200),)),),
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request("POST", "/q", (("Content-Length", "5"),), b"hello"))
        _response(sock).read()
        chunked = b"3;ext=1\r\nabc\r\n2\r\nde\r\n0\r\nTrailer: x\r\n\r\n"
        sock.sendall(
            _request("POST", "/q", (("Transfer-Encoding", "chunked"),), chunked)
        )
        _response(sock).read()
    assert [arrival.body for arrival in server.arrivals] == [b"hello", b"abcde"]


def test_an_arrival_is_logged_when_its_head_arrives(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Numbered and stamped then; its body is added once it has been read."""
    stamps = _Stamps(1.0)
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "POST", "/q", (Reply(200),)),),
    )
    server = fault_server(scenario, clock=stamps)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request("POST", "/q", (("Content-Length", "10"),), b"01234"))
        assert server.wait_until(lambda: len(server.arrivals) == 1)
        (arrival,) = server.arrivals
        assert (arrival.seq, arrival.time, arrival.body_read) == (0, 1.0, False)
        stamps.now = 2.0
        sock.sendall(b"56789")
        assert _response(sock).status == 200
    (arrival,) = server.arrivals
    assert (arrival.time, arrival.body, arrival.body_read) == (1.0, b"0123456789", True)


def test_a_trickle_framed_by_a_length_ends_there(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The server sends the declared bytes, one at a time, and closes."""
    trickle = Trickle(interval=0.001, framing=Framing.LENGTH, declared_length=5)
    server = fault_server(_one(trickle))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _until_end(sock) == (
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n....."
        )
    assert server.arrivals[0].body_sent == 5
    assert _closed_by(server, Closer.SERVER)


def test_a_head_request_to_a_trickle_gets_its_head_alone(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """No byte follows the head, and the server closes the connection."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "HEAD", "/x", (Trickle(interval=0.001),)),),
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request("HEAD"))
        assert _until_end(sock) == b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
    assert server.arrivals[0].body_sent == 0


def test_a_stop_before_the_first_byte_is_the_server_s_end(
    fault_certificates: Certificates,
) -> None:
    """A connection waiting to be reset that the stop ends is logged as ended by it.

    The client stays connected until the server has stopped, so the stop is
    the only end the server can see.
    """
    scenario = Scenario(origins=(Origin("main", connections=(OnConnect.CLOSE,)),))
    server = FaultServer(scenario, fault_certificates)
    with _started(server):
        port = server.port("main")
        with socket.create_connection((LOCALHOST, port), timeout=GUARD):
            assert server.wait_until(lambda: len(server.connections) == 1)
            server.close()
    assert server.connections[0].closed_by is Closer.SERVER


def test_a_chunked_reply_is_sent_in_its_chunks(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Each piece is one chunk, and a last chunk of no bytes ends the body."""
    reply = Reply(200, body=b"hello", framing=Framing.CHUNKED, chunk=2, end=End.CLOSE)
    server = fault_server(_one(reply))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _until_end(sock) == (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n2\r\nhe\r\n2\r\nll\r\n1\r\no\r\n0\r\n\r\n"
        )
    assert server.arrivals[0].body_sent == 5


def test_a_body_that_ends_with_the_connection(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """No length: the server closes the connection after the body."""
    server = fault_server(_one(Reply(200, body=b"hello", framing=Framing.CLOSE)))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _until_end(sock) == b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nhello"
    assert _closed_by(server, Closer.SERVER)


def test_a_body_cut_short_ends_with_a_close_or_a_reset(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The head declares five bytes; three follow, then the end or a reset."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route("main", "GET", "/closed", (Reply(200, body=b"hello", send=3),)),
            Route(
                "main",
                "GET",
                "/reset",
                (Reply(200, body=b"hello", send=3, end=End.RESET),),
            ),
        ),
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request(target="/closed"))
        assert _until_end(sock) == (
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhel"
        )
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request(target="/reset"))
        assert server.wait_until(
            lambda: (
                len(server.connections) == 2
                and server.connections[1].closed_by is not None
            )
        )
        received = _until_end_or_reset(sock)
        sent = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhel"
        assert sent.startswith(received)
    assert [arrival.body_sent for arrival in server.arrivals] == [3, 3]
    assert [record.closed_by for record in server.connections] == [Closer.SERVER] * 2


def test_a_held_connection_sends_nothing_more_until_the_client_closes(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A body with no length that never ends, until the client gives up."""
    reply = Reply(200, body=b"hello", framing=Framing.CLOSE, end=End.HOLD)
    server = fault_server(_one(reply))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        response = _response(sock)
        assert response.read(5) == b"hello"
        assert server.connections[0].closed_by is None
        assert _silent(sock)
    assert _closed_by(server, Closer.CLIENT)


def test_a_stalled_request_is_logged_and_never_answered(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The request arrives whole; no byte comes back until the client closes."""
    server = fault_server(_one(Stall()))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert server.wait_until(lambda: len(server.arrivals) == 1)
        assert _silent(sock)
    assert _closed_by(server, Closer.CLIENT)
    assert server.arrivals[0].body_read


def test_a_request_body_that_is_never_read_stalls_its_writer(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The head is read, the body never is, so a large body cannot be written."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "POST", "/q", (Stall(Phase.REQUEST_BODY),)),),
    )
    server = fault_server(scenario)
    size = 64 * 1024 * 1024
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request("POST", "/q", (("Content-Length", str(size)),)))
        assert server.wait_until(lambda: len(server.arrivals) == 1)
        sock.settimeout(0.5)
        with pytest.raises(TimeoutError):
            sock.sendall(bytes(size))
    (arrival,) = server.arrivals
    assert (arrival.body, arrival.body_read) == (b"", False)


def test_a_trickle_sends_one_byte_at_a_time_without_end(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Bytes keep coming, each `.`, until the client closes."""
    server = fault_server(_one(Trickle(interval=0.01)))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        response = _response(sock)
        assert response.getheader("Connection") == "close"
        assert response.read(5) == b"....."
    assert _closed_by(server, Closer.CLIENT)
    assert server.arrivals[0].body_sent >= 5


@pytest.mark.parametrize("reset", [True, False])
def test_a_dropped_request_gets_no_answer(
    fault_server: StartServer, fault_certificates: Certificates, *, reset: bool
) -> None:
    """The request is read, then the connection is reset or closed."""
    server = fault_server(_one(Drop(reset=reset)))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _closed_by(server, Closer.SERVER)
        assert _until_end_or_reset(sock) == b""
    assert len(server.arrivals) == 1


def test_raw_bytes_are_sent_as_they_are(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Then the connection closes."""
    server = fault_server(_one(Raw(b"NOT HTTP\r\n\r\n")))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _until_end(sock) == b"NOT HTTP\r\n\r\n"


def test_a_file_answers_a_resume_over_the_wire(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A whole file cut short, then the range that resumes it."""
    content = bytes(range(100))
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(
            Route(
                "main",
                "GET",
                "/f",
                (
                    File(content, etag=strong_etag("v1"), send=40),
                    File(content, etag=strong_etag("v1")),
                ),
            ),
        ),
    )
    server = fault_server(scenario)
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request(target="/f"))
        response = _response(sock)
        assert response.status == 200
        assert response.read(40) == content[:40]
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(
            _request(
                target="/f", headers=(("Range", "bytes=40-"), ("If-Range", '"v1"'))
            )
        )
        response = _response(sock)
        assert (response.status, response.read()) == (206, content[40:])
        assert response.getheader("Content-Range") == "bytes 40-99/100"
    # The server counts the bytes of a body after it has sent them, so the
    # counts are read once it has ended both connections.
    assert server.wait_until(
        lambda: (
            [record.closed_by for record in server.connections]
            == [Closer.SERVER, Closer.CLIENT]
        )
    )
    assert [a.body_sent for a in server.arrivals] == [40, 60]


# Behaviors on connecting


def test_what_an_origin_does_on_connecting(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A stall, a reset, and a close, one connection each, then service."""
    scenario = Scenario(
        origins=(
            Origin(
                "main",
                connections=(OnConnect.STALL, OnConnect.RESET, OnConnect.CLOSE),
            ),
            Origin("deaf", listening=False),
        ),
        routes=(Route("main", "GET", "/x", (Reply(200),)),),
    )
    server = fault_server(scenario)
    port = server.port("main")
    raw = socket.create_connection((LOCALHOST, port), timeout=0.3)
    context = ssl.create_default_context(cafile=fault_certificates.authority)
    with (
        raw,
        pytest.raises(TimeoutError),
        context.wrap_socket(raw, server_hostname=LOCALHOST),
    ):
        pass
    assert _closed_by(server, Closer.CLIENT, 0)
    with pytest.raises((ConnectionResetError, ssl.SSLError)):
        _handshake(fault_certificates, port)
    with pytest.raises((ConnectionResetError, ssl.SSLError)):
        _handshake(fault_certificates, port)
    with _tls(fault_certificates, port) as sock:
        sock.sendall(_request())
        assert _response(sock).status == 200
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection((LOCALHOST, server.port("deaf")), timeout=GUARD)
    # A client meets a reset before the server logs it, so the log is read
    # once the server has recorded the end of each of the three.
    assert server.wait_until(
        lambda: all(record.closed_by for record in server.connections[:3])
    )
    assert [(c.handshake, c.closed_by) for c in server.connections[:3]] == [
        (Handshake.NONE, Closer.CLIENT),
        (Handshake.NONE, Closer.SERVER),
        (Handshake.NONE, Closer.SERVER),
    ]
    assert {c.origin for c in server.connections} == {"main"}


def test_a_reset_is_a_reset(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Below TLS, where the client can tell, a reset is not an end.

    It comes once the client's first byte has arrived, and not before.
    """
    del fault_certificates
    scenario = Scenario(origins=(Origin("main", connections=(OnConnect.RESET,)),))
    server = fault_server(scenario)
    with socket.create_connection(
        (LOCALHOST, server.port("main")), timeout=GUARD
    ) as raw:
        assert server.wait_until(lambda: len(server.connections) == 1)
        assert _silent_raw(raw)
        raw.sendall(b"\x16")
        assert _closed_by(server, Closer.SERVER)
        with pytest.raises(ConnectionResetError):
            raw.recv(1)


@pytest.mark.parametrize("behavior", [OnConnect.RESET, OnConnect.CLOSE])
def test_an_end_at_accept_is_one_failed_connection_every_time(
    fault_server: StartServer, fault_certificates: Certificates, behavior: OnConnect
) -> None:
    """A client never takes it for a refused connect and tries the other address.

    Each of 200 connects fails its handshake on the one connection it made,
    and the origin's next behavior serves the next client, not a retry.
    """
    tries = 200
    origin = Origin("main", connections=(behavior,) * tries)
    scenario = Scenario(
        origins=(origin,), routes=(Route("main", "GET", "/x", (Reply(200),)),)
    )
    server = fault_server(scenario)
    for _ in range(tries):
        with pytest.raises((ConnectionResetError, ssl.SSLError)):
            _handshake(fault_certificates, server.port("main"))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        assert _response(sock).status == 200
    assert server.wait_until(
        lambda: all(record.closed_by for record in server.connections[:tries])
    )
    assert [(c.handshake, c.closed_by) for c in server.connections[:tries]] == [
        (Handshake.NONE, Closer.SERVER)
    ] * tries
    assert len(server.connections) == tries + 1


def test_urls_and_dates_are_rendered_with_the_server_s_ports_and_clock(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A redirect to another origin, and a date ten seconds after the answer."""
    scenario = Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(
            Route(
                "main",
                "GET",
                "/x",
                (
                    Reply(
                        302,
                        headers=(
                            ("Location", OriginUrl("other", "/y")),
                            retry_after(DateAfter(10)),
                        ),
                    ),
                ),
            ),
        ),
    )
    server = fault_server(scenario, clock=_Stamps(0.0))
    with _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(_request())
        response = _response(sock)
        response.read()
    assert response.getheader("Location") == server.url("other", "/y")
    assert response.getheader("Retry-After") == "Thu, 01 Jan 2026 00:00:10 GMT"
    assert server.url("other", "/y") == f"https://localhost:{server.port('other')}/y"


# The proxy


def test_the_proxy_tunnels_to_an_origin(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The proxy logs the CONNECT with its credentials; the origin, the request."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (Reply(200, body=b"through"),)),),
        proxies=(Proxy("proxy", ("user", "p@ss word")),),
    )
    server = fault_server(scenario)
    assert server.proxy_url("proxy", ("user", "p@ss word")) == (
        f"http://user:p%40ss%20word@localhost:{server.port('proxy')}"
    )
    target = f"localhost:{server.port('main')}"
    authorization = "Basic dXNlcjpwQHNzIHdvcmQ="
    context = ssl.create_default_context(cafile=fault_certificates.authority)
    with socket.create_connection(
        (LOCALHOST, server.port("proxy")), timeout=GUARD
    ) as raw:
        raw.sendall(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
            f"Proxy-Authorization: {authorization}\r\n\r\n".encode()
        )
        reply = b""
        while not reply.endswith(b"\r\n\r\n"):
            reply += raw.recv(1)
        assert reply == b"HTTP/1.1 200 Connection established\r\n\r\n"
        with context.wrap_socket(raw, server_hostname=LOCALHOST) as sock:
            sock.sendall(_request())
            response = _response(sock)
            assert (response.status, response.read()) == (200, b"through")
    (connect,) = server.at("proxy")
    assert (connect.method, connect.target) == ("CONNECT", target)
    assert connect.header("Proxy-Authorization") == authorization
    assert server.at("main")[0].target == "/x"


@pytest.mark.parametrize(
    ("request_line", "headers", "status"),
    [
        ("GET http://localhost/ HTTP/1.1", "", b"405 Method Not Allowed"),
        ("CONNECT {main} HTTP/1.1", "", b"407 Proxy Authentication Required"),
        ("CONNECT {main} HTTP/1.1", "Proxy-Authorization: Basic eDp5\r\n", b"407"),
        (
            "CONNECT example.org:443 HTTP/1.1",
            "Proxy-Authorization: {token}\r\n",
            b"403 Forbidden",
        ),
    ],
)
def test_the_proxy_refuses_what_it_does_not_tunnel(
    fault_server: StartServer, request_line: str, headers: str, status: bytes
) -> None:
    """Any other method, wrong credentials, and a host beyond loopback."""
    scenario = Scenario(
        origins=(Origin("main"),), proxies=(Proxy("proxy", ("u", "p")),)
    )
    server = fault_server(scenario)
    fields = {"main": f"localhost:{server.port('main')}", "token": "Basic dTpw"}
    with socket.create_connection(
        (LOCALHOST, server.port("proxy")), timeout=GUARD
    ) as raw:
        raw.sendall(
            f"{request_line.format(**fields)}\r\n{headers.format(**fields)}\r\n".encode()
        )
        assert _until_end(raw).startswith(b"HTTP/1.1 " + status)
    assert server.at("main") == ()


# Stopping and failing


def test_closing_ends_every_thread_even_mid_stall(
    fault_certificates: Certificates,
) -> None:
    """Stalls, held bodies, trickles, and handshakes that never start all end."""
    scenario = Scenario(
        origins=(Origin("main"), Origin("mute", connections=(OnConnect.STALL,))),
        routes=(
            Route("main", "GET", "/stall", (Stall(),)),
            Route(
                "main",
                "GET",
                "/hold",
                (Reply(200, body=b"x" * 10, send=2, end=End.HOLD),),
            ),
            Route("main", "GET", "/trickle", (Trickle(interval=0.01),)),
            Route("main", "POST", "/body", (Stall(Phase.REQUEST_BODY),)),
        ),
    )
    before = set(threading.enumerate())
    server = FaultServer(scenario, fault_certificates)
    server.start()
    sockets: list[socket.socket] = []
    try:
        for method, target in (
            ("GET", "/stall"),
            ("GET", "/hold"),
            ("GET", "/trickle"),
            ("POST", "/body"),
        ):
            raw = socket.create_connection(
                (LOCALHOST, server.port("main")), timeout=GUARD
            )
            context = ssl.create_default_context(cafile=fault_certificates.authority)
            sock = context.wrap_socket(raw, server_hostname=LOCALHOST)
            sockets.append(sock)
            length = (("Content-Length", "100"),) if method == "POST" else ()
            sock.sendall(_request(method, target, length))
        sockets.append(
            socket.create_connection((LOCALHOST, server.port("mute")), timeout=GUARD)
        )
        assert server.wait_until(
            lambda: len(server.arrivals) == 4 and len(server.connections) == 5
        )
        server.close()
    finally:
        for sock in sockets:
            sock.close()
    assert set(threading.enumerate()) <= before
    assert {c.closed_by for c in server.connections} == {Closer.SERVER}
    server.check()
    server.close()


def test_a_request_that_does_not_parse_is_a_fault(
    fault_certificates: Certificates,
) -> None:
    """The server's check names it."""
    server = FaultServer(Scenario(origins=(Origin("main"),)), fault_certificates)
    with _started(server), _tls(fault_certificates, server.port("main")) as sock:
        sock.sendall(b"BROKEN\r\n\r\n")
        assert _until_end(sock) == b""
    with pytest.raises(AssertionError) as caught:
        server.check()
    assert str(caught.value) == (
        "the fault server saw main: a request line is not `method target HTTP/1.1`"
    )


def test_a_server_starts_once(fault_certificates: Certificates) -> None:
    """A second start is a defect in the test."""
    server = FaultServer(Scenario(origins=(Origin("main"),)), fault_certificates)
    with server, pytest.raises(RuntimeError, match=r"^a fault server starts once$"):
        server.start()
    unstarted = FaultServer(Scenario(origins=(Origin("main"),)), fault_certificates)
    unstarted.close()
    unstarted.check()


# The log


def test_the_log_reads_back_from_json() -> None:
    """A child's log reaches its parent whole."""
    log = ArrivalLog(_Stamps(1.5))
    connection = log.open("main")
    log.handshake(connection, Handshake.DONE)
    seq = log.arrive(
        connection,
        "main",
        Incoming("POST", "/q", (("Host", "localhost"),)),
        b"\x00body",
        scripted=True,
        route=2,
        step=1,
    )
    log.sent(seq, 7)
    log.arrive(connection, "main", Incoming("GET", "/", ()), None, scripted=False)
    log.close(connection, Closer.CLIENT)
    log.close(connection, Closer.SERVER)
    log.fault("a fault")
    snapshot = LogSnapshot.from_json(json.loads(json.dumps(log.to_json())))
    assert snapshot == LogSnapshot(log.arrivals, log.connections, ("a fault",))
    assert log.connections[0].closed_by is Closer.CLIENT
    assert log.unscripted == (log.arrivals[1],)
    assert log.wait_until(lambda: True, 0.0)
    assert not log.wait_until(lambda: False, 0.0)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("seq", "0", r"^the log holds '0' where a whole number belongs$"),
        ("time", True, r"^the log holds True where a time belongs$"),
        ("headers", "x", r"^the log's headers are not a list$"),
        ("headers", [["a"]], r"^a header in the log is not a name and a value$"),
    ],
)
def test_a_log_that_is_not_one_is_refused(
    field: str, value: object, message: str
) -> None:
    """A child that wrote something else is a defect, named as such."""
    log = ArrivalLog(_Stamps(0.0))
    log.arrive(log.open("main"), "main", Incoming("GET", "/", ()), b"", scripted=True)
    data = log.to_json()
    arrivals = data["arrivals"]
    assert isinstance(arrivals, list)
    arrivals[0][field] = value
    with pytest.raises(TypeError, match=message):
        LogSnapshot.from_json(json.loads(json.dumps(data)))


# The child process


def test_the_child_server_logs_with_the_system_clock(
    fault_child_server: StartChildServer, fault_certificates: Certificates
) -> None:
    """Its arrival times are the system's monotonic time, which processes share."""
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (Reply(200, body=b"child"),)),),
    )
    server = fault_child_server(scenario)
    before = time.monotonic()
    with _tls(fault_certificates, server.ports["main"]) as sock:
        sock.sendall(_request())
        response = _response(sock)
        assert (response.status, response.read()) == (200, b"child")
    after = time.monotonic()
    assert server.url("main", "/x") == f"https://localhost:{server.ports['main']}/x"
    with pytest.raises(
        RuntimeError, match=r"^a child server's log is read once it has ended$"
    ):
        _ = server.arrivals
    server.close()
    (arrival,) = server.arrivals
    assert before <= arrival.time <= after
    assert (arrival.target, arrival.body_sent) == ("/x", 5)
    # Which side the log names races the child's stop, so only that the
    # connection ended is sure.
    assert server.connections[0].closed_by is not None


def test_an_environment_with_paths_puts_them_before_the_inherited_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child's own paths come first, and the inherited path is kept after them."""
    monkeypatch.setenv("PYTHONPATH", "inherited")
    monkeypatch.setenv("PROVSNAP_TEST_VARIABLE", "kept")
    environment = environment_with_paths(Path("first"), Path("second"))
    assert environment["PYTHONPATH"] == os.pathsep.join(
        ["first", "second", "inherited"]
    )
    assert environment["PROVSNAP_TEST_VARIABLE"] == "kept"
    monkeypatch.delenv("PYTHONPATH")
    assert environment_with_paths(Path("first"))["PYTHONPATH"] == "first"


def test_the_child_server_installs_the_network_guard() -> None:
    """The child server keeps the session's path, which installs the guard."""
    assert installs_the_guard(child_server_environment())


def test_the_probe_sees_the_guard_that_a_replaced_path_drops() -> None:
    """A path that replaces the session's drops the guard, and the probe sees it."""
    assert installs_the_guard(os.environ)
    assert not installs_the_guard({**os.environ, "PYTHONPATH": str(TESTS_ROOT)})

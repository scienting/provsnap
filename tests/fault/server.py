# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fault-injection server: scripted HTTP/1.1 over TLS on loopback.

The server is the independent witness of what provsnap's transport, client,
and downloads send (ADR 0033). It is written on the standard library alone
and never imports provsnap or an HTTP library, so it cannot share a mistake
with the code it checks; the layering guard enforces that for this module
and for `fault.scenarios`, which it imports.

- Each origin of a `Scenario` is a listener on loopback that answers as
  `localhost`, so origins differ by port. It listens on 127.0.0.1 and, where
  the machine has it, on ::1 at the same port, so a client that tries either
  address of `localhost` reaches it and nothing else.
- It speaks HTTP/1.1 over TLS, with one of three certificates that
  `make_certificates` makes with the `openssl` program: one for `localhost`
  from a test authority, one from that authority for another name, and one
  for `localhost` from an authority that nothing trusts. No key is
  committed.
- It answers each request with the next step of the route that the request
  matches, as `fault.scenarios.answer` reads the step, and it never makes a
  random choice. A request that no route scripts gets a 404, and
  `FaultServer.check` fails on it.
- A `Proxy` of the scenario is a minimal HTTP proxy that only tunnels, by
  CONNECT, to loopback.
- Its arrival log records, for each request, a sequence number, a time, the
  connection, the origin, the method, and the target. It also records every
  header as received, the body received, and the count of body bytes sent.
  For each connection it records the origin, the time, how its TLS
  handshake ended, and which side closed it.

Two clocks stamp the log. In the test's own process, a `FaultServer` takes
any object with the `Clock` port's `monotonic` and `wall` methods, such as the
test's fake clock, so an arrival is stamped with the virtual time at which
the request was admitted. As a child process, for the tests that need
several processes, `ChildServer` runs it with the system's clocks, whose
monotonic time every process on the machine shares.

Every wait in the server is on a socket or on its stop event, so `close`
ends every thread and closes every socket it opened, even mid-stall.

Two helpers serve every child Python that a test starts, since they too
need the standard library alone. `environment_with_paths` builds a child's
environment that keeps the session's `PYTHONPATH`, and with it the network
guard, and `installs_the_guard` tells whether a child started in an
environment installs the guard.
"""

import base64
import contextlib
import itertools
import json
import os
import pickle
import select
import selectors
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import IO, Protocol, Self
from urllib.parse import quote

from fault.scenarios import (
    LOCALHOST,
    UNSCRIPTED,
    WRONG_NAME,
    Answer,
    Drop,
    End,
    Framing,
    Incoming,
    OnConnect,
    Origin,
    Phase,
    Proxy,
    Raw,
    Scenario,
    ScenarioState,
    Stall,
    Tls,
    answer,
)

TESTS_ROOT = Path(__file__).resolve().parents[1]
"""The directory that holds the `fault` package, which a child puts on its path."""

CHILD_COMMAND = "from fault.server import main; raise SystemExit(main())"
"""What a child process runs. The server is imported as `fault.server`, not
run as the main module, so the classes that its configuration names are the
module's own."""

_MAX_HEAD = 64 * 1024
_READ_SIZE = 64 * 1024
_JOIN_SECONDS = 30.0
_ROUND_SECONDS = 0.05
_CHILD_SECONDS = 60.0
_CONNECT_SECONDS = 10.0
_BIND_TRIES = 200
_LOOPBACK_NAMES = frozenset({LOCALHOST, "127.0.0.1", "::1"})


def environment_with_paths(*paths: Path) -> dict[str, str]:
    """Return the environment of a child Python: this process's, with paths added.

    The paths go before the inherited `PYTHONPATH`, never in its place. In a
    test session that path leads with the directory of the network guard's
    `sitecustomize.py`, through which every child Python installs the guard
    (`_guards.plugin`), so a child that kept only its own paths would reach
    the network unguarded.

    Args:
        *paths: The directories that the child imports from first, such as
            `TESTS_ROOT`.

    Returns:
        The environment.
    """
    inherited = os.environ.get("PYTHONPATH", "")
    path = [str(directory) for directory in paths]
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([*path, *([inherited] if inherited else [])]),
    }


def child_server_environment() -> dict[str, str]:
    """Return the environment that `ChildServer` starts its child in.

    Returns:
        This process's environment, with `TESTS_ROOT` first on the path.
    """
    return environment_with_paths(TESTS_ROOT)


GUARD_PROBE = (
    "from _guards.network import process_guard; print(process_guard().installed)"
)
"""What a child runs to print whether its network guard is installed."""


def installs_the_guard(environment: Mapping[str, str]) -> bool:
    """Whether a child Python started in an environment installs the network guard.

    The child is this interpreter running fixed code with `-c`, with no
    flag that skips `sitecustomize.py`, as the tests' helpers start theirs.
    It opens no socket: it prints whether the guard that a
    `sitecustomize.py` installs at startup is in place (`_guards.network`).
    It puts the directory of `_guards` last on its own path, so that it can
    answer even when no such file ran.

    Args:
        environment: The child's environment.

    Returns:
        Whether the guard is installed in the child.

    Raises:
        AssertionError: If the child fails.
    """
    code = f"import sys; sys.path.append({str(TESTS_ROOT)!r}); {GUARD_PROBE}"
    # The command is this interpreter, running the fixed code above.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", code],
        env=environment,
        capture_output=True,
        text=True,
        timeout=_CHILD_SECONDS,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout == "True\n"


class Stamps(Protocol):
    """What stamps the log: any object with the `Clock` port's two readings."""

    def monotonic(self) -> float:
        """Return the monotonic time, in seconds."""
        ...

    def wall(self) -> datetime:
        """Return the wall-clock time, in UTC."""
        ...


class SystemStamps:
    """The system's monotonic and wall clocks."""

    def monotonic(self) -> float:
        """Return the system's monotonic time, which every process shares.

        Returns:
            The time, in seconds.
        """
        return time.monotonic()

    def wall(self) -> datetime:
        """Return the system's wall-clock time.

        Returns:
            The time, in UTC.
        """
        return datetime.now(UTC)


class Handshake(StrEnum):
    """How a connection's TLS handshake ended."""

    NONE = "none"
    """No handshake was tried: the connection was stalled, reset, or closed
    as it was accepted, or it was a proxy's."""

    DONE = "done"
    """It completed."""

    FAILED = "failed"
    """It failed, as when the client refused the certificate."""


class Closer(StrEnum):
    """Which side ended a connection."""

    CLIENT = "client"
    """The client closed or reset it."""

    SERVER = "server"
    """The server closed or reset it, as its script says or as it stopped."""


@dataclass(frozen=True, slots=True)
class Arrival:
    """One request, as it arrived.

    Attributes:
        seq: Its number among the log's requests, from 0, in the order their
            heads arrived.
        time: The stamping clock's monotonic time when its head arrived.
        connection: The number of the connection it arrived on.
        origin: The name of the origin or proxy it arrived at.
        method: The method.
        target: The request target, as received.
        headers: Every header, as received, in order.
        body: The body received; empty until it has been read whole.
        body_read: Whether the body has been read whole. The arrival is
            recorded when its head arrives, so this is `False` until the
            body follows, and stays so for a `Stall` of the request body.
        body_sent: How many body bytes were sent in answer, so far.
        scripted: Whether a route scripted it; a proxy's requests always are.
        route: The index of the route that answered it, or `None`.
        step: The index of the route's step that answered it, or `None`.
    """

    seq: int
    time: float
    connection: int
    origin: str
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]
    body: bytes
    body_read: bool
    body_sent: int
    scripted: bool
    route: int | None
    step: int | None

    def header(self, name: str) -> str | None:
        """Return the first value of a header.

        Args:
            name: The header's name, in any case.

        Returns:
            The value, or `None` if the header is absent.
        """
        return self.as_incoming().header(name)

    def header_set(self) -> frozenset[tuple[str, str]]:
        """Return the headers as a set, each name in lowercase.

        Returns:
            Each header's lowercase name and its value.
        """
        return frozenset((name.lower(), value) for name, value in self.headers)

    def as_incoming(self) -> Incoming:
        """Return the request as a step reads it.

        Returns:
            The method, target, and headers.
        """
        return Incoming(self.method, self.target, self.headers)


@dataclass(frozen=True, slots=True)
class ConnectionRecord:
    """One connection that an origin or a proxy accepted.

    Attributes:
        id: Its number, from 0, in the order the connections were accepted.
        origin: The name of the origin or proxy that accepted it.
        time: The stamping clock's monotonic time when it was accepted.
        handshake: How its TLS handshake ended.
        requests: How many requests arrived on it.
        closed_by: Which side ended it, or `None` while it is open.
    """

    id: int
    origin: str
    time: float
    handshake: Handshake
    requests: int
    closed_by: Closer | None


class ArrivalLog:
    """The arrivals and connections of a server, or of the fake transport.

    Safe to use from several threads. Every change wakes `wait_until`.
    """

    def __init__(self, stamps: Stamps) -> None:
        """Start an empty log.

        Args:
            stamps: The clock that stamps arrivals and connections.
        """
        self._stamps = stamps
        self._changed = threading.Condition()
        self._arrivals: list[Arrival] = []
        self._connections: list[ConnectionRecord] = []
        self._faults: list[str] = []

    @property
    def arrivals(self) -> tuple[Arrival, ...]:
        """Every request so far, in the order their heads arrived."""
        with self._changed:
            return tuple(self._arrivals)

    @property
    def connections(self) -> tuple[ConnectionRecord, ...]:
        """Every connection so far, in the order they were accepted."""
        with self._changed:
            return tuple(self._connections)

    @property
    def faults(self) -> tuple[str, ...]:
        """Each failure of the server itself, such as a request it could not parse."""
        with self._changed:
            return tuple(self._faults)

    @property
    def unscripted(self) -> tuple[Arrival, ...]:
        """The requests that no route scripted."""
        return tuple(arrival for arrival in self.arrivals if not arrival.scripted)

    def open(self, origin: str) -> int:
        """Record a connection that was just accepted.

        Args:
            origin: The name of the origin or proxy that accepted it.

        Returns:
            The connection's number.
        """
        with self._changed:
            number = len(self._connections)
            self._connections.append(
                ConnectionRecord(
                    number, origin, self._stamps.monotonic(), Handshake.NONE, 0, None
                )
            )
            self._changed.notify_all()
            return number

    def handshake(self, connection: int, outcome: Handshake) -> None:
        """Record how a connection's TLS handshake ended.

        Args:
            connection: The connection's number.
            outcome: How it ended.
        """
        with self._changed:
            record = self._connections[connection]
            self._connections[connection] = replace(record, handshake=outcome)
            self._changed.notify_all()

    def arrive(  # noqa: PLR0913 - one argument for each field the arrival records
        self,
        connection: int,
        origin: str,
        incoming: Incoming,
        body: bytes | None,
        *,
        scripted: bool,
        route: int | None = None,
        step: int | None = None,
    ) -> int:
        """Record a request whose head has arrived.

        Args:
            connection: The connection's number.
            origin: The name of the origin or proxy it arrived at.
            incoming: The request.
            body: The body received, or `None` if it has not been read, as
                when the server records the head before it reads the body.
            scripted: Whether a route scripted it.
            route: The index of the route that answers it.
            step: The index of the step that answers it.

        Returns:
            The request's sequence number.
        """
        with self._changed:
            seq = len(self._arrivals)
            self._arrivals.append(
                Arrival(
                    seq=seq,
                    time=self._stamps.monotonic(),
                    connection=connection,
                    origin=origin,
                    method=incoming.method,
                    target=incoming.target,
                    headers=incoming.headers,
                    body=b"" if body is None else body,
                    body_read=body is not None,
                    body_sent=0,
                    scripted=scripted,
                    route=route,
                    step=step,
                )
            )
            record = self._connections[connection]
            self._connections[connection] = replace(
                record, requests=record.requests + 1
            )
            self._changed.notify_all()
            return seq

    def received(self, seq: int, body: bytes) -> None:
        """Record the body of a request, once it has been read whole.

        Args:
            seq: The request's sequence number.
            body: The body.
        """
        with self._changed:
            arrival = self._arrivals[seq]
            self._arrivals[seq] = replace(arrival, body=body, body_read=True)
            self._changed.notify_all()

    def sent(self, seq: int, count: int) -> None:
        """Count body bytes sent in answer to a request.

        Args:
            seq: The request's sequence number.
            count: How many more bytes were sent.
        """
        with self._changed:
            arrival = self._arrivals[seq]
            self._arrivals[seq] = replace(arrival, body_sent=arrival.body_sent + count)
            self._changed.notify_all()

    def close(self, connection: int, closer: Closer) -> None:
        """Record which side ended a connection; the first record stands.

        Args:
            connection: The connection's number.
            closer: The side that ended it.
        """
        with self._changed:
            record = self._connections[connection]
            if record.closed_by is None:
                self._connections[connection] = replace(record, closed_by=closer)
                self._changed.notify_all()

    def fault(self, message: str) -> None:
        """Record a failure of the server itself.

        Args:
            message: What failed.
        """
        with self._changed:
            self._faults.append(message)
            self._changed.notify_all()

    def wait_until(self, predicate: Callable[[], bool], timeout: float) -> bool:
        """Block until a condition on the log holds.

        The timeout only keeps a defect from hanging a test; no verdict
        rests on how long the wait took.

        Args:
            predicate: The condition, which may read the log.
            timeout: The most seconds to wait.

        Returns:
            Whether the condition holds.
        """
        with self._changed:
            return self._changed.wait_for(predicate, timeout)

    def to_json(self) -> dict[str, object]:
        """Return the log as JSON values, for a child to hand to its parent.

        Returns:
            The arrivals, the connections, and the faults.
        """
        return {
            "arrivals": [
                {
                    **{
                        name: getattr(arrival, name)
                        for name in Arrival.__dataclass_fields__
                        if name not in {"headers", "body"}
                    },
                    "headers": [list(field) for field in arrival.headers],
                    "body": base64.b64encode(arrival.body).decode("ascii"),
                }
                for arrival in self.arrivals
            ],
            "connections": [
                {
                    name: getattr(record, name)
                    for name in ConnectionRecord.__dataclass_fields__
                }
                for record in self.connections
            ],
            "faults": list(self.faults),
        }


@dataclass(frozen=True, slots=True)
class LogSnapshot:
    """A log read back from JSON, as a child process left it.

    Attributes:
        arrivals: Every request.
        connections: Every connection.
        faults: Every failure of the server itself.
    """

    arrivals: tuple[Arrival, ...]
    connections: tuple[ConnectionRecord, ...]
    faults: tuple[str, ...]

    @classmethod
    def from_json(cls, data: dict[str, list[dict[str, object]]]) -> Self:
        """Read a log that `ArrivalLog.to_json` wrote.

        Args:
            data: The JSON values.

        Returns:
            The log.
        """
        arrivals = tuple(
            Arrival(
                seq=_int(item["seq"]),
                time=_float(item["time"]),
                connection=_int(item["connection"]),
                origin=str(item["origin"]),
                method=str(item["method"]),
                target=str(item["target"]),
                headers=tuple(
                    (str(name), str(value)) for name, value in _pairs(item["headers"])
                ),
                body=base64.b64decode(str(item["body"])),
                body_read=bool(item["body_read"]),
                body_sent=_int(item["body_sent"]),
                scripted=bool(item["scripted"]),
                route=None if item["route"] is None else _int(item["route"]),
                step=None if item["step"] is None else _int(item["step"]),
            )
            for item in data["arrivals"]
        )
        connections = tuple(
            ConnectionRecord(
                id=_int(item["id"]),
                origin=str(item["origin"]),
                time=_float(item["time"]),
                handshake=Handshake(str(item["handshake"])),
                requests=_int(item["requests"]),
                closed_by=None
                if item["closed_by"] is None
                else Closer(str(item["closed_by"])),
            )
            for item in data["connections"]
        )
        return cls(arrivals, connections, tuple(str(item) for item in data["faults"]))


def _int(value: object) -> int:
    if type(value) is not int:
        msg = f"the log holds {value!r} where a whole number belongs"
        raise TypeError(msg)
    return value


def _float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"the log holds {value!r} where a time belongs"
        raise TypeError(msg)
    return float(value)


def _pairs(value: object) -> Iterator[tuple[object, object]]:
    if not isinstance(value, list):
        msg = "the log's headers are not a list"
        raise TypeError(msg)
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            msg = "a header in the log is not a name and a value"
            raise TypeError(msg)
        yield item[0], item[1]


@dataclass(frozen=True, slots=True)
class KeyPair:
    """A certificate and its private key, as files of base64 text.

    Attributes:
        certificate: The certificate.
        key: The private key, which is not encrypted.
    """

    certificate: Path
    key: Path


@dataclass(frozen=True, slots=True)
class Certificates:
    """The throwaway certificates of one test session.

    Attributes:
        authority: The test authority's certificate, which a client trusts
            as an added bundle or through `SSL_CERT_FILE`.
        authority_directory: A directory that holds only the test authority,
            under its subject hash, as `SSL_CERT_DIR` needs one.
        localhost: For `localhost`, from the test authority.
        wrong_name: For `WRONG_NAME`, from the test authority.
        untrusted: For `localhost`, from `untrusted_authority`.
        untrusted_authority: An authority that no client trusts.
    """

    authority: Path
    authority_directory: Path
    localhost: KeyPair
    wrong_name: KeyPair
    untrusted: KeyPair
    untrusted_authority: Path

    def pair(self, tls: Tls) -> KeyPair:
        """Return the certificate that an origin serves.

        Args:
            tls: The origin's kind of certificate.

        Returns:
            Its certificate and key.
        """
        return {
            Tls.TRUSTED: self.localhost,
            Tls.WRONG_NAME: self.wrong_name,
            Tls.UNTRUSTED: self.untrusted,
        }[tls]


_AUTHORITY_EXTENSIONS = """\
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""

_LEAF_EXTENSIONS = """\
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:{name}
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
"""


def make_certificates(directory: Path) -> Certificates:
    """Make a test authority, an untrusted one, and three server certificates.

    The keys are EC P-256, valid for seven days, and meet the strict checks
    that Python's default context makes from 3.13. They are made with the
    `openssl` program, which every test environment holds.

    Args:
        directory: An empty directory to write them into.

    Returns:
        The files.

    Raises:
        RuntimeError: If `openssl` is missing or fails.
    """
    openssl = shutil.which("openssl")
    if openssl is None:
        msg = (
            "making the fault server's certificates needs openssl, which is not on PATH"
        )
        raise RuntimeError(msg)
    tool = _OpenSsl(openssl, directory)
    authority = tool.authority("authority", "provsnap fault test authority")
    untrusted_authority = tool.authority(
        "untrusted-authority", "provsnap untrusted authority"
    )
    hashed = tool.run(
        "x509", "-subject_hash", "-noout", "-in", str(authority.certificate)
    )
    authority_directory = directory / "authority-directory"
    authority_directory.mkdir()
    shutil.copyfile(authority.certificate, authority_directory / f"{hashed.strip()}.0")
    return Certificates(
        authority=authority.certificate,
        authority_directory=authority_directory,
        localhost=tool.leaf("localhost", LOCALHOST, authority, serial=2),
        wrong_name=tool.leaf("wrong-name", WRONG_NAME, authority, serial=3),
        untrusted=tool.leaf("untrusted", LOCALHOST, untrusted_authority, serial=4),
        untrusted_authority=untrusted_authority.certificate,
    )


class _OpenSsl:
    def __init__(self, program: str, directory: Path) -> None:
        self._program = program
        self._directory = directory

    def run(self, *arguments: str) -> str:
        # The program is `openssl` from PATH, and every argument is this module's.
        result = subprocess.run(  # noqa: S603 - see the comment above
            [self._program, *arguments],
            cwd=self._directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if result.returncode != 0:
            msg = f"openssl {arguments[0]} failed: {result.stderr.strip()}"
            raise RuntimeError(msg)
        return result.stdout

    def _config(self, name: str, common_name: str, extensions: str) -> Path:
        path = self._directory / f"{name}.cnf"
        path.write_text(
            "[req]\ndistinguished_name = dn\nprompt = no\n"
            f"[dn]\nCN = {common_name}\n[ext]\n{extensions}",
            encoding="ascii",
        )
        return path

    def authority(self, name: str, common_name: str) -> KeyPair:
        config = self._config(name, common_name, _AUTHORITY_EXTENSIONS)
        pair = KeyPair(self._directory / f"{name}.pem", self._directory / f"{name}.key")
        self.run(
            *("req", "-x509", "-new", "-config", str(config), "-extensions", "ext"),
            *_NEW_KEY,
            *("-keyout", str(pair.key), "-out", str(pair.certificate), "-days", "7"),
        )
        return pair

    def leaf(self, name: str, host: str, authority: KeyPair, *, serial: int) -> KeyPair:
        config = self._config(name, host, _LEAF_EXTENSIONS.format(name=host))
        pair = KeyPair(self._directory / f"{name}.pem", self._directory / f"{name}.key")
        request = self._directory / f"{name}.csr"
        self.run(
            *("req", "-new", "-config", str(config), *_NEW_KEY),
            *("-keyout", str(pair.key), "-out", str(request)),
        )
        self.run(
            *("x509", "-req", "-in", str(request), "-CA", str(authority.certificate)),
            *("-CAkey", str(authority.key), "-set_serial", str(serial), "-days", "7"),
            *(
                "-extfile",
                str(config),
                "-extensions",
                "ext",
                "-out",
                str(pair.certificate),
            ),
        )
        return pair


_NEW_KEY = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes")


class _BadRequestError(Exception):
    """A request that the server cannot parse as HTTP/1.1."""


class _ClientGoneError(Exception):
    """A write failed because the client is gone."""


class _Live:
    """A connection's socket, which `close` shuts down from another thread."""

    def __init__(self, sock: socket.socket) -> None:
        self._lock = threading.Lock()
        self._sock = sock
        self._closed = False

    @property
    def sock(self) -> socket.socket:
        return self._sock

    def swap(self, sock: socket.socket) -> None:
        with self._lock:
            self._sock = sock

    def shutdown(self) -> None:
        # The base class's method, so that an SSL socket is shut down without
        # touching its TLS state, which its own thread may be using.
        with self._lock:
            if not self._closed:
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._sock.close()


@dataclass(frozen=True, slots=True)
class _Listener:
    name: str
    port: int
    sockets: tuple[socket.socket, ...]
    origin: Origin | None
    proxy: Proxy | None


class _Reader:
    """Reads requests from a connection, keeping what it read ahead."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self.buffer = bytearray()

    def _fill(self) -> bool:
        data = self._sock.recv(_READ_SIZE)
        self.buffer += data
        return bool(data)

    def head(self) -> bytes | None:
        while (end := self.buffer.find(b"\r\n\r\n")) < 0:
            if len(self.buffer) > _MAX_HEAD:
                msg = "a request head is longer than 64 KiB"
                raise _BadRequestError(msg)
            if not self._fill():
                if self.buffer:
                    msg = "the connection ended inside a request head"
                    raise _BadRequestError(msg)
                return None
        head = bytes(self.buffer[: end + 4])
        del self.buffer[: end + 4]
        return head

    def exactly(self, count: int) -> bytes:
        while len(self.buffer) < count:
            if not self._fill():
                msg = "the connection ended inside a request body"
                raise _BadRequestError(msg)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def line(self) -> bytes:
        while (end := self.buffer.find(b"\r\n")) < 0:
            if len(self.buffer) > _MAX_HEAD or not self._fill():
                msg = "a chunk's size line is too long or never ends"
                raise _BadRequestError(msg)
        line = bytes(self.buffer[:end])
        del self.buffer[: end + 2]
        return line

    def body(self, incoming: Incoming) -> bytes:
        coding = incoming.header("Transfer-Encoding")
        length = incoming.header("Content-Length")
        if coding is not None:
            if coding.strip().lower() != "chunked":
                msg = "a request's transfer coding is not chunked"
                raise _BadRequestError(msg)
            return self._chunked()
        if length is None:
            return b""
        if not length.isdigit():
            msg = "a request's Content-Length is not a number"
            raise _BadRequestError(msg)
        return self.exactly(int(length))

    def _chunked(self) -> bytes:
        parts: list[bytes] = []
        while True:
            size_text = self.line().split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError:
                msg = "a chunk's size is not hexadecimal"
                raise _BadRequestError(msg) from None
            if size == 0:
                while self.line():
                    pass
                return b"".join(parts)
            parts.append(self.exactly(size))
            if self.exactly(2) != b"\r\n":
                msg = "a chunk does not end with a line break"
                raise _BadRequestError(msg)


def _parse_head(head: bytes) -> Incoming:
    lines = head.decode("latin-1").split("\r\n")
    words = lines[0].split(" ")
    if len(words) != 3 or words[2] != "HTTP/1.1" or not words[0] or not words[1]:
        msg = "a request line is not `method target HTTP/1.1`"
        raise _BadRequestError(msg)
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        name, colon, value = line.partition(":")
        if not colon or not name or name != name.strip():
            msg = "a request header line is not `name: value`"
            raise _BadRequestError(msg)
        headers.append((name, value.strip(" \t")))
    return Incoming(words[0], words[1], tuple(headers))


def _send(sock: socket.socket, data: bytes) -> None:
    try:
        sock.sendall(data)
    except OSError as error:
        raise _ClientGoneError from error


def _reset(sock: socket.socket) -> None:
    # A linger of zero makes the close that follows send a reset.
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


def _pieces(body: bytes, size: int | None) -> Iterator[bytes]:
    if not body:
        return
    step = size or len(body)
    for start in range(0, len(body), step):
        yield body[start : start + step]


_IPV6: list[bool] = []


def _has_ipv6_loopback() -> bool:
    if not _IPV6:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            probe.bind(("::1", 0))
        except OSError:
            _IPV6.append(False)
        else:
            _IPV6.append(True)
        finally:
            probe.close()
    return _IPV6[0]


_LOOPBACK = {socket.AF_INET: "127.0.0.1", socket.AF_INET6: "::1"}


def _loopback_socket(family: socket.AddressFamily) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    if family is socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    return sock


def _bind_loopback() -> tuple[int, tuple[socket.socket, ...]]:
    # One port on 127.0.0.1 and, where there is one, on ::1, so that a client
    # that tries either address of `localhost` reaches this server and never
    # another process that holds the same port on the other address.
    if not _has_ipv6_loopback():
        sock = _loopback_socket(socket.AF_INET)
        try:
            sock.bind(("127.0.0.1", 0))
        except OSError:
            sock.close()
            raise
        return int(sock.getsockname()[1]), (sock,)
    # The system picks a port that is free on one address, and the other must
    # take it too. Clients of `localhost` try one address first and leave most
    # of their closed connections waiting out TIME_WAIT there, which holds
    # their ports. So the address that picks alternates, and every second try
    # lets the system pick on the busy one.
    families = itertools.cycle(
        ((socket.AF_INET6, socket.AF_INET), (socket.AF_INET, socket.AF_INET6))
    )
    for _, (picking, following) in zip(range(_BIND_TRIES), families, strict=False):
        # A try fails when either bind does, on either address, and then the
        # next try lets the other address pick.
        first = _loopback_socket(picking)
        second = _loopback_socket(following)
        try:
            first.bind((_LOOPBACK[picking], 0))
            port = int(first.getsockname()[1])
            second.bind((_LOOPBACK[following], port))
        except OSError:
            first.close()
            second.close()
            continue
        return port, (first, second)
    msg = "no port was free on both loopback addresses"
    raise RuntimeError(msg)


def _server_context(pair: KeyPair) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pair.certificate, pair.key)
    context.set_alpn_protocols(["http/1.1"])
    return context


def _refusal(status: int, reason: str, extra: str = "") -> bytes:
    return (
        f"HTTP/1.1 {status} {reason}\r\n{extra}"
        "Content-Length: 0\r\nConnection: close\r\n\r\n"
    ).encode("ascii")


def _split_authority(target: str) -> tuple[str, int] | None:
    host, colon, port = target.rpartition(":")
    if not colon or not port.isdigit():
        return None
    return host.removeprefix("[").removesuffix("]"), int(port)


class FaultServer:
    """The fault server, run on threads of the test's own process.

    Use it as a context manager, or call `start` and `close`. Leaving the
    context runs `check` when the block raised nothing.
    """

    def __init__(
        self,
        scenario: Scenario,
        certificates: Certificates,
        *,
        clock: Stamps | None = None,
    ) -> None:
        """Make a server that is not yet listening.

        Args:
            scenario: What it answers.
            certificates: The session's certificates.
            clock: What stamps the log, such as the test's fake clock; the
                system's clocks when `None`.
        """
        self._scenario = scenario
        self._certificates = certificates
        self._stamps: Stamps = clock or SystemStamps()
        self.log = ArrivalLog(self._stamps)
        self._state = ScenarioState(scenario)
        self._state_lock = threading.Lock()
        self._stopping = threading.Event()
        self._listeners: list[_Listener] = []
        self._ports: dict[str, int] = {}
        self._threads: list[threading.Thread] = []
        self._live: dict[int, _Live] = {}
        self._live_lock = threading.Lock()
        self._contexts: dict[Tls, ssl.SSLContext] = {}
        self._wake: tuple[socket.socket, socket.socket] | None = None
        self._acceptor: threading.Thread | None = None
        self._closed = False

    def __enter__(self) -> Self:
        """Start the server.

        Returns:
            The server.
        """
        self.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the server, and check its log when the block raised nothing.

        Args:
            kind: The class of what the block raised, or `None`.
            error: What it raised, or `None`.
            traceback: Its traceback, or `None`.
        """
        self.close()
        if kind is None:
            self.check()

    @property
    def ports(self) -> dict[str, int]:
        """The port of each origin and proxy, by name."""
        return dict(self._ports)

    @property
    def arrivals(self) -> tuple[Arrival, ...]:
        """Every request so far."""
        return self.log.arrivals

    @property
    def connections(self) -> tuple[ConnectionRecord, ...]:
        """Every connection so far."""
        return self.log.connections

    def port(self, name: str) -> int:
        """Return the port of an origin or proxy.

        Args:
            name: Its name.

        Returns:
            The port.
        """
        return self._ports[name]

    def url(self, name: str, target: str = "/") -> str:
        """Return a URL on an origin.

        Args:
            name: The origin's name.
            target: The path and query.

        Returns:
            The URL, `https://localhost:<port>` and the target.
        """
        return f"https://{LOCALHOST}:{self._ports[name]}{target}"

    def proxy_url(self, name: str, credentials: tuple[str, str] | None = None) -> str:
        """Return the URL of a proxy, as a proxy variable would hold it.

        Args:
            name: The proxy's name.
            credentials: A user and password to put in the URL, each
                percent-encoded, or `None` for none.

        Returns:
            The URL, `http://`, any user-info, and `localhost:<port>`.
        """
        user_info = ""
        if credentials is not None:
            user, password = credentials
            user_info = f"{quote(user, safe='')}:{quote(password, safe='')}@"
        return f"http://{user_info}{LOCALHOST}:{self._ports[name]}"

    def at(self, name: str) -> tuple[Arrival, ...]:
        """Return the requests that arrived at one origin or proxy.

        Args:
            name: Its name.

        Returns:
            The requests, in order.
        """
        return tuple(arrival for arrival in self.arrivals if arrival.origin == name)

    def wait_until(
        self, predicate: Callable[[], bool], timeout: float = _JOIN_SECONDS
    ) -> bool:
        """Block until a condition holds, rechecked at every change of the log.

        Args:
            predicate: The condition.
            timeout: The most seconds to wait, which only keeps a defect from
                hanging a test.

        Returns:
            Whether the condition holds.
        """
        return self.log.wait_until(predicate, timeout)

    def check(self) -> None:
        """Fail if a request was unscripted or the server failed.

        Raises:
            AssertionError: Naming each unscripted request and each failure.
        """
        problems = [
            f"an unscripted {arrival.method} {arrival.target} at {arrival.origin}"
            for arrival in self.log.unscripted
        ]
        problems.extend(self.log.faults)
        if problems:
            msg = "the fault server saw " + "; ".join(problems)
            raise AssertionError(msg)

    def start(self) -> None:
        """Bind every listener and start accepting connections.

        Raises:
            RuntimeError: If the server was started before.
        """
        if self._wake is not None:
            msg = "a fault server starts once"
            raise RuntimeError(msg)
        self._wake = socket.socketpair()
        for tls in Tls:
            self._contexts[tls] = _server_context(self._certificates.pair(tls))
        for origin in self._scenario.origins:
            self._bind(origin.name, origin=origin, listen=origin.listening)
        for proxy in self._scenario.proxies:
            self._bind(proxy.name, proxy=proxy, listen=True)
        self._acceptor = threading.Thread(
            target=self._accept, name="fault-acceptor", daemon=True
        )
        self._acceptor.start()

    def _bind(
        self,
        name: str,
        *,
        origin: Origin | None = None,
        proxy: Proxy | None = None,
        listen: bool,
    ) -> None:
        port, sockets = _bind_loopback()
        if listen:
            for sock in sockets:
                sock.listen()
                sock.settimeout(0.0)
        self._ports[name] = port
        self._listeners.append(_Listener(name, port, sockets, origin, proxy))

    def close(self) -> None:
        """Stop accepting, end every connection, and wait for every thread.

        A thread that does not end in time is recorded as a fault.
        """
        if self._closed:
            return
        self._closed = True
        self._stopping.set()
        if self._wake is not None:
            self._wake[1].send(b"\0")
        if self._acceptor is not None:
            self._acceptor.join(_JOIN_SECONDS)
        self._end_connections()
        threads = [self._acceptor, *self._threads] if self._acceptor else self._threads
        stuck = [thread.name for thread in threads if thread.is_alive()]
        if stuck:
            self.log.fault(f"threads that did not stop: {', '.join(stuck)}")
        for listener in self._listeners:
            for sock in listener.sockets:
                sock.close()
        for sock in self._wake or ():
            sock.close()

    def _end_connections(self) -> None:
        # A thread may swap its socket for a TLS one just as the first round
        # shuts it down, so every round shuts down what is still live.
        deadline = time.monotonic() + _JOIN_SECONDS
        while time.monotonic() < deadline:
            with self._live_lock:
                live = list(self._live.values())
            for connection in live:
                connection.shutdown()
            for thread in self._threads:
                thread.join(_ROUND_SECONDS)
            if not any(thread.is_alive() for thread in self._threads):
                return

    def _accept(self) -> None:
        if self._wake is None:
            return
        counter = itertools.count()
        with selectors.DefaultSelector() as selector:
            selector.register(self._wake[0], selectors.EVENT_READ, None)
            for listener in self._listeners:
                if listener.origin is None or listener.origin.listening:
                    for sock in listener.sockets:
                        selector.register(sock, selectors.EVENT_READ, (listener, sock))
            while not self._stopping.is_set():
                for key, _ in selector.select():
                    if key.data is None or self._stopping.is_set():
                        continue
                    listener, listening = key.data
                    try:
                        accepted, _ = listening.accept()
                    except BlockingIOError:
                        continue
                    accepted.settimeout(None)
                    # An answer's head and body are two writes. Without this,
                    # the system would hold the second until the client's
                    # delayed acknowledgment of the first, about 40
                    # milliseconds of each exchange; it changes no answer and
                    # no log. A connection that the client has already reset
                    # fails in its own thread.
                    with contextlib.suppress(OSError):
                        accepted.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    thread = threading.Thread(
                        target=self._serve,
                        args=(accepted, listener),
                        name=f"fault-{listener.name}-{next(counter)}",
                        daemon=True,
                    )
                    self._threads.append(thread)
                    thread.start()

    def _serve(self, sock: socket.socket, listener: _Listener) -> None:
        live = _Live(sock)
        connection = self.log.open(listener.name)
        with self._live_lock:
            self._live[connection] = live
        closer = Closer.SERVER
        try:
            if listener.proxy is not None:
                closer = self._tunnel(live, listener.proxy, connection)
            elif listener.origin is not None:
                closer = self._origin(live, listener.origin, connection)
        except _BadRequestError as error:
            self.log.fault(f"{listener.name}: {error}")
        except (OSError, _ClientGoneError):
            closer = Closer.SERVER if self._stopping.is_set() else Closer.CLIENT
        except Exception as error:  # noqa: BLE001 - a thread records every failure rather than die with it
            self.log.fault(f"{listener.name}: {type(error).__name__}: {error}")
        finally:
            live.close()
            self.log.close(connection, closer)
            with self._live_lock:
                del self._live[connection]

    def _origin(self, live: _Live, origin: Origin, connection: int) -> Closer:
        with self._state_lock:
            behavior = self._state.connection(origin.name)
        if behavior is OnConnect.STALL:
            return self._drain(live.sock)
        if behavior is not OnConnect.SERVE:
            # The client's first byte shows that its connect has returned, so
            # it cannot take the end for a refused connect and try the other
            # address of `localhost`, where the next behavior would serve it.
            if not live.sock.recv(1):
                # An end that the server's own stop caused is the server's.
                return Closer.SERVER if self._stopping.is_set() else Closer.CLIENT
            if behavior is OnConnect.RESET:
                _reset(live.sock)
            return Closer.SERVER
        tls = self._contexts[origin.tls].wrap_socket(
            live.sock, server_side=True, do_handshake_on_connect=False
        )
        live.swap(tls)
        try:
            tls.do_handshake()
        except OSError:
            if self._stopping.is_set():
                raise
            self.log.handshake(connection, Handshake.FAILED)
            return Closer.CLIENT
        self.log.handshake(connection, Handshake.DONE)
        return self._requests(tls, origin.name, connection)

    def _requests(self, sock: socket.socket, origin: str, connection: int) -> Closer:
        reader = _Reader(sock)
        while True:
            head = reader.head()
            if head is None:
                return Closer.CLIENT
            incoming = _parse_head(head)
            with self._state_lock:
                found = self._state.step(origin, incoming.method, incoming.target)
            step = UNSCRIPTED if found is None else found[2]
            seq = self.log.arrive(
                connection,
                origin,
                incoming,
                None,
                scripted=found is not None,
                route=None if found is None else found[0],
                step=None if found is None else found[1],
            )
            if not (isinstance(step, Stall) and step.phase is Phase.REQUEST_BODY):
                self.log.received(seq, reader.body(incoming))
            plan = answer(step, incoming, self._ports, self._stamps.wall())
            ended = self._carry_out(sock, plan, seq)
            if ended is not None:
                return ended

    def _carry_out(
        self, sock: socket.socket, plan: Answer | Stall | Drop | Raw, seq: int
    ) -> Closer | None:
        match plan:
            case Answer():
                return self._send_answer(sock, plan, seq)
            case Stall(phase=Phase.REQUEST_BODY):
                self._stopping.wait()
                return Closer.SERVER
            case Stall():
                return self._drain(sock)
            case Drop():
                if plan.reset:
                    _reset(sock)
                return Closer.SERVER
            case Raw():
                _send(sock, plan.data)
                return Closer.SERVER

    def _send_answer(
        self, sock: socket.socket, plan: Answer, seq: int
    ) -> Closer | None:
        head = f"HTTP/1.1 {plan.status} {plan.reason}\r\n"
        head += "".join(f"{name}: {value}\r\n" for name, value in plan.headers)
        _send(sock, f"{head}\r\n".encode("latin-1"))
        chunked = plan.framing is Framing.CHUNKED
        for piece in _pieces(plan.body, plan.chunk):
            _send(
                sock,
                f"{len(piece):x}\r\n".encode() + piece + b"\r\n" if chunked else piece,
            )
            self.log.sent(seq, len(piece))
        if chunked and plan.complete and plan.trickle is None:
            _send(sock, b"0\r\n\r\n")
        if plan.trickle is not None:
            return self._trickle(sock, plan, seq, chunked=chunked)
        match plan.end:
            case End.KEEP:
                return None
            case End.RESET:
                _reset(sock)
                return Closer.SERVER
            case End.HOLD:
                return self._drain(sock)
            case _:
                return Closer.SERVER

    def _drain(self, sock: socket.socket) -> Closer:
        # Read and drop what the client sends until the connection ends. The
        # end is the server's own when it is stopping, since stopping shuts
        # the socket down.
        while sock.recv(_READ_SIZE):
            pass
        return Closer.SERVER if self._stopping.is_set() else Closer.CLIENT

    def _trickle(
        self, sock: socket.socket, plan: Answer, seq: int, *, chunked: bool
    ) -> Closer:
        byte = b"1\r\n.\r\n" if chunked else b"."
        interval = plan.trickle or 0.0
        for count in itertools.count(1):
            _send(sock, byte)
            self.log.sent(seq, 1)
            if plan.limit is not None and count >= plan.limit:
                break
            if self._stopping.wait(interval):
                break
        return Closer.SERVER

    def _tunnel(self, live: _Live, proxy: Proxy, connection: int) -> Closer:
        reader = _Reader(live.sock)
        head = reader.head()
        if head is None:
            return Closer.CLIENT
        incoming = _parse_head(head)
        self.log.arrive(connection, proxy.name, incoming, b"", scripted=True)
        if incoming.method != "CONNECT":
            _send(live.sock, _refusal(405, "Method Not Allowed"))
            return Closer.SERVER
        if proxy.credentials is not None:
            user, password = proxy.credentials
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            if incoming.header("Proxy-Authorization") != f"Basic {token}":
                challenge = 'Proxy-Authenticate: Basic realm="fault"\r\n'
                _send(
                    live.sock,
                    _refusal(407, "Proxy Authentication Required", challenge),
                )
                return Closer.SERVER
        address = _split_authority(incoming.target)
        if address is None or address[0] not in _LOOPBACK_NAMES:
            _send(live.sock, _refusal(403, "Forbidden"))
            return Closer.SERVER
        try:
            upstream = socket.create_connection(address, timeout=_CONNECT_SECONDS)
        except OSError:
            _send(live.sock, _refusal(502, "Bad Gateway"))
            return Closer.SERVER
        upstream.settimeout(None)
        with upstream:
            _send(live.sock, b"HTTP/1.1 200 Connection established\r\n\r\n")
            if reader.buffer:
                upstream.sendall(bytes(reader.buffer))
            return self._splice(live.sock, upstream)

    def _splice(self, client: socket.socket, upstream: socket.socket) -> Closer:
        if self._wake is None:
            return Closer.SERVER
        with selectors.DefaultSelector() as selector:
            selector.register(self._wake[0], selectors.EVENT_READ, None)
            selector.register(client, selectors.EVENT_READ, (client, upstream))
            selector.register(upstream, selectors.EVENT_READ, (upstream, client))
            while True:
                for key, _ in selector.select():
                    if key.data is None:
                        return Closer.SERVER
                    source, sink = key.data
                    data = source.recv(_READ_SIZE)
                    if not data:
                        return Closer.CLIENT if source is client else Closer.SERVER
                    sink.sendall(data)


class ChildServer:
    """The fault server, run in a child process with the system's clocks.

    For the tests that need several processes. The child stamps its log with
    the system's monotonic time, which every process on the machine shares,
    so its arrival times compare with times that other processes record.
    The child is ended by closing its standard input, so it also ends if
    the test process dies. Its log is read back when it has ended. A
    connection still open when the child stops is ended by the child, so for
    one that a client closed just before, which side the log names races the
    stop.
    """

    def __init__(
        self, scenario: Scenario, certificates: Certificates, directory: Path
    ) -> None:
        """Make a server that is not yet running.

        Args:
            scenario: What it answers.
            certificates: The session's certificates.
            directory: An empty directory for its configuration, log, and
                standard error.
        """
        self._scenario = scenario
        self._certificates = certificates
        self._directory = directory
        self._process: subprocess.Popen[bytes] | None = None
        self._errors: IO[bytes] | None = None
        self._ports: dict[str, int] = {}
        self._log: LogSnapshot | None = None

    def __enter__(self) -> Self:
        """Start the child and wait until it listens.

        Returns:
            The server.
        """
        self.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the child, and check its log when the block raised nothing.

        Args:
            kind: The class of what the block raised, or `None`.
            error: What it raised, or `None`.
            traceback: Its traceback, or `None`.
        """
        self.close()
        if kind is None:
            self.check()

    @property
    def ports(self) -> dict[str, int]:
        """The port of each origin and proxy, by name."""
        return dict(self._ports)

    def url(self, name: str, target: str = "/") -> str:
        """Return a URL on an origin.

        Args:
            name: The origin's name.
            target: The path and query.

        Returns:
            The URL.
        """
        return f"https://{LOCALHOST}:{self._ports[name]}{target}"

    @property
    def log(self) -> LogSnapshot:
        """The child's log.

        Raises:
            RuntimeError: If the child has not ended yet.
        """
        if self._log is None:
            msg = "a child server's log is read once it has ended"
            raise RuntimeError(msg)
        return self._log

    @property
    def arrivals(self) -> tuple[Arrival, ...]:
        """Every request the child saw, once it has ended."""
        return self.log.arrivals

    @property
    def connections(self) -> tuple[ConnectionRecord, ...]:
        """Every connection the child accepted, once it has ended."""
        return self.log.connections

    def start(self) -> None:
        """Start the child and read the ports it listens on.

        Raises:
            RuntimeError: If the child ends before it listens.
        """
        config = self._directory / "server.pickle"
        config.write_bytes(pickle.dumps((self._scenario, self._certificates)))
        self._errors = (self._directory / "server.stderr").open("wb")
        # The command is this interpreter running this module, with paths
        # that this object chose.
        self._process = subprocess.Popen(  # noqa: S603 - see the comment above
            [sys.executable, "-c", CHILD_COMMAND, str(config), str(self._log_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._errors,
            env=child_server_environment(),
        )
        if self._process.stdout is None:
            msg = "a child server has no standard output"
            raise RuntimeError(msg)
        # The wait only keeps a child that hangs from hanging the test.
        ready, _, _ = select.select([self._process.stdout], [], [], _CHILD_SECONDS)
        line = self._process.stdout.readline() if ready else b""
        if not line:
            self.close()
            errors = (self._directory / "server.stderr").read_text(errors="replace")
            msg = f"the child fault server ended before it listened: {errors}"
            raise RuntimeError(msg)
        ports = json.loads(line)["ports"]
        self._ports = {str(name): int(port) for name, port in ports.items()}

    @property
    def _log_path(self) -> Path:
        return self._directory / "server-log.json"

    def close(self) -> None:
        """End the child, wait for it, and read its log."""
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(_CHILD_SECONDS)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
            if self._errors is not None:
                self._errors.close()
        if self._log_path.exists():
            self._log = LogSnapshot.from_json(json.loads(self._log_path.read_text()))

    def check(self) -> None:
        """Fail if a request was unscripted or the child failed.

        Raises:
            AssertionError: Naming each unscripted request and each failure.
        """
        problems = [
            f"an unscripted {arrival.method} {arrival.target} at {arrival.origin}"
            for arrival in self.log.arrivals
            if not arrival.scripted
        ]
        problems.extend(self.log.faults)
        if problems:
            msg = "the child fault server saw " + "; ".join(problems)
            raise AssertionError(msg)


def main(arguments: Sequence[str] | None = None) -> int:
    """Run the server as a child process until its standard input ends.

    Args:
        arguments: The paths of the configuration and of the log to write;
            the command line when `None`.

    Returns:
        The exit status, 0.

    Raises:
        TypeError: If the configuration is not a scenario and certificates.
    """
    config_path, log_path = (sys.argv[1:] if arguments is None else arguments)[:2]
    # The configuration is the file that the parent test wrote a moment ago.
    loaded = pickle.loads(Path(config_path).read_bytes())  # noqa: S301 - see the comment above
    scenario, certificates = loaded
    if not isinstance(scenario, Scenario) or not isinstance(certificates, Certificates):
        msg = "a child server's configuration is a scenario and certificates"
        raise TypeError(msg)
    server = FaultServer(scenario, certificates)
    server.start()
    try:
        sys.stdout.write(json.dumps({"ports": server.ports}) + "\n")
        sys.stdout.flush()
        sys.stdin.read()
    finally:
        server.close()
        Path(log_path).write_text(json.dumps(server.log.to_json()), encoding="utf-8")
    return 0

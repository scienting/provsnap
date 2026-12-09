# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Scenarios: what the fault server and the fake transport answer, as data.

A scenario is scripted and never random. It names its origins, each a TLS
listener on loopback that answers as `localhost` on a port of its own, and
its CONNECT proxies. It lists its routes, each an origin, a method, and a
request target, with the steps that answer the route's arrivals in order.
The same `Scenario` object drives the fault server (`fault.server`) and the
in-memory fake transport (`fakes.transport`), and `answer` is the one
reading of a step that both follow, so the two cannot disagree on what a
step means. Each keeps its own count of arrivals, so one scenario can drive
both at once.

The steps:

- `Reply`: a response, with any status, headers, and body, framed by a
  length, by chunks, or by the end of the connection, and cut short, held
  open, or ended with a reset as the step says.
- `File`: a file that honors, ignores, or breaks range requests, with its
  validators.
- `Trickle`: a response whose body trickles one byte at a time without end.
- `Stall`: a request read in part or whole, and never answered.
- `Drop`: a request read, then a connection closed or reset with no answer.
- `Raw`: bytes that are not a valid response.

What happens before a request is read, such as a certificate that does not
verify, a port that refuses connections, or a connection reset as it is
accepted, belongs to an `Origin`. Header values that need a port or the
time, such as a redirect to another origin or a `Retry-After` date, are
`OriginUrl` and `DateAfter`, which the server and the fake render when they
answer.

The helpers below build what the specification asks a scenario to script:
HTML error pages, `Retry-After` in both forms, PubChem's
`X-Throttling-Control` header, redirects, cookies, entity tags, gzip bodies
valid, multi-member, truncated, trailed, and explosive, and file contents
drawn from a seed. Bodies are made in code, so no fixture file is committed.

This module uses the standard library alone, as the server that imports it
must (a guard rule enforces both).
"""

import gzip
import hashlib
import re
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from enum import StrEnum
from http import HTTPStatus

LOCALHOST = "localhost"
"""The one name that the server answers as, and that the network guard resolves."""

WRONG_NAME = "wrong-name.invalid"
"""The name on the certificate that does not cover `localhost`."""

_NAME = re.compile(r"[a-z][a-z0-9-]*")
_METHOD = re.compile(r"[A-Z]+")
_RANGE = re.compile(r"bytes=([0-9]+)-([0-9]*)")
_MIN_STATUS = 200
_MAX_STATUS = 999
_BODILESS = frozenset({204, 304})
_RESET_AFTER_WHOLE = (
    "a reset after a whole response may reach the client before the response;"
    " cut the body short, or end with CLOSE"
)
_BOMB_CHUNK = 1024 * 1024


class Tls(StrEnum):
    """The certificate that an origin serves."""

    TRUSTED = "trusted"
    """A certificate for `localhost` from the test authority, which a client
    trusts through the authority's bundle."""

    WRONG_NAME = "wrong_name"
    """A certificate from the test authority for `WRONG_NAME`, not `localhost`."""

    UNTRUSTED = "untrusted"
    """A certificate for `localhost` from an authority that nothing trusts."""


class OnConnect(StrEnum):
    """What an origin does with one connection that it accepts."""

    SERVE = "serve"
    """Completes the TLS handshake and answers requests."""

    STALL = "stall"
    """Never starts TLS, so the client's handshake never ends."""

    RESET = "reset"
    """Resets the connection once the client's first byte, its TLS greeting,
    has arrived. The client's connect has then returned, so the reset fails
    its handshake and never sends it on to the other address of
    `localhost`."""

    CLOSE = "close"
    """Closes the connection once the client's first byte has arrived, as
    `RESET` does. The rest of the client's TLS greeting is then unread, so
    the server's system sends a reset in place of an end, and the client
    meets the same failed handshake as for `RESET`."""


class Framing(StrEnum):
    """How a response marks the end of its body."""

    LENGTH = "length"
    """A `Content-Length` header."""

    CHUNKED = "chunked"
    """`Transfer-Encoding: chunked`, ended by a last chunk of no bytes."""

    CLOSE = "close"
    """No length: the body ends when the server closes the connection."""

    NONE = "none"
    """No body and no framing header, as for a 204 or a 304."""


class End(StrEnum):
    """What the server does with a connection once it has sent an answer."""

    KEEP = "keep"
    """Keeps it for the next request."""

    CLOSE = "close"
    """Closes it."""

    RESET = "reset"
    """Resets it. The client's system then drops whatever the client had not
    read yet, so how many of the bytes sent before it arrive is not fixed; a
    test that needs them all to arrive ends with `CLOSE`. What is fixed is
    that the client meets an error and not an end: after a body cut short, or
    after a body framed by the end of the connection. A reset after a whole
    framed response could arrive before the response or after it, so a step
    may not script one."""

    HOLD = "hold"
    """Holds it open and sends nothing more, until the client closes it or
    the server stops."""


class Phase(StrEnum):
    """Where a `Stall` leaves a request."""

    REQUEST_BODY = "request_body"
    """The head is read and the body never is, so a large body stalls its
    writer."""

    HEAD = "head"
    """The whole request is read and never answered."""


class RangeMode(StrEnum):
    """How a `File` answers a request with a `Range` header."""

    HONOR = "honor"
    """A 206 with the bytes asked for; a 200 when `If-Range` names another
    validator; a 416 when the range starts past the end."""

    IGNORE = "ignore"
    """A 200 with the whole file, whatever the range."""

    UNSATISFIABLE = "unsatisfiable"
    """A 416 for every range."""

    EMPTY = "empty"
    """The head of the 206 that `HONOR` would send, and then the connection
    closes before a byte of the body."""


class Throttle(StrEnum):
    """A status of PubChem's `X-Throttling-Control` header, as it writes it."""

    GREEN = "Green"
    YELLOW = "Yellow"
    RED = "Red"
    BLACK = "Black"


@dataclass(frozen=True, slots=True)
class OriginUrl:
    """A URL on one of the scenario's origins or proxies, rendered on answering.

    Attributes:
        origin: The origin's or proxy's name.
        target: The path and query, starting with `/`.
        scheme: The scheme to write, `https` unless a test needs another,
            such as `http` for a redirect that must be refused.
    """

    origin: str
    target: str = "/"
    scheme: str = "https"


@dataclass(frozen=True, slots=True)
class DateAfter:
    """An HTTP date this many seconds after the answering clock's wall time.

    It is rounded down to the second, as an HTTP date is.

    Attributes:
        seconds: The seconds after the time of the answer.
    """

    seconds: float


type HeaderValue = str | OriginUrl | DateAfter
"""A header value as a scenario scripts it."""

type Header = tuple[str, HeaderValue]
"""A header's name and scripted value."""


def _check_headers(headers: tuple[Header, ...]) -> None:
    for name, value in headers:
        if not name or not name.isascii() or ":" in name or not name.isprintable():
            msg = f"a scripted header name is not a token: {name!r}"
            raise ValueError(msg)
        if isinstance(value, str) and any(char in value for char in "\r\n\0"):
            msg = f"the scripted {name} header holds a line break or a NUL"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Reply:
    """A response.

    With no other setting, the server sends the head and the whole body with
    a `Content-Length` (none for a 204 or a 304) and keeps the connection. A
    connection that the server will not keep is announced with
    `Connection: close`.

    A reply that a client could read in two ways is refused where it is
    built, so the server and the fake never answer one scenario differently.
    Those are an interim status, which a client never takes as the answer,
    and a body, a framing, or a length on a 204 or a 304. So are no framing
    on any other status, a body longer than it declares on a kept
    connection, and a reset after a whole response. A body cut short on a
    kept connection is allowed: the client waits for the rest, as for
    `End.HOLD`.

    Attributes:
        status: The status code, from 200 to 999; a code past 599 is one that
            the port's `Response` cannot carry.
        headers: The scripted headers, in order, before the framing headers.
        body: The body.
        framing: How the end of the body is marked; `None` picks `LENGTH`,
            or `NONE` for a 204 or a 304, the only statuses it may be.
        declared_length: The `Content-Length` to declare, if not the body's
            own length, for a body longer or shorter than it declares.
        send: How many bytes of the body to send before the answer ends, or
            `None` for all. A chunked body cut short never sends its last
            chunk.
        chunk: The size of the pieces that the body is written in, each one
            chunk when chunked, or `None` for one piece.
        end: What happens to the connection after the answer; `None` keeps
            it when the body is whole and framed, and closes it otherwise.
    """

    status: int
    headers: tuple[Header, ...] = ()
    body: bytes = b""
    framing: Framing | None = None
    declared_length: int | None = None
    send: int | None = None
    chunk: int | None = None
    end: End | None = None

    def __post_init__(self) -> None:
        """Check that the reply can be sent.

        Raises:
            ValueError: If the status, a header, or a size is out of range, or
                the reply is one that a client could read in two ways.
        """
        _check_status(self.status)
        _check_headers(self.headers)
        _check_sizes(self.declared_length, self.send, self.chunk)
        bodiless = self.status in _BODILESS
        if bodiless and (self.body or self.framing not in {None, Framing.NONE}):
            msg = "a 204 or a 304 carries no body and no framing"
            raise ValueError(msg)
        if not bodiless and self.framing is Framing.NONE:
            msg = "only a 204 or a 304 is framed with no body"
            raise ValueError(msg)
        if self.framing is Framing.CLOSE and self.end is End.KEEP:
            msg = "a body that ends with the connection cannot keep it"
            raise ValueError(msg)
        framing = self.framing or (Framing.NONE if bodiless else Framing.LENGTH)
        declared = (
            len(self.body) if self.declared_length is None else self.declared_length
        )
        sent = len(self.body) if self.send is None else min(self.send, len(self.body))
        if framing is Framing.LENGTH and sent > declared and self.end is End.KEEP:
            msg = "a body longer than it declares cannot keep its connection"
            raise ValueError(msg)
        whole = {
            Framing.LENGTH: sent >= declared,
            Framing.CHUNKED: sent == len(self.body),
            Framing.NONE: True,
            Framing.CLOSE: False,
        }[framing]
        if whole and self.end is End.RESET:
            raise ValueError(_RESET_AFTER_WHOLE)


def _check_status(status: int) -> None:
    if not _MIN_STATUS <= status <= _MAX_STATUS:
        msg = f"a scripted status is a final one, from 200 to 999, not {status}"
        raise ValueError(msg)


def _check_sizes(*sizes: int | None) -> None:
    for size in sizes:
        if size is not None and size < 0:
            msg = f"a size is zero or more, not {size}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class File:
    """A file, answered as a server that resumes downloads answers.

    A request without a `Range` header, or with one that does not ask for a
    single range of bytes, gets a 200 with the whole file. A range is
    answered as `ranges` says. A HEAD gets the head of the answer alone.

    Attributes:
        content: The file's bytes.
        etag: The `ETag` value as sent, with its quotes and any `W/` prefix,
            such as `strong_etag("v1")`, or `None` for none.
        last_modified: The `Last-Modified` value as sent, or `None`.
        headers: More scripted headers, after the validators.
        ranges: How a range is answered.
        if_range: Whether an `If-Range` that names another validator turns a
            range into a 200; `False` answers the range whatever it names.
        content_range: The `Content-Range` of every 206 in place of the true
            one, for a server that answers a range with the wrong bytes.
        send: How many bytes of the body to send before the answer ends, or
            `None` for all.
        chunk: The size of the pieces that the body is written in.
        end: What happens to the connection after the answer, as for `Reply`.
    """

    content: bytes
    etag: str | None = None
    last_modified: str | None = None
    headers: tuple[Header, ...] = ()
    ranges: RangeMode = RangeMode.HONOR
    if_range: bool = True
    content_range: str | None = None
    send: int | None = None
    chunk: int | None = None
    end: End | None = None

    def __post_init__(self) -> None:
        """Check the headers and sizes.

        Raises:
            ValueError: If a header or a size is out of range, or the whole
                file is to be followed by a reset.
        """
        _check_headers(self.headers)
        _check_sizes(self.send, self.chunk)
        if (
            self.end is End.RESET
            and self.send is None
            and self.ranges is not RangeMode.EMPTY
        ):
            raise ValueError(_RESET_AFTER_WHOLE)


@dataclass(frozen=True, slots=True)
class Trickle:
    """A response whose body trickles one byte at a time.

    The bytes are spaced by `interval` seconds of the system clock, so a read
    timeout longer than that never fires. Framed by the end of the connection
    or by chunks, the body never ends, and only an overall deadline ends the
    request. Framed by a length, it ends at that length, and the server then
    closes the connection; a trickle meant to go on declares a length that no
    test reaches. Each byte is `.`.

    Attributes:
        status: The status code, from 200, and neither 204 nor 304.
        headers: The scripted headers.
        interval: The seconds between two bytes.
        framing: `CLOSE` sends no length, `LENGTH` declares
            `declared_length`, and `CHUNKED` sends each byte as a chunk.
        declared_length: The length that a `LENGTH` framing declares, at
            least 1.
    """

    status: int = 200
    headers: tuple[Header, ...] = ()
    interval: float = 0.05
    framing: Framing = Framing.CLOSE
    declared_length: int | None = None

    def __post_init__(self) -> None:
        """Check that the trickle has a framing that lets it go on.

        Raises:
            ValueError: If the status cannot carry a body, the interval is not
                positive, the framing is `NONE`, or a `LENGTH` framing declares
                no length.
        """
        _check_status(self.status)
        if self.status in _BODILESS:
            msg = "a 204 or a 304 carries no body to trickle"
            raise ValueError(msg)
        _check_headers(self.headers)
        if not self.interval > 0:
            msg = "a trickle waits a positive interval between bytes"
            raise ValueError(msg)
        if self.framing is Framing.NONE:
            msg = "a trickle has a body"
            raise ValueError(msg)
        if (self.framing is Framing.LENGTH) != (self.declared_length is not None):
            msg = "a trickle declares a length exactly when it is framed by one"
            raise ValueError(msg)
        if self.declared_length is not None and self.declared_length < 1:
            msg = "a trickle framed by a length declares at least one byte"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Stall:
    """A request read and never answered.

    Attributes:
        phase: How much of the request is read.
    """

    phase: Phase = Phase.HEAD


@dataclass(frozen=True, slots=True)
class Drop:
    """A request read, then its connection ended with no answer.

    Attributes:
        reset: Whether the connection is reset; otherwise it is closed.
    """

    reset: bool = True


@dataclass(frozen=True, slots=True)
class Raw:
    """Bytes sent as the whole answer, after which the connection closes.

    They must not be a valid response: the fake transport reads any `Raw` as
    a malformed one.

    Attributes:
        data: The bytes.
    """

    data: bytes


type Step = Reply | File | Trickle | Stall | Drop | Raw
"""What answers one arrival at a route."""


@dataclass(frozen=True, slots=True)
class Route:
    """The answers to one origin's requests for one method and target.

    Attributes:
        origin: The origin's name.
        method: The method, in uppercase, such as `GET`.
        target: The request target as it arrives, path and query, such as
            `/a?b=1`.
        steps: The answers, the first to the first arrival and so on.
        repeat: Whether the last step answers every arrival after it; if
            not, those arrivals are unscripted.
    """

    origin: str
    method: str
    target: str
    steps: tuple[Step, ...]
    repeat: bool = True

    def __post_init__(self) -> None:
        """Check the route.

        Raises:
            ValueError: If the method is not upper case, the target does not
                start with `/`, or there is no step.
        """
        if _METHOD.fullmatch(self.method) is None:
            msg = f"a route's method is an uppercase token, not {self.method!r}"
            raise ValueError(msg)
        if not self.target.startswith("/") or not self.target.isprintable():
            msg = f"a route's target starts with / and is printable: {self.target!r}"
            raise ValueError(msg)
        if not self.steps:
            msg = "a route has at least one step"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Origin:
    """One origin: a TLS listener on loopback that answers as `localhost`.

    Attributes:
        name: The origin's name in the scenario.
        tls: The certificate it serves.
        listening: Whether it accepts connections; if not, its port is held
            and every connection to it is refused.
        connections: What it does with each connection that it accepts, the
            first with the first; every later one is served.
    """

    name: str
    tls: Tls = Tls.TRUSTED
    listening: bool = True
    connections: tuple[OnConnect, ...] = ()


@dataclass(frozen=True, slots=True)
class Proxy:
    """A minimal HTTP proxy that only tunnels, by CONNECT, to loopback.

    Attributes:
        name: The proxy's name in the scenario.
        credentials: The user and password that a `Proxy-Authorization`
            header must carry, or `None` to accept any request.
    """

    name: str
    credentials: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class Scenario:
    """Origins, proxies, and routes.

    Attributes:
        origins: The origins.
        routes: The routes; a request that matches none is unscripted.
        proxies: The CONNECT proxies.
    """

    origins: tuple[Origin, ...]
    routes: tuple[Route, ...] = ()
    proxies: tuple[Proxy, ...] = ()

    def __post_init__(self) -> None:
        """Check the names and the routes.

        Raises:
            ValueError: If a name is not lowercase letters, digits, and
                hyphens, two names are the same, a route names no origin of
                the scenario, or two routes have the same key.
        """
        names = [origin.name for origin in self.origins]
        names += [proxy.name for proxy in self.proxies]
        for name in names:
            if _NAME.fullmatch(name) is None:
                msg = f"a name is lowercase letters, digits, and hyphens: {name!r}"
                raise ValueError(msg)
        if len(set(names)) < len(names):
            msg = "two origins or proxies of a scenario have the same name"
            raise ValueError(msg)
        origins = {origin.name for origin in self.origins}
        keys: set[tuple[str, str, str]] = set()
        for route in self.routes:
            if route.origin not in origins:
                msg = f"a route names {route.origin!r}, which is not an origin"
                raise ValueError(msg)
            key = (route.origin, route.method, route.target)
            if key in keys:
                msg = (
                    f"two routes answer {route.method} {route.target} at {route.origin}"
                )
                raise ValueError(msg)
            keys.add(key)

    @property
    def names(self) -> tuple[str, ...]:
        """The names of the origins, then of the proxies, in order."""
        return (
            *(origin.name for origin in self.origins),
            *(proxy.name for proxy in self.proxies),
        )

    def origin(self, name: str) -> Origin | None:
        """Return the origin of a name.

        Args:
            name: The name.

        Returns:
            The origin, or `None` if no origin has that name.
        """
        return next((origin for origin in self.origins if origin.name == name), None)


@dataclass(frozen=True, slots=True)
class Incoming:
    """What an answer depends on of the request it answers.

    Attributes:
        method: The method.
        target: The request target.
        headers: Every header as received, in order.
    """

    method: str
    target: str
    headers: tuple[tuple[str, str], ...]

    def header(self, name: str) -> str | None:
        """Return the first value of a header.

        Args:
            name: The header's name, in any case.

        Returns:
            The value, or `None` if the header is absent.
        """
        key = name.lower()
        return next(
            (value for field, value in self.headers if field.lower() == key), None
        )


@dataclass(frozen=True, slots=True)
class Answer:
    """A response as it is to be sent, which `answer` reads from a step.

    Attributes:
        status: The status code.
        reason: The reason phrase.
        headers: Every header of the head, the framing headers included.
        body: The bytes of the body that are sent, after any cut.
        complete: Whether those bytes are the whole body that the head
            declares; a chunked body is complete when its last chunk is sent.
        framing: How the end of the body is marked.
        end: What happens to the connection after the body.
        chunk: The size of the pieces that the body is written in, or `None`.
        trickle: For a body that trickles, the seconds between its bytes,
            which follow `body`; otherwise `None`.
        limit: For a trickle framed by a length, how many bytes it sends
            before it ends; `None` for one that never ends.
    """

    status: int
    reason: str
    headers: tuple[tuple[str, str], ...]
    body: bytes
    complete: bool
    framing: Framing
    end: End
    chunk: int | None = None
    trickle: float | None = None
    limit: int | None = None


type Plan = Answer | Stall | Drop | Raw
"""What the server or the fake does for one arrival."""

UNSCRIPTED = Reply(
    404, headers=(("Content-Type", "text/plain"),), body=b"unscripted request\n"
)
"""The answer to a request that no route scripts. The server and the fake
also record that it was unscripted, and the server's check fails on it."""


def answer(
    step: Step, incoming: Incoming, ports: Mapping[str, int], now: datetime
) -> Plan:
    """Read what a step sends in answer to one request.

    Args:
        step: The step.
        incoming: The request.
        ports: The port of each origin and proxy, by name, for `OriginUrl`.
        now: The answering clock's wall time, in UTC, for `DateAfter`.

    Returns:
        The `Answer` that a `Reply`, `File`, or `Trickle` sends, or the step
        itself for a `Stall`, `Drop`, or `Raw`.
    """
    head_only = incoming.method == "HEAD"
    match step:
        case Reply():
            framing = step.framing or _default_framing(step.status)
            declared = (
                len(step.body) if step.declared_length is None else step.declared_length
            )
            return _finish(
                step.status,
                _render_all(step.headers, ports, now),
                step.body,
                _Shape(framing, declared, step.send, step.chunk, step.end),
                head_only=head_only,
            )
        case File():
            return _file(step, incoming, _render_all(step.headers, ports, now))
        case Trickle():
            framing_headers = _framing_headers(
                step.framing, step.declared_length or 0, End.CLOSE
            )
            if head_only:
                # A HEAD gets the head of the trickle alone, and no byte.
                return Answer(
                    status=step.status,
                    reason=_reason(step.status),
                    headers=(*_render_all(step.headers, ports, now), *framing_headers),
                    body=b"",
                    complete=True,
                    framing=Framing.NONE,
                    end=End.CLOSE,
                )
            return Answer(
                status=step.status,
                reason=_reason(step.status),
                headers=(*_render_all(step.headers, ports, now), *framing_headers),
                body=b"",
                complete=False,
                framing=step.framing,
                end=End.CLOSE,
                trickle=step.interval,
                limit=step.declared_length,
            )
        case Stall() | Drop() | Raw():
            return step


@dataclass(frozen=True, slots=True)
class _Shape:
    framing: Framing
    declared: int
    send: int | None
    chunk: int | None
    end: End | None


def _default_framing(status: int) -> Framing:
    return Framing.NONE if status in _BODILESS else Framing.LENGTH


def _reason(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown"


def _framing_headers(
    framing: Framing, declared: int, end: End
) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    if framing is Framing.LENGTH:
        found.append(("Content-Length", str(declared)))
    elif framing is Framing.CHUNKED:
        found.append(("Transfer-Encoding", "chunked"))
    if end is not End.KEEP:
        found.append(("Connection", "close"))
    return tuple(found)


def _finish(
    status: int,
    headers: tuple[tuple[str, str], ...],
    body: bytes,
    shape: _Shape,
    *,
    head_only: bool,
) -> Answer:
    sent = body if shape.send is None else body[: shape.send]
    framing = shape.framing
    if head_only:
        # The head declares the body that a GET would get; none follows it.
        sent, complete, whole, framing = b"", True, True, Framing.NONE
    elif shape.framing is Framing.LENGTH:
        complete = len(sent) >= shape.declared
        whole = len(sent) == shape.declared
    elif shape.framing is Framing.CHUNKED:
        complete = whole = shape.send is None or shape.send >= len(body)
    else:
        # A body that ends with the connection is whatever came before the
        # close, and one with no framing has none.
        complete, whole = True, shape.framing is not Framing.CLOSE
    natural = End.KEEP if whole else End.CLOSE
    end = shape.end or natural
    if end is End.RESET and complete and framing is not Framing.CLOSE:
        raise ValueError(_RESET_AFTER_WHOLE)
    return Answer(
        status=status,
        reason=_reason(status),
        headers=(*headers, *_framing_headers(shape.framing, shape.declared, end)),
        body=sent,
        complete=complete,
        framing=framing,
        end=end,
        chunk=shape.chunk,
    )


def _file(step: File, incoming: Incoming, extra: tuple[tuple[str, str], ...]) -> Answer:
    total = len(step.content)
    headers: list[tuple[str, str]] = []
    if step.etag is not None:
        headers.append(("ETag", step.etag))
    if step.last_modified is not None:
        headers.append(("Last-Modified", step.last_modified))
    if step.ranges is RangeMode.HONOR:
        headers.append(("Accept-Ranges", "bytes"))
    headers.extend(extra)
    head_only = incoming.method == "HEAD"
    wanted = _wanted_range(incoming, total)
    if_range = incoming.header("If-Range")
    if (
        wanted is None
        or step.ranges is RangeMode.IGNORE
        or (step.if_range and if_range is not None and not _validates(if_range, step))
    ):
        shape = _Shape(Framing.LENGTH, total, step.send, step.chunk, step.end)
        return _finish(200, tuple(headers), step.content, shape, head_only=head_only)
    start, last = wanted
    if step.ranges is RangeMode.UNSATISFIABLE or start >= total:
        headers.append(("Content-Range", f"bytes */{total}"))
        shape = _Shape(Framing.LENGTH, 0, None, None, step.end)
        return _finish(416, tuple(headers), b"", shape, head_only=head_only)
    part = step.content[start : last + 1]
    headers.append(
        ("Content-Range", step.content_range or f"bytes {start}-{last}/{total}")
    )
    if step.ranges is RangeMode.EMPTY:
        shape = _Shape(Framing.LENGTH, len(part), 0, None, step.end or End.CLOSE)
    else:
        shape = _Shape(Framing.LENGTH, len(part), step.send, step.chunk, step.end)
    return _finish(206, tuple(headers), part, shape, head_only=head_only)


def _wanted_range(incoming: Incoming, total: int) -> tuple[int, int] | None:
    # One range of bytes of a GET, as a resume asks for one; any other form is
    # ignored, as RFC 9110 lets a server ignore a range it does not support.
    if incoming.method != "GET":
        return None
    value = incoming.header("Range")
    match = None if value is None else _RANGE.fullmatch(value.strip())
    if match is None:
        return None
    start = int(match.group(1))
    if not match.group(2):
        return start, max(start, total - 1)
    last = int(match.group(2))
    if last < start:
        return None
    return start, max(start, min(last, total - 1))


def _validates(if_range: str, step: File) -> bool:
    # RFC 9110 section 13.1.5: an entity tag matches only by the strong
    # comparison, and a date only when it equals `Last-Modified` exactly.
    value = if_range.strip()
    if value.startswith(('"', "W/")):
        return (
            step.etag is not None
            and not value.startswith("W/")
            and not step.etag.startswith("W/")
            and value == step.etag
        )
    return step.last_modified is not None and value == step.last_modified


def render(value: HeaderValue, ports: Mapping[str, int], now: datetime) -> str:
    """Render one scripted header value.

    Args:
        value: The scripted value.
        ports: The port of each origin and proxy, by name.
        now: The answering clock's wall time, in UTC.

    Returns:
        The text that is sent.

    Raises:
        ValueError: If an `OriginUrl` names neither an origin nor a proxy.
    """
    match value:
        case str():
            return value
        case OriginUrl():
            port = ports.get(value.origin)
            if port is None:
                msg = f"the URL names {value.origin!r}, which the scenario lacks"
                raise ValueError(msg)
            return f"{value.scheme}://{LOCALHOST}:{port}{value.target}"
        case DateAfter():
            return http_date(now + timedelta(seconds=value.seconds))


def _render_all(
    headers: tuple[Header, ...], ports: Mapping[str, int], now: datetime
) -> tuple[tuple[str, str], ...]:
    return tuple((name, render(value, ports, now)) for name, value in headers)


class ScenarioState:
    """The arrivals counted so far at each route and origin of one scenario.

    The server and the fake each keep one, under their own lock.
    """

    def __init__(self, scenario: Scenario) -> None:
        """Count nothing yet.

        Args:
            scenario: The scenario.
        """
        self._routes = {
            (route.origin, route.method, route.target): (index, route)
            for index, route in enumerate(scenario.routes)
        }
        self._arrivals = [0] * len(scenario.routes)
        self._origins = {origin.name: origin for origin in scenario.origins}
        self._accepted = dict.fromkeys(self._origins, 0)

    def step(
        self, origin: str, method: str, target: str
    ) -> tuple[int, int, Step] | None:
        """Count one arrival and return the step that answers it.

        Args:
            origin: The origin's name.
            method: The method as received.
            target: The request target as received.

        Returns:
            The route's index, the step's index, and the step; or `None` if
            no route scripts the arrival.
        """
        found = self._routes.get((origin, method, target))
        if found is None:
            return None
        index, route = found
        arrival = self._arrivals[index]
        self._arrivals[index] += 1
        if arrival >= len(route.steps):
            if not route.repeat:
                return None
            arrival = len(route.steps) - 1
        return index, arrival, route.steps[arrival]

    def connection(self, origin: str) -> OnConnect:
        """Count one accepted connection and return what to do with it.

        Args:
            origin: The origin's name.

        Returns:
            The origin's behavior for that connection.
        """
        behaviors = self._origins[origin].connections
        count = self._accepted[origin]
        self._accepted[origin] = count + 1
        return behaviors[count] if count < len(behaviors) else OnConnect.SERVE


def html_page(status: int) -> bytes:
    """Return an HTML error page for a status, as a provider's server sends one.

    Args:
        status: The status code.

    Returns:
        The page, in UTF-8.
    """
    phrase = _reason(status)
    return (
        "<!DOCTYPE html>\n<html><head><title>"
        f"{status} {phrase}</title></head>\n<body><h1>{phrase}</h1>\n"
        "<p>The server cannot answer this request now.</p></body></html>\n"
    ).encode()


_PERCENTS = {
    Throttle.GREEN: 10,
    Throttle.YELLOW: 60,
    Throttle.RED: 80,
    Throttle.BLACK: 100,
}


def throttling(
    count: Throttle = Throttle.GREEN,
    time: Throttle = Throttle.GREEN,
    service: Throttle = Throttle.GREEN,
    *,
    percents: tuple[int, int, int] | None = None,
) -> Header:
    """Return PubChem's `X-Throttling-Control` header with chosen statuses.

    The format is the one PubChem sends, as in `Request Count status: Green
    (0%), Request Time status: Green (0%), Service status: Yellow (50%)`.

    Args:
        count: The Request Count status.
        time: The Request Time status.
        service: The Service status.
        percents: The three percentages, or `None` for ones that fit each
            status.

    Returns:
        The header.
    """
    shown = percents or (_PERCENTS[count], _PERCENTS[time], _PERCENTS[service])
    value = (
        f"Request Count status: {count} ({shown[0]}%), Request Time status:"
        f" {time} ({shown[1]}%), Service status: {service} ({shown[2]}%)"
    )
    return ("X-Throttling-Control", value)


def http_date(moment: datetime) -> str:
    """Format a time as an HTTP date, such as `Thu, 01 Jan 2026 00:00:00 GMT`.

    Args:
        moment: An aware time.

    Returns:
        The date, in GMT, rounded down to the second.
    """
    return format_datetime(moment.astimezone(UTC), usegmt=True)


def retry_after(value: int | str | datetime | DateAfter) -> Header:
    """Return a `Retry-After` header.

    Args:
        value: Seconds as a number; any text as it is, such as an absurdly
            large number; a time, written as an HTTP date; or a `DateAfter`.

    Returns:
        The header.
    """
    match value:
        case int():
            return ("Retry-After", str(value))
        case datetime():
            return ("Retry-After", http_date(value))
        case _:
            return ("Retry-After", value)


def redirect(
    status: int, location: HeaderValue, *, headers: tuple[Header, ...] = ()
) -> Reply:
    """Return a redirect with an HTML body.

    Args:
        status: The status, such as 301, 302, 303, 307, or 308.
        location: The `Location`, which may be empty or a fragment alone.
        headers: More headers, such as a `Retry-After`.

    Returns:
        The reply.
    """
    return Reply(
        status, headers=(("Location", location), *headers), body=html_page(status)
    )


def set_cookie(name: str = "ncbi_sid", value: str = "fault-session") -> Header:
    """Return a `Set-Cookie` header for a cookie that lasts a year.

    Args:
        name: The cookie's name.
        value: Its value.

    Returns:
        The header.
    """
    return ("Set-Cookie", f"{name}={value}; Path=/; Max-Age=31536000")


def strong_etag(tag: str) -> str:
    """Return a strong entity tag, such as `"v1"`.

    Args:
        tag: The opaque tag.

    Returns:
        The tag in quotes.
    """
    return f'"{tag}"'


def weak_etag(tag: str) -> str:
    """Return a weak entity tag, such as `W/"v1"`.

    Args:
        tag: The opaque tag.

    Returns:
        The tag in quotes after `W/`.
    """
    return f'W/"{tag}"'


def gzip_member(data: bytes) -> bytes:
    """Compress data as one gzip member, with no time in its header.

    Args:
        data: The data.

    Returns:
        The member.
    """
    return gzip.compress(data, mtime=0)


def gzip_members(*parts: bytes) -> bytes:
    """Compress each part as a member of its own, one after another.

    Args:
        *parts: The parts, in order.

    Returns:
        The members, which decode to the parts joined.
    """
    return b"".join(gzip_member(part) for part in parts)


def gzip_truncated(data: bytes, *, drop: int = 8) -> bytes:
    """Compress data as one member and cut bytes from its end.

    Args:
        data: The data.
        drop: How many bytes to cut; the default 8 cuts the trailer alone,
            which holds the checksum and the length.

    Returns:
        The truncated member.
    """
    return gzip_member(data)[:-drop]


def gzip_trailed(data: bytes, trailer: bytes = b"trailing bytes") -> bytes:
    """Compress data as one member and append bytes that are not gzip.

    Args:
        data: The data.
        trailer: The bytes to append.

    Returns:
        The member, then the trailer.
    """
    return gzip_member(data) + trailer


def gzip_bomb(decoded_size: int) -> bytes:
    """Compress zeros into a small member that decodes to a large size.

    Args:
        decoded_size: The size it decodes to, in bytes.

    Returns:
        The member: about a thousandth of its decoded size.
    """
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    zeros = bytes(_BOMB_CHUNK)
    parts: list[bytes] = []
    remaining = decoded_size
    while remaining > 0:
        parts.append(compressor.compress(zeros[: min(remaining, _BOMB_CHUNK)]))
        remaining -= _BOMB_CHUNK
    parts.append(compressor.flush())
    return b"".join(parts)


def seeded_bytes(seed: str, size: int) -> bytes:
    """Return bytes that one seed always gives, for synthetic file contents.

    Args:
        seed: The seed.
        size: How many bytes.

    Returns:
        The bytes, from SHAKE-256 of the seed.
    """
    return hashlib.shake_256(seed.encode()).digest(size)

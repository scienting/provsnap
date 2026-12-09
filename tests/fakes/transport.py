# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An in-memory `Transport` that answers from a fault scenario (ADR 0008).

The fake answers each request as the fault server would answer it for the
same scenario. It reads each step with `fault.scenarios.answer`, as the
server does, and it keeps an arrival log of the server's own form, so a test
reads the fake and the server alike. Where the server would make the real
transport fail, the fake raises the typed error that the contract suite
expects of every transport. It opens no socket and decodes nothing.

What it does, in the order the port's contract asks:

- Before any exchange it refuses, with `UrlNotAllowedError`, a URL that the
  URL rules refuse or whose origin it was not built for, and a credential
  bound to an origin other than the request's own. It refuses, as misuse
  (`InternalError`), a credential sent as the identifying header, which the
  transport writes itself.
- It records the request with the complete header set that a transport
  sends. That is `Host`, the identifying `User-Agent` of ADR 0034 with its
  contact, and `Accept-Encoding`, which is `gzip` only for an API request to
  an API host without a `Range` and `identity` otherwise. Then come the
  caller's headers, the credential, and a `Content-Length` for a POST.
- It models a pool of kept-alive connections for each origin, so an
  origin's scripted behavior on connecting applies to each new connection
  only, as on the server.
- It refuses a `Content-Encoding` that was not asked for before it hands on a
  byte, and hands every other body on as served.
- A stall waits out the policy's timeout for its phase on the event loop's
  own time and then raises `PhaseTimeoutError`, so a test that needs a short
  one passes a policy with short timeouts, as it would to the real
  transport. A body cut short on a connection that the server keeps, or
  holds, is such a stall: the client waits for the rest.
- Some ends raise `ProtocolError`, since no response, or a broken one, is a
  malformed response. They are a connection that ends after the request and
  before a whole response head, and a body cut short by the end of its
  connection. So is a body framed by the end of its connection that a reset
  ends.
- A trickle yields one byte per interval, without end unless a length frames
  it.
- Its typed errors carry no count of attempts, as a transport's do: the
  polite client, which counts them, adds it.

Where a real connection's outcome would depend on the machine, the fake
raises `UnsettledFaultError` rather than pick one, so no scenario gets two
answers. That is a request body that the server never reads and that is
larger than any machine's socket buffers surely hold, 64 KiB, and smaller
than they surely do not, 64 MiB: its writer may stall, or its reader may.
The scenario types refuse every other shape that a client could read in two
ways where the step is built.
"""

import itertools
import re
from collections import defaultdict
from collections.abc import AsyncGenerator, Collection, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Self

import anyio
import anyio.lowlevel

import provsnap
from fault.scenarios import (
    LOCALHOST,
    UNSCRIPTED,
    Answer,
    Drop,
    End,
    Framing,
    Incoming,
    OnConnect,
    Phase,
    Raw,
    Scenario,
    ScenarioState,
    Stall,
    Tls,
    answer,
)
from fault.server import Arrival, ArrivalLog, Closer, ConnectionRecord, Handshake
from provsnap._clock import SystemClock
from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    ConnectFailedError,
    EncodingRefusedError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.policy import POLICIES, HostKind, PolicyTable, Timeouts
from provsnap._net.urls import ParsedUrl, UrlOrigin, parse_url, redact_url
from provsnap._ports import (
    Clock,
    ContentEncoding,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
)

DEFAULT_CONTACT = "hello@scient.ing"
"""The contact that the identifying header carries unless another is given
(ADR 0034)."""

FIRST_PORT = 20001
"""The port of a scenario's first origin in the fake; the others follow."""

_CONTACT = re.compile(r"[\x20-\x27\x2a-\x3a\x3c-\x5b\x5d-\x7e]{1,128}")
# A body that the server never reads stalls its writer only once the socket
# buffers are full: at most 64 KiB never does, and at least 64 MiB always does.
_SURELY_BUFFERED = 64 * 1024
_SURELY_STALLED = 64 * 1024 * 1024
# The only header that the transport writes and a `Credential` may name; the
# others are refused when the credential is made.
_IDENTIFYING = "user-agent"
_MAX_STATUS = 599


class UnsettledFaultError(AssertionError):
    """A fault for which no typed error is settled, so the fake has none."""


def fake_ports(scenario: Scenario) -> dict[str, int]:
    """Return the port of each origin and proxy that the fake gives it.

    Args:
        scenario: The scenario.

    Returns:
        `FIRST_PORT` and those after it, in the scenario's order of names.
    """
    return {name: FIRST_PORT + index for index, name in enumerate(scenario.names)}


def user_agent(contact: str = DEFAULT_CONTACT) -> str:
    """Return the identifying header's value that a transport sends.

    Args:
        contact: The contact.

    Returns:
        `provsnap/<version> (+https://github.com/scienting/provsnap; <contact>)`.
    """
    home = "https://github.com/scienting/provsnap"
    return f"provsnap/{provsnap.__version__} (+{home}; {contact})"


class _Timeout(StrEnum):
    CONNECT = "connect"
    READ = "read"
    WRITE = "write"


_UNSETTLED_BODY = (
    "a request body from 64 KiB to 64 MiB that the server never reads, whose"
    " stall may come in the write phase or the read phase"
)


class _Ending(Enum):
    COMPLETE = auto()
    SHORT = auto()
    HOLD = auto()


@dataclass(frozen=True, slots=True)
class _Sent:
    """A request as the fake sends it."""

    parsed: ParsedUrl
    name: str | None
    shown: RedactedUrl
    headers: tuple[tuple[str, str], ...]
    body: bytes | None
    gzip: bool
    timeouts: Timeouts

    def connect_failed(self) -> ConnectFailedError:
        msg = f'could not connect to {self.parsed.origin} for "{self.shown}"'
        return ConnectFailedError(msg, url=self.shown)

    def tls_failed(self) -> TlsFailedError:
        msg = (
            f'the certificate of {self.parsed.origin} did not verify for "{self.shown}"'
        )
        return TlsFailedError(msg, url=self.shown)

    def timed_out(self, phase: _Timeout) -> PhaseTimeoutError:
        msg = f'the {phase} timeout passed for "{self.shown}"'
        return PhaseTimeoutError(msg, url=self.shown)

    def broken(self) -> ProtocolError:
        msg = f'the response to "{self.shown}" broke the HTTP protocol'
        return ProtocolError(msg, url=self.shown)

    def encoding_refused(self) -> EncodingRefusedError:
        msg = (
            f'the response to "{self.shown}" has a content encoding that was not'
            " asked for"
        )
        return EncodingRefusedError(msg, url=self.shown)

    def unsettled(self, fault: str) -> UnsettledFaultError:
        return UnsettledFaultError(
            f"no typed error is settled for {fault}, at {self.shown}"
        )


class FakeTransport:
    """A `Transport` that answers from a scenario, in memory."""

    def __init__(  # noqa: PLR0913 - the transport's settings, each a keyword
        self,
        scenario: Scenario,
        *,
        ports: Mapping[str, int] | None = None,
        policies: PolicyTable = POLICIES,
        allowed: Collection[UrlOrigin] | None = None,
        contact: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Make the fake.

        Args:
            scenario: What it answers.
            ports: The port of each origin and proxy, by name; those of
                `fake_ports` when `None`.
            policies: The policies, which say whether an origin is an API
                host and give its timeouts and safe query parameters.
            allowed: The origins it is built for; every origin of the
                scenario when `None`.
            contact: The contact that the identifying header carries;
                `DEFAULT_CONTACT` when `None`.
            clock: What stamps its log and renders a `DateAfter`; the
                system's clocks when `None`.

        Raises:
            InternalError: If the contact is not printable ASCII of 1 to 128
                characters without a parenthesis, semicolon, or backslash.
        """
        chosen = DEFAULT_CONTACT if contact is None else contact
        if _CONTACT.fullmatch(chosen) is None:
            msg = (
                "the contact must be 1 to 128 printable ASCII characters with no"
                " parenthesis, semicolon, or backslash"
            )
            raise InternalError(msg)
        self._scenario = scenario
        self._ports = dict(fake_ports(scenario) if ports is None else ports)
        self._origins = {
            origin.name: UrlOrigin(LOCALHOST, self._ports[origin.name])
            for origin in scenario.origins
        }
        self._names = {origin: name for name, origin in self._origins.items()}
        self._allowed = frozenset(
            self._origins.values() if allowed is None else allowed
        )
        self._policies = policies
        self._user_agent = user_agent(chosen)
        self._clock: Clock = clock or SystemClock()
        self._state = ScenarioState(scenario)
        self.log = ArrivalLog(self._clock)
        self._idle: defaultdict[str, list[int]] = defaultdict(list)

    @property
    def arrivals(self) -> tuple[Arrival, ...]:
        """Every request so far, as the server would log it."""
        return self.log.arrivals

    @property
    def connections(self) -> tuple[ConnectionRecord, ...]:
        """Every connection so far, as the server would log it."""
        return self.log.connections

    @property
    def ports(self) -> dict[str, int]:
        """The port of each origin and proxy, by name."""
        return dict(self._ports)

    def origin(self, name: str) -> UrlOrigin:
        """Return the origin of a name.

        Args:
            name: The origin's name.

        Returns:
            `https://localhost:<port>`, as an origin.
        """
        return self._origins[name]

    def url(self, name: str, target: str = "/") -> str:
        """Return a URL on an origin.

        Args:
            name: The origin's name.
            target: The path and query.

        Returns:
            The URL.
        """
        return f"{self._origins[name]}{target}"

    def check(self) -> None:
        """Fail if a request was unscripted, as the server's check does.

        Raises:
            AssertionError: Naming each unscripted request.
        """
        unscripted = self.log.unscripted
        if unscripted:
            msg = "the fake transport saw " + "; ".join(
                f"an unscripted {arrival.method} {arrival.target} at {arrival.origin}"
                for arrival in unscripted
            )
            raise AssertionError(msg)

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send one request to the scenario.

        Args:
            request: The request.

        Returns:
            A context that yields the response once its head has arrived, and
            closes it when it exits.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        sent = self._prepare(request)
        connection = await self._connect(sent)
        response, body = await self._respond(request, sent, connection)
        try:
            yield response
        finally:
            self._release(sent, connection, body)

    def _prepare(self, request: Request) -> _Sent:
        parsed = parse_url(request.url, self._allowed)
        group = self._policies.group_for(parsed.origin)
        host = self._policies.host_for(parsed.origin)
        shown = redact_url(parsed, group.safe_params)
        credential = request.credential
        extra: tuple[tuple[str, str], ...] = ()
        if credential is not None:
            if credential.origin != parsed.origin:
                msg = (
                    f"the credential for {credential.origin} may not be sent to"
                    f' "{shown}"'
                )
                raise UrlNotAllowedError(msg, url=shown)
            if credential.header.lower() == _IDENTIFYING:
                msg = (
                    "a credential may not be sent as the identifying header, which"
                    " the transport sets"
                )
                raise InternalError(msg)
            extra = ((credential.header, credential.secret),)
        gzip = (
            request.response_class is ResponseClass.API
            and host.kind is HostKind.API
            and "range" not in request.headers
        )
        length: tuple[tuple[str, str], ...] = ()
        if request.method is Method.POST:
            length = (("Content-Length", str(len(request.body or b""))),)
        headers = (
            ("Host", parsed.origin.authority),
            ("User-Agent", self._user_agent),
            ("Accept-Encoding", "gzip" if gzip else "identity"),
            *request.headers,
            *extra,
            *length,
        )
        body = (request.body or b"") if request.method is Method.POST else None
        return _Sent(
            parsed=parsed,
            name=self._names.get(parsed.origin),
            shown=shown,
            headers=headers,
            body=body,
            gzip=gzip,
            timeouts=group.numbers.timeouts,
        )

    async def _connect(self, sent: _Sent) -> int:
        await anyio.lowlevel.checkpoint()
        origin = None if sent.name is None else self._scenario.origin(sent.name)
        if sent.name is None or origin is None or not origin.listening:
            raise sent.connect_failed()
        idle = self._idle[sent.name]
        if idle:
            return idle.pop(0)
        connection = self.log.open(sent.name)
        behavior = self._state.connection(sent.name)
        if behavior is OnConnect.STALL:
            try:
                await anyio.sleep(sent.timeouts.connect)
            finally:
                self.log.close(connection, Closer.CLIENT)
            raise sent.timed_out(_Timeout.CONNECT)
        if behavior is not OnConnect.SERVE:
            self.log.close(connection, Closer.SERVER)
            raise sent.connect_failed()
        if origin.tls is not Tls.TRUSTED:
            self.log.handshake(connection, Handshake.FAILED)
            self.log.close(connection, Closer.CLIENT)
            raise sent.tls_failed()
        self.log.handshake(connection, Handshake.DONE)
        return connection

    async def _respond(
        self, request: Request, sent: _Sent, connection: int
    ) -> tuple[Response, "_Body"]:
        if sent.name is None:
            raise sent.connect_failed()
        incoming = Incoming(request.method.value, sent.parsed.target, sent.headers)
        found = self._state.step(sent.name, incoming.method, incoming.target)
        step = UNSCRIPTED if found is None else found[2]
        stalled = isinstance(step, Stall) and step.phase is Phase.REQUEST_BODY
        seq = self.log.arrive(
            connection,
            sent.name,
            incoming,
            None if stalled else sent.body or b"",
            scripted=found is not None,
            route=None if found is None else found[0],
            step=None if found is None else found[1],
        )
        try:
            plan = answer(step, incoming, self._ports, self._clock.wall())
        except ValueError:
            self.log.close(connection, Closer.SERVER)
            raise
        try:
            return await self._head(sent, plan, seq, connection)
        except BaseException:
            closer = Closer.SERVER if isinstance(plan, Drop | Raw) else Closer.CLIENT
            self.log.close(connection, closer)
            raise

    async def _head(
        self, sent: _Sent, plan: Answer | Stall | Drop | Raw, seq: int, connection: int
    ) -> tuple[Response, "_Body"]:
        await anyio.lowlevel.checkpoint()
        size = len(sent.body or b"")
        match plan:
            case Stall(phase=Phase.REQUEST_BODY) if size >= _SURELY_STALLED:
                await anyio.sleep(sent.timeouts.write)
                raise sent.timed_out(_Timeout.WRITE)
            case Stall(phase=Phase.REQUEST_BODY) if size > _SURELY_BUFFERED:
                raise sent.unsettled(_UNSETTLED_BODY)
            case Stall():
                await anyio.sleep(sent.timeouts.read)
                raise sent.timed_out(_Timeout.READ)
            case Drop() | Raw():
                raise sent.broken()
            case Answer():
                pass
        if plan.status > _MAX_STATUS:
            raise sent.broken()
        headers = Headers(plan.headers)
        encoding = _encoding(headers, gzip=sent.gzip)
        if encoding is None:
            raise sent.encoding_refused()
        body = _Body(self.log, sent, plan, seq, connection)
        response = Response(
            status=plan.status,
            headers=headers,
            content_encoding=encoding,
            body=body,
            attempts_used=1,
            url=sent.parsed.text,
        )
        return response, body

    def _release(self, sent: _Sent, connection: int, body: "_Body") -> None:
        if sent.name is None:
            return
        if body.finished and body.plan.end is End.KEEP:
            self._idle[sent.name].append(connection)
        elif body.finished and body.plan.end is not End.HOLD:
            self.log.close(connection, Closer.SERVER)
        else:
            self.log.close(connection, Closer.CLIENT)


def _encoding(headers: Headers, *, gzip: bool) -> ContentEncoding | None:
    # Content encodings are compared without regard to case (RFC 9110 section
    # 8.4.1), and a list of them is never one that was asked for.
    values = headers.get_all("Content-Encoding")
    if not values:
        return ContentEncoding.IDENTITY
    token = values[0].strip().lower() if len(values) == 1 else ""
    if token == ContentEncoding.IDENTITY:
        return ContentEncoding.IDENTITY
    if token == ContentEncoding.GZIP and gzip:
        return ContentEncoding.GZIP
    return None


def _ending(plan: Answer) -> _Ending:
    if plan.framing is Framing.NONE:
        return _Ending.COMPLETE
    if plan.framing is Framing.CLOSE:
        return {
            End.HOLD: _Ending.HOLD,
            End.RESET: _Ending.SHORT,
        }.get(plan.end, _Ending.COMPLETE)
    if plan.complete:
        return _Ending.COMPLETE
    # The rest of a body cut short never comes on a connection that the server
    # keeps or holds, so the client waits for it; one that ends breaks it.
    return _Ending.SHORT if plan.end in {End.CLOSE, End.RESET} else _Ending.HOLD


def _declared(plan: Answer) -> int | None:
    if plan.framing is not Framing.LENGTH:
        return None
    return int(Headers(plan.headers).get("Content-Length") or 0)


class _Body:
    """The body of a fake response, as an async iterator of its bytes."""

    def __init__(
        self, log: ArrivalLog, sent: _Sent, plan: Answer, seq: int, connection: int
    ) -> None:
        self.plan = plan
        self._log = log
        self._sent = sent
        self._seq = seq
        self._connection = connection
        declared = _declared(plan)
        # A body longer than its head declares is read only as far as the head
        # says; the rest is never part of the response.
        data = plan.body if declared is None else plan.body[:declared]
        step = plan.chunk or len(data) or 1
        self._pieces = [
            data[start : start + step] for start in range(0, len(data), step)
        ]
        self._index = itertools.count()
        self._trickled = 0
        self._ending = _ending(plan)
        self.finished = (
            not self._pieces
            and plan.trickle is None
            and self._ending is _Ending.COMPLETE
        )

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        await anyio.lowlevel.checkpoint()
        index = next(self._index)
        if index < len(self._pieces):
            piece = self._pieces[index]
            self._log.sent(self._seq, len(piece))
            return piece
        if self.plan.trickle is not None:
            if self.plan.limit is not None and self._trickled >= self.plan.limit:
                self.finished = True
                raise StopAsyncIteration
            if self._trickled:
                await anyio.sleep(self.plan.trickle)
            self._trickled += 1
            self._log.sent(self._seq, 1)
            return b"."
        match self._ending:
            case _Ending.COMPLETE:
                self.finished = True
                raise StopAsyncIteration
            case _Ending.HOLD:
                await anyio.sleep(self._sent.timeouts.read)
                raise self._sent.timed_out(_Timeout.READ)
            case _Ending.SHORT:
                raise self._sent.broken()

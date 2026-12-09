# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The polite client, which wraps any transport and is one itself.

ADR 0032 splits the network edge in two. A transport sends one request to
one allowlisted origin and does nothing more. This client wraps any
transport, satisfies the same `Transport` port, and does the rest of what
keeps provsnap polite and safe (ADR 0033), so an adapter's context can hold
it (ADR 0031). It is bound to a set of origins, and it refuses every other.

**The gates.** Every request that goes out passes five gates in this order:
a first attempt, a retry, a redirect hop, and a range request alike.

1. The URL rules of `provsnap._net.urls`, against the origins that the
   client is bound to. A request for any other origin is a defect of its
   caller, `UrlNotAllowedError`; a hop to one is `RedirectRefusedError`.
   A request may name its own origins, as an adapter's context names the
   adapter's hosts, and it is held to them too. A first URL to an origin of
   the client that the request does not name is refused with
   `UrlNotAllowedError`, and a hop to one with `RedirectRefusedError`, since
   the provider chose the hop. So no adapter reaches the host of another
   adapter through the client they share, even by a redirect (ADR 0032).
2. A host that serves named files only is never asked for a directory
   (ADR 0061).
3. The request counts toward its host's ceiling, where the caller set one,
   and the request that would pass it is not sent: `CeilingExceededError`
   (ADR 0062). The count is reserved at this gate, so that requests that
   wait at once cannot pass the ceiling together, and it is given back if
   the request is not sent after all.
4. A concurrency slot of the limit group, from the client's own capacity
   limiter for the group. A call takes one for its first request and holds
   it until its response is closed, its retries and hops included.
5. A rate slot. The limiter admits the request against the group's stored
   time, which every run of the user shares through the host lock
   (ADR 0063), and the request is sent at once, with nothing awaited
   between its admission and its send. Its event is stamped with the time
   of its admission. The admission is decided in a worker thread. Once it
   is handed back, the client checks the group's count of changes, and if
   a response has since paused the group, slowed its rate, or opened its
   breaker, the request asks for its admission again.

**The host lock.** The stored time's synchronous `update` runs in a worker
thread (ADR 0009). When another process holds the lock, the client waits
the policy's `lock_retry` through the `Clock` port and tries again, and it
records the whole time it spent trying as one `wait` event. The client
lets one of its own updates of a group run at a time, so its requests
never make each other wait that way.

**Feedback.** A response head is handed to the limiter before the task
that received it yields again, so no later admission runs on the old
state. A pause that the response drew, or a slower rate, is written to the
stored time at once, and every run of the user waits it out. The write is
shielded, within the policy's `close_grace`, so that a cancellation of the
call cannot keep a pause from the other runs. Each change
of a group's throttling status or rate in force, and each pause, is
recorded as a `throttle` event once the stored time holds it (ADR 0060).

**Retries.** The retry rules of `provsnap._net.retry` decide what follows
each attempt, with the limiter's verdict on the circuit breaker first, so
an open breaker ends a request before any other rule (ADR 0064). A retry
first waits out a backoff through the `Clock` port, and then passes every
gate again.
Every attempt starts again at the request's own URL: a retry restarts a
chain of redirects, and its hops are numbered anew. A request that states
fewer than five attempts left repeats a call that failed after its
response, and it first waits the backoff of the call's last failed
attempt. Every typed error that reaches the caller states how many
attempts of the request it used, so a reader that repeats the call can
pass on what is left.

**Hops.** A response of status 301, 302, 303, 307, or 308 with a
`Location` is a hop, followed here by hand: the location is resolved by
`provsnap._net.urls.resolve_redirect`, and the hop passes every gate. The
response that the client returns carries the URL of the last hop followed,
or the request's own when none was, so that a download resumes only where
its file began. At
most the policy's `max_hops` are followed in one attempt. A 303 becomes a
GET with no body, or stays a HEAD. A 301 or a 302 keeps a GET or a HEAD
and refuses a POST, whose query would be lost as a GET. A 307 or a 308
keeps its method and its body, and a hop that would carry a body to
another origin is refused. A hop keeps the caller's `Accept`, `Range`, and
`If-Range`, and its `Content-Type` only beside the body it describes. Its
credential goes only to the credential's own origin, so a hop to another
origin carries no credential and no body (ADR 0065). A redirect that
states a `Retry-After` pauses its own group, and its hop is not sent before
that pause ends, whichever group the hop goes to. A redirect that states
more than one `Location` is a malformed response, `ProtocolError`: it is
not retried, since its head arrived, and it counts toward the breaker.

**Deadlines.** Each call has an overall deadline. It is the request's
own, or else, for an API request, the `api_deadline` of its policy. A
download's request must state its own. The deadline's clock starts when
the call is first admitted. Its time runs through every exchange, the
body that the caller reads included, and through each backoff before a
retry. It does not run while the call waits for the host lock, a rate
slot, or a pause (ADR 0064). Each stretch from an admission to the end of
its exchange runs under a cancel scope with the time that is left, on the
event loop's own time. The close of an exchange that is not final counts
too, and a backoff counts its own length. A backoff longer than what is
left fails the call at once, and so does the next request of a call
whose time is spent.

**Events.** The client records `opened` when it opens, with what the
transport reports of itself (`TransportInfo`) and the rate in force for
each limit group that it is bound to. It records `closed` on every way out
of its context, with no await before it, so that no cancellation can stop
it. Between them come an `attempt` or a
`hop` event for each request sent, once its exchange has ended, and a
`wait` event for each wait through the `Clock` port. Every URL in an event
is in redacted form, with only the query parameters that the group's
policy marks safe (ADR 0065), and the sink is called on the event loop
(ADR 0066).

A client belongs to one event loop: open it, send through it, and close it
in one loop.
"""

import re
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Collection,
    Generator,
    Mapping,
)
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self

import anyio
import anyio.lowlevel
from anyio import to_thread

from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._net.body import has_content
from provsnap._net.errors import (
    CeilingExceededError,
    DeadlineExceededError,
    ListingRefusedError,
    NetworkError,
    ProtocolError,
    RedactedUrl,
    RedirectRefusedError,
    TooManyRedirectsError,
    UrlNotAllowedError,
)
from provsnap._net.events import (
    AttemptEvent,
    ClosedEvent,
    EventSink,
    GroupRate,
    HeaderState,
    HopEvent,
    NetEvent,
    OpenedEvent,
    ThrottleEvent,
    ThrottleStatus,
    TransportInfo,
    WaitEvent,
    WaitReason,
)
from provsnap._net.limiter import (
    Admission,
    Admitted,
    Feedback,
    GroupState,
    Instant,
    Politeness,
    Refused,
    StoredTime,
    Verdict,
    try_admit,
    try_hold,
)
from provsnap._net.policy import GroupPolicy, PolicyTable
from provsnap._net.retry import (
    REDIRECT_STATUSES,
    Attempt,
    Fail,
    RandomSource,
    Retries,
    Retry,
)
from provsnap._net.urls import (
    ParsedUrl,
    UrlOrigin,
    parse_url,
    redact_target,
    redact_url,
    resolve_redirect,
)
from provsnap._ports import (
    MAX_ATTEMPTS,
    Clock,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
    Transport,
)

KEPT_ON_A_HOP = frozenset({"accept", "range", "if-range"})
"""The caller's headers, in lowercase, that every redirect hop keeps."""

_CONTENT_TYPE = "content-type"
_LOCATION = "Location"
_RANGE = "Range"
# The one form of `Range` that an event holds, as a resume sends it.
_BYTE_RANGE = re.compile(r"bytes=[0-9]+-[0-9]*")
_SEE_OTHER = 303
_KEEPS_THE_METHOD = frozenset({307, 308})


@dataclass(eq=False)
class _Group:
    """What the client keeps for one limit group that it is bound to.

    Attributes:
        policy: The group's policy.
        state: The group's politeness state, which the process shares.
        retries: The retry rules, with the client's random source.
        slots: The client's concurrency slots for the group.
        updates: Lets one of the client's updates of the stored time run at
            a time.
        status: The worst recent throttling status last recorded.
        rate: The rate in force last recorded.
    """

    policy: GroupPolicy
    state: GroupState
    retries: Retries
    slots: anyio.CapacityLimiter
    updates: anyio.Lock
    status: ThrottleStatus | None
    rate: float

    @property
    def name(self) -> str:
        """The group's name."""
        return self.policy.name


@dataclass(eq=False, kw_only=True)
class _Call:
    """One call of `PoliteClient.send`, from its gates to its response's close.

    Attributes:
        request: The request as the caller gave it.
        url: Its URL, parsed.
        group: Its limit group.
        deadline: Its overall deadline, in seconds from its first admission.
        remaining: The seconds of the deadline that are left.
        used: How many of the request's attempts have been sent.
        slot: The object that holds the call's concurrency slot, or `None`
            before it takes one.
    """

    request: Request
    url: ParsedUrl
    group: _Group
    deadline: float
    remaining: float
    used: int = 0
    slot: object | None = None

    @property
    def shown(self) -> RedactedUrl:
        """The request's URL in redacted form."""
        return redact_url(self.url, self.group.policy.safe_params)

    def deadline_passed(self) -> DeadlineExceededError:
        """Return the error that ends a call whose deadline passed.

        Returns:
            The error.
        """
        msg = (
            f'the request to "{self.shown}" did not end within its deadline of'
            f" {self.deadline:g} s from its admission"
        )
        return DeadlineExceededError(msg, url=self.shown, attempts_used=self.used)


@dataclass(eq=False, kw_only=True)
class _Send:
    """One request that a call sends: an attempt's first, or a hop.

    Attributes:
        url: The URL sent, parsed.
        request: The request handed to the transport.
        group: The URL's limit group.
        number: The attempt's number among the request's own, from 1.
        hop: The hop's number within its attempt, or 0 for the attempt's
            first request.
        stack: What closes the exchange.
        at: The moment of its admission, once it has been admitted.
        status: The response's status, once its head has come.
        reading: The throttling status that the response reported.
        body_bytes: The bytes of the response's body handed to the caller.
        error: The code of the error that ended the exchange, if any.
    """

    url: ParsedUrl
    request: Request
    group: _Group
    number: int
    hop: int = 0
    stack: AsyncExitStack = field(default_factory=AsyncExitStack)
    at: Instant | None = None
    status: int | None = None
    reading: ThrottleStatus | HeaderState | None = None
    body_bytes: int = 0
    error: str | None = None

    @property
    def shown(self) -> RedactedUrl:
        """The URL sent, in redacted form."""
        return redact_url(self.url, self.group.policy.safe_params)

    @property
    def target(self) -> RedactedUrl:
        """The URL's path and query, in redacted form, as an event holds them."""
        return redact_target(self.url, self.group.policy.safe_params)

    @property
    def byte_range(self) -> str | None:
        """The `Range` that the request sent, in the one form an event holds."""
        value = self.request.headers.get(_RANGE)
        if value is None or _BYTE_RANGE.fullmatch(value) is None:
            return None
        return value

    def failed(self, error: BaseException) -> None:
        """Note the code of the error that ended the exchange, if it has one.

        Args:
            error: What ended it.
        """
        if self.error is None and isinstance(error, ProvsnapError):
            self.error = error.code


@dataclass(frozen=True, slots=True)
class _Head:
    """A response head, as the limiter took it in.

    Attributes:
        response: The transport's response, still open.
        feedback: What the head did to its limit group.
        at: The moment the head was taken in.
    """

    response: Response
    feedback: Feedback
    at: Instant


@dataclass(frozen=True, slots=True)
class _Final:
    """Hand this response to the caller."""

    response: Response
    success: bool


@dataclass(frozen=True, slots=True)
class _Hop:
    """Follow a redirect with this request, once the pause it drew has ended.

    Attributes:
        send: The hop.
        pause: The redirecting group and the monotonic time its pause ends,
            for a hop to another group, or `None`.
    """

    send: _Send
    pause: tuple[_Group, float] | None


@dataclass(frozen=True, slots=True)
class _Again:
    """Try the request again, from its own URL, after this backoff.

    Attributes:
        backoff: The seconds to wait first.
    """

    backoff: float


class _CountedBody:
    """The caller's view of a response body: counted, and its failures typed.

    It hands on the transport's chunks unchanged. A typed error that the
    body raises is handed on stating the attempts the request used, and
    counts toward the circuit breaker where it is one of the failures it
    counts. A body that ends whole sets the breaker's count back to zero,
    where the response was a success.
    """

    def __init__(
        self,
        chunks: AsyncIterator[bytes],
        send: _Send,
        *,
        success: bool,
    ) -> None:
        self._chunks = chunks
        self._send = send
        self._success = success
        self._ended = False

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        try:
            chunk = await anext(self._chunks)
        except StopAsyncIteration:
            if self._success and not self._ended:
                self._send.group.state.record_success()
            self._ended = True
            raise
        except NetworkError as error:
            counted = error.with_attempts(self._send.number)
            self._send.group.state.record_failure(counted)
            self._send.failed(counted)
            raise counted from error
        self._send.body_bytes += len(chunk)
        return chunk


class PoliteClient:
    """A `Transport` that sends politely, through another one.

    Use it as an async context manager: `send` works only while it is open.
    """

    def __init__(  # noqa: PLR0913 - the parts that the composing code hands over, each a keyword
        self,
        transport: Transport,
        *,
        origins: Collection[UrlOrigin],
        policies: PolicyTable,
        politeness: Politeness,
        stored: StoredTime,
        clock: Clock,
        source: RandomSource,
        sink: EventSink,
        info: TransportInfo,
        ceilings: Mapping[UrlOrigin, int] | None = None,
    ) -> None:
        """Bind the client to its origins.

        Args:
            transport: The transport that sends each request.
            origins: The origins that the client may reach, and no others.
            policies: The policies of their limit groups, with any rate that
                the user set.
            politeness: The process's politeness state.
            stored: Each limit group's stored time, shared by every run of
                the user: the host-lock files in the product.
            clock: The clock that every wait and every admission reads.
            source: Where the jitter of each backoff is drawn from.
            sink: What each event is handed to.
            info: What the transport reports about itself, for the `opened`
                event.
            ceilings: The most requests that may be sent to each origin,
                for the origins that have a ceiling.

        Raises:
            InternalError: If an origin is not a `UrlOrigin`. Also, if a
                ceiling is set for an origin that the client is not bound to,
                or is not a count of zero or more.
        """
        bound = frozenset(origins)
        if any(type(origin) is not UrlOrigin for origin in bound):
            msg = "a polite client's origins are UrlOrigin"
            raise InternalError(msg)
        limits = dict(ceilings or {})
        for origin, ceiling in limits.items():
            if origin not in bound or type(ceiling) is not int or ceiling < 0:
                msg = (
                    "a ceiling is a count, zero or more, of the requests to an origin"
                    " that the client is bound to"
                )
                raise InternalError(msg)
        self._transport = transport
        self._origins = bound
        self._policies = policies
        self._stored = stored
        self._clock = clock
        self._sink = sink
        self._info = info
        self._ceilings = limits
        self._counts: dict[UrlOrigin, int] = dict.fromkeys(bound, 0)
        self._groups: dict[str, _Group] = {}
        self._by_origin: dict[UrlOrigin, _Group] = {}
        for origin in sorted(bound, key=str):
            policy = policies.group_for(origin)
            group = self._groups.get(policy.name)
            if group is None:
                group = self._groups[policy.name] = _Group(
                    policy=policy,
                    state=politeness.group(policy),
                    retries=Retries(policy.numbers, source),
                    slots=anyio.CapacityLimiter(policy.connections),
                    updates=anyio.Lock(),
                    status=None,
                    rate=policy.rate,
                )
            self._by_origin[origin] = group
        self._seq = 0
        self._open = False
        self._closed = False

    @property
    def origins(self) -> frozenset[UrlOrigin]:
        """The origins that the client may reach."""
        return self._origins

    @property
    def default_contact(self) -> bool:
        """Whether the transport sends the default contact of ADR 0034."""
        return self._info.default_contact

    def counted(self, origin: UrlOrigin) -> int:
        """Return how many requests count toward an origin's ceiling so far.

        Args:
            origin: One of the client's origins.

        Returns:
            The requests sent to it, and those reserved at the gate and not
            yet sent.

        Raises:
            InternalError: If the client is not bound to the origin.
        """
        if origin not in self._counts:
            msg = f"the polite client is not bound to {origin}"
            raise InternalError(msg)
        return self._counts[origin]

    async def __aenter__(self) -> Self:
        """Open the client, and record the `opened` event.

        Returns:
            The client.

        Raises:
            InternalError: If the client was opened before.
        """
        if self._open or self._closed:
            msg = "a polite client is opened once"
            raise InternalError(msg)
        now = Instant.read(self._clock)
        rates = tuple(
            GroupRate(group=group.name, rate=group.state.rate(now))
            for group in sorted(self._groups.values(), key=lambda group: group.name)
        )
        for rate in rates:
            self._groups[rate.group].rate = rate.rate
        self._open = True
        self._emit(
            lambda seq: OpenedEvent(
                seq=seq,
                monotonic=now.monotonic,
                wall=now.wall,
                transport=self._info,
                rates=rates,
            )
        )
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client, and record the `closed` event, on every way out.

        The event is recorded with no await before it, so a cancellation of
        the block, which arrives only at an await, cannot keep it from being
        recorded: it is as safe as a shielded scope, which would shield
        nothing here.

        Args:
            kind: The class of what the block raised, or `None`.
            error: What it raised, or `None`.
            traceback: Its traceback, or `None`.
        """
        self._open = False
        self._closed = True
        now = Instant.read(self._clock)
        self._emit(
            lambda seq: ClosedEvent(seq=seq, monotonic=now.monotonic, wall=now.wall)
        )

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send one request politely, with its retries and hops.

        The context holds a cancel scope of its own, for the call's deadline,
        from the moment it yields the response until it exits. So a caller
        must exit it in the scope nesting it entered it in. It must never exit
        it inside a scope opened after entering it, such as a shielded one for
        its own cleanup. That would close the outer scope from an inner one,
        which anyio and trio both refuse. The context shields and bounds the
        response's close itself.

        Args:
            request: The request.

        Returns:
            A context that yields the final response once its head has
            arrived, and closes it when it exits. Its body counts toward the
            call's deadline as the caller reads it.
        """
        return self._call(request)

    # One call.

    @asynccontextmanager
    async def _call(self, request: Request) -> AsyncGenerator[Response]:
        call = self._begin(request)
        async with AsyncExitStack() as held:
            await self._before_repeat(call)
            send, final = await self._through(call, held)
            # The final URL is that of the last hop followed, which answered,
            # as the transport's response for it holds it.
            response = Response(
                status=final.response.status,
                headers=final.response.headers,
                content_encoding=final.response.content_encoding,
                body=_CountedBody(final.response.body, send, success=final.success),
                attempts_used=send.number,
                url=final.response.url,
            )
            try:
                with self._stretch(call):
                    yield response
            except BaseException as error:
                send.failed(error)
                raise
            finally:
                await self._finish(send)

    async def _through(self, call: _Call, held: AsyncExitStack) -> tuple[_Send, _Final]:
        # Each attempt, and each hop within it, until a response is final.
        number = 0
        while True:
            number += 1
            send = self._first(call, number)
            hops = 0
            while True:
                step = await self._step(call, send, held, hops)
                if isinstance(step, _Final):
                    return send, step
                await self._close(call, send)
                if isinstance(step, _Again):
                    await self._backoff(call, number + 1, step.backoff)
                    break
                hops += 1
                send = step.send
                if step.pause is not None:
                    paused, until = step.pause
                    await self._wait_out(send, paused, until)

    def _begin(self, request: Request) -> _Call:
        # The checks that need no wait: the client is open, the request
        # states a deadline or may take the policy's, and gates 1 and 2.
        if not self._open:
            msg = "a polite client sends only while it is open, inside its context"
            raise InternalError(msg)
        allowed = request.origins
        if allowed is not None and not allowed <= self._origins:
            msg = "a request may reach only origins that its client is bound to"
            raise InternalError(msg)
        url = parse_url(request.url, self._origins)
        group = self._by_origin[url.origin]
        deadline = request.deadline
        if deadline is None:
            if request.response_class is ResponseClass.FILE:
                msg = (
                    "a file request states its own deadline, since no policy gives one"
                )
                raise InternalError(msg)
            deadline = group.policy.numbers.api_deadline
        call = _Call(
            request=request,
            url=url,
            group=group,
            deadline=deadline,
            remaining=deadline,
        )
        if allowed is not None and url.origin not in allowed:
            msg = (
                f'the URL "{call.shown}" is not allowed: its origin is not one that'
                " this request may reach"
            )
            raise UrlNotAllowedError(msg, url=call.shown)
        credential = request.credential
        if credential is not None and credential.origin != url.origin:
            msg = (
                f"the credential for {credential.origin} may not be sent to"
                f' "{call.shown}"'
            )
            raise UrlNotAllowedError(msg, url=call.shown)
        if self._policies.host_for(url.origin).named_files_only and url.is_directory:
            msg = (
                f'the URL "{call.shown}" names a directory, and its host serves named'
                " files only"
            )
            raise ListingRefusedError(msg, url=call.shown)
        return call

    def _first(self, call: _Call, number: int) -> _Send:
        # Each attempt starts at the request's own URL, as it was parsed.
        request = Request(
            method=call.request.method,
            url=call.url.text,
            response_class=call.request.response_class,
            reads_only=call.request.reads_only,
            headers=call.request.headers,
            body=call.request.body,
            credential=call.request.credential,
            attempts_left=call.request.attempts_left,
            deadline=call.request.deadline,
            origins=call.request.origins,
        )
        return _Send(url=call.url, request=request, group=call.group, number=number)

    async def _step(
        self, call: _Call, send: _Send, held: AsyncExitStack, hops: int
    ) -> _Final | _Hop | _Again:
        # Sends one request and decides what follows it. The exchange is
        # closed and recorded here if anything fails once it was admitted.
        # An error ends the exchange, and its event names it, only when no
        # response head came: a request that a response ended keeps the
        # response's status in its event instead.
        try:
            head = await self._open_exchange(call, send, held)
            if isinstance(head, NetworkError):
                return self._after_error(call, send, head)
            return await self._after_head(call, send, head, hops)
        except BaseException as error:
            if send.at is not None:
                if send.status is None:
                    send.failed(error)
                await self._finish(send)
            raise

    async def _open_exchange(
        self, call: _Call, send: _Send, held: AsyncExitStack
    ) -> _Head | NetworkError:
        if call.used and call.remaining <= 0:
            # The deadline runs, and the close of the exchange before this
            # one spent what was left of it.
            raise call.deadline_passed()
        self._reserve(call, send)
        try:
            if call.slot is None:
                await self._take_slot(call, held)
            admitted = await self._admit(call, send)
            # A cancellation that came while the admission was handed back
            # from its worker thread ends the request here, unsent; this lets
            # no other task run, so nothing waits before the send.
            await anyio.lowlevel.checkpoint_if_cancelled()
        except BaseException:
            self._counts[send.url.origin] -= 1
            raise
        send.at = admitted.at
        call.used = send.number
        self._note_rate(send.group, admitted)
        with self._stretch(call):
            try:
                response = await send.stack.enter_async_context(
                    self._transport.send(send.request)
                )
            except NetworkError as error:
                counted = error.with_attempts(send.number)
                send.failed(counted)
                return counted
            # Taken in before the task yields again, so that no later
            # admission runs on the state before it.
            now = Instant.read(self._clock)
            feedback = send.group.state.on_response(
                response.status, response.headers, now
            )
        send.status = response.status
        send.reading = feedback.reading
        return _Head(response, feedback, now)

    def _after_error(self, call: _Call, send: _Send, error: NetworkError) -> _Again:
        opened = send.group.state.record_failure(error)
        attempt = Attempt(call.request, send.number, send.shown)
        decision = send.group.retries.after_error(attempt, error, opened=opened)
        if isinstance(decision, Fail):
            raise decision.error
        return _Again(decision.backoff)

    async def _after_head(
        self, call: _Call, send: _Send, head: _Head, hops: int
    ) -> _Final | _Hop | _Again:
        response, feedback = head.response, head.feedback
        state = send.group.state
        if feedback.hold_until is not None:
            until = feedback.hold_until
            # Shielded, so that a cancellation cannot keep the pause from
            # every other run of the user; bounded, like any cleanup.
            grace = send.group.policy.numbers.close_grace
            with anyio.move_on_after(grace, shield=True):
                await self._locked(
                    send,
                    lambda: (
                        True
                        if try_hold(self._stored, state, until, self._clock)
                        else None
                    ),
                )
        self._note_feedback(send.group, feedback, head.at)
        attempt = Attempt(call.request, send.number, send.shown)
        decision = send.group.retries.after_response(
            attempt, state.answer(response.status, feedback, attempt)
        )
        if isinstance(decision, Fail):
            raise decision.error
        if isinstance(decision, Retry):
            return _Again(decision.backoff)
        locations = response.headers.get_all(_LOCATION)
        if response.status in REDIRECT_STATUSES and locations:
            if len(locations) > 1:
                raise self._malformed(call, send)
            return self._hop(call, send, head, locations[0], hops)
        success = feedback.verdict is Verdict.SUCCESS
        if success and not has_content(send.request.method, response.status):
            state.record_success()
            success = False
        return _Final(response, success)

    # Hops.

    def _hop(
        self,
        call: _Call,
        send: _Send,
        head: _Head,
        location: str,
        hops: int,
    ) -> _Hop:
        numbers = call.group.policy.numbers
        if hops >= numbers.max_hops:
            msg = (
                f'the request to "{call.shown}" was redirected more than'
                f" {numbers.max_hops} times"
            )
            raise TooManyRedirectsError(msg, url=call.shown, attempts_used=call.used)
        try:
            url = resolve_redirect(send.url, location, self._origins)
        except RedirectRefusedError as error:
            raise error.with_attempts(call.used) from None
        group = self._by_origin[url.origin]
        shown = redact_url(url, group.policy.safe_params)
        allowed = call.request.origins
        if allowed is not None and url.origin not in allowed:
            # An origin of the client, but not one of the request's own: the
            # hop is refused before it is sent, as a hop to an origin outside
            # the client's is.
            reason = "its origin is not one that this request may reach"
            raise self._refused(shown, reason, call)
        status = head.response.status
        method = send.request.method
        body = send.request.body
        if status == _SEE_OTHER:
            method = Method.HEAD if method is Method.HEAD else Method.GET
            body = None
        elif status not in _KEEPS_THE_METHOD and method is Method.POST:
            reason = "it would turn a POST into a GET"
            raise self._refused(shown, reason, call)
        if body is not None and url.origin != send.url.origin:
            reason = "it would carry the request's body to another origin"
            raise self._refused(shown, reason, call)
        if self._policies.host_for(url.origin).named_files_only and url.is_directory:
            reason = "it asks a host that serves named files only for a directory"
            raise self._refused(shown, reason, call)
        kept = {*KEPT_ON_A_HOP, *((_CONTENT_TYPE,) if body is not None else ())}
        credential = send.request.credential
        request = Request(
            method=method,
            url=url.text,
            response_class=send.request.response_class,
            reads_only=send.request.reads_only and method is Method.POST,
            headers=Headers(
                (name, value)
                for name, value in send.request.headers
                if name.lower() in kept
            ),
            body=body,
            credential=(
                credential
                if credential is not None and credential.origin == url.origin
                else None
            ),
            attempts_left=send.request.attempts_left,
            deadline=send.request.deadline,
            origins=send.request.origins,
        )
        hop = _Send(
            url=url, request=request, group=group, number=send.number, hop=hops + 1
        )
        pause = head.feedback.pause
        if pause is None or group is send.group:
            # A pause of the hop's own group holds its admission already.
            return _Hop(hop, None)
        return _Hop(hop, (send.group, head.at.monotonic + pause))

    def _malformed(self, call: _Call, send: _Send) -> ProtocolError:
        # A redirect that states more than one Location is a malformed
        # response: it is not retried, since its head arrived, and it counts
        # toward the breaker as every protocol error does.
        msg = (
            f'the redirect from "{send.shown}" is malformed: it states more than'
            " one Location"
        )
        error = ProtocolError(msg, url=send.shown, attempts_used=call.used)
        send.group.state.record_failure(error)
        send.failed(error)
        return error

    def _refused(
        self, shown: RedactedUrl, reason: str, call: _Call
    ) -> RedirectRefusedError:
        msg = f'the redirect to "{shown}" is refused: {reason}'
        return RedirectRefusedError(msg, url=shown, attempts_used=call.used)

    # The gates.

    def _reserve(self, call: _Call, send: _Send) -> None:
        origin = send.url.origin
        count = self._counts[origin]
        ceiling = self._ceilings.get(origin)
        if ceiling is not None and count >= ceiling:
            msg = (
                f'the request to "{send.shown}" was not sent: it would pass the'
                f" ceiling of {ceiling} requests to {origin}"
            )
            raise CeilingExceededError(msg, url=send.shown, attempts_used=call.used)
        self._counts[origin] = count + 1

    async def _take_slot(self, call: _Call, held: AsyncExitStack) -> None:
        # A slot is held on behalf of the call, not of its task, so that one
        # task may hold the responses of several calls.
        borrower = object()
        slots = call.group.slots
        await slots.acquire_on_behalf_of(borrower)
        held.callback(lambda: slots.release_on_behalf_of(borrower))
        call.slot = borrower

    async def _admit(self, call: _Call, send: _Send) -> Admitted:
        state = send.group.state

        def decide() -> tuple[int, Admission] | None:
            # Runs in a worker thread. The count of changes is read before
            # the decision, so a change that the decision did not see moves it.
            seen = state.changes
            admission = try_admit(self._stored, state, self._clock)
            return None if admission is None else (seen, admission)

        while True:
            seen, admission = await self._locked(send, decide)
            if isinstance(admission, Admitted):
                # The decision was handed back from its thread, and meanwhile
                # a response handled on the event loop, or in another client
                # of the process, may have paused the group, slowed its rate,
                # or opened its breaker. If so, the request asks again: its
                # slot is lost, which errs on the safe side. Nothing awaits
                # between this check and the send.
                if state.changes == seen:
                    return admission
                state.check_breaker(url=send.shown, attempts_used=call.used)
                continue
            if isinstance(admission, Refused):
                state.check_breaker(url=send.shown, attempts_used=call.used)
                msg = "the limiter refused a request while its breaker was closed"
                raise InternalError(msg)
            wait = admission
            self._emit_wait(send, wait.at, wait.reason, wait.seconds)
            await self._clock.wait_until(wait.until)

    async def _locked[T](self, send: _Send, step: Callable[[], T | None]) -> T:
        # The host lock's loop: one short update in a worker thread, tried
        # again after `lock_retry` while another process holds the lock.
        group = send.group
        began: Instant | None = None
        try:
            while True:
                async with group.updates:
                    done = await to_thread.run_sync(step)
                if done is not None:
                    return done
                if began is None:
                    began = Instant.read(self._clock)
                await self._clock.wait_until(
                    self._clock.monotonic() + group.policy.numbers.lock_retry
                )
        finally:
            if began is not None:
                waited = self._clock.monotonic() - began.monotonic
                self._emit_wait(send, began, WaitReason.HOST_LOCK, waited)

    # Waits outside the gates.

    async def _before_repeat(self, call: _Call) -> None:
        # A request with fewer than five attempts left repeats a call after
        # a failure, and waits the backoff of its last failed attempt first.
        # A pause of the group then runs alongside the backoff, since the
        # admission waits for whatever is left of it, so the request waits
        # the longer of the two and never their sum.
        seconds = call.group.retries.before_repeat(call.request)
        if seconds <= 0:
            return
        call.group.state.check_breaker(url=call.shown, attempts_used=0)
        send = self._first(call, 1)
        self._emit_wait(send, Instant.read(self._clock), WaitReason.RETRY, seconds)
        await self._clock.wait_until(self._clock.monotonic() + seconds)

    async def _backoff(self, call: _Call, number: int, seconds: float) -> None:
        # The backoff before the request's attempt `number` counts toward
        # the deadline.
        if seconds <= 0:
            return
        if seconds > call.remaining:
            msg = (
                f'the request to "{call.shown}" would pass its deadline of'
                f" {call.deadline:g} s from its admission in the backoff before"
                " its next attempt"
            )
            raise DeadlineExceededError(msg, url=call.shown, attempts_used=call.used)
        call.group.state.check_breaker(url=call.shown, attempts_used=call.used)
        send = self._first(call, number)
        self._emit_wait(send, Instant.read(self._clock), WaitReason.RETRY, seconds)
        await self._clock.wait_until(self._clock.monotonic() + seconds)
        call.remaining -= seconds

    async def _wait_out(self, send: _Send, group: _Group, until: float) -> None:
        # A hop to another group waits out the pause that its redirect drew.
        now = Instant.read(self._clock)
        if until <= now.monotonic:
            return
        self._emit_wait(
            send, now, WaitReason.PAUSE, until - now.monotonic, group=group.name
        )
        await self._clock.wait_until(until)

    @contextmanager
    def _stretch(self, call: _Call) -> Generator[None]:
        # One admitted stretch of the call, under what is left of its
        # deadline, on the event loop's own time.
        began = anyio.current_time()
        with anyio.move_on_after(max(call.remaining, 0.0)) as scope:
            try:
                yield
            finally:
                call.remaining -= anyio.current_time() - began
        if scope.cancelled_caught:
            raise call.deadline_passed()

    async def _close(self, call: _Call, send: _Send) -> None:
        # Closes an exchange that is not final. The close counts toward the
        # deadline, which runs through every exchange.
        began = anyio.current_time()
        await self._finish(send)
        call.remaining -= anyio.current_time() - began

    async def _finish(self, send: _Send) -> None:
        # Closes the exchange, in a shielded scope bounded by the policy's
        # grace, and records its event, once.
        try:
            with anyio.move_on_after(
                send.group.policy.numbers.close_grace, shield=True
            ):
                await send.stack.aclose()
        finally:
            self._emit_sent(send)

    # Events.

    def _emit(self, build: Callable[[int], NetEvent]) -> None:
        event = build(self._seq)
        self._seq += 1
        self._sink(event)

    def _emit_sent(self, send: _Send) -> None:
        at = send.at
        if at is None:
            return
        send.at = None
        attempt = MAX_ATTEMPTS - send.request.attempts_left + send.number
        if send.hop:
            self._emit(
                lambda seq: HopEvent(
                    seq=seq,
                    monotonic=at.monotonic,
                    wall=at.wall,
                    origin=str(send.url.origin),
                    method=send.request.method,
                    target=send.target,
                    attempt=attempt,
                    status=send.status,
                    body_bytes=send.body_bytes,
                    byte_range=send.byte_range,
                    error=send.error,
                    throttling=send.reading,
                    hop=send.hop,
                )
            )
            return
        self._emit(
            lambda seq: AttemptEvent(
                seq=seq,
                monotonic=at.monotonic,
                wall=at.wall,
                origin=str(send.url.origin),
                method=send.request.method,
                target=send.target,
                attempt=attempt,
                status=send.status,
                body_bytes=send.body_bytes,
                byte_range=send.byte_range,
                error=send.error,
                throttling=send.reading,
            )
        )

    def _emit_wait(
        self,
        send: _Send,
        at: Instant,
        reason: WaitReason,
        seconds: float,
        *,
        group: str | None = None,
    ) -> None:
        self._emit(
            lambda seq: WaitEvent(
                seq=seq,
                monotonic=at.monotonic,
                wall=at.wall,
                origin=str(send.url.origin),
                method=send.request.method,
                target=send.target,
                attempt=MAX_ATTEMPTS - send.request.attempts_left + send.number,
                group=send.group.name if group is None else group,
                reason=reason,
                seconds=max(seconds, 0.0),
            )
        )

    def _note_rate(self, group: _Group, admitted: Admitted) -> None:
        # A change that time made, such as a window that ended, is recorded
        # when the next admission meets it.
        status = group.state.status(admitted.at)
        if (status, admitted.rate) != (group.status, group.rate):
            self._emit_throttle(group, admitted.at, status, admitted.rate, None)

    def _note_feedback(self, group: _Group, feedback: Feedback, at: Instant) -> None:
        if feedback.pause is not None or (feedback.status, feedback.rate) != (
            group.status,
            group.rate,
        ):
            self._emit_throttle(
                group, at, feedback.status, feedback.rate, feedback.pause
            )

    def _emit_throttle(
        self,
        group: _Group,
        at: Instant,
        status: ThrottleStatus | None,
        rate: float,
        pause: float | None,
    ) -> None:
        group.status, group.rate = status, rate
        self._emit(
            lambda seq: ThrottleEvent(
                seq=seq,
                monotonic=at.monotonic,
                wall=at.wall,
                group=group.name,
                status=status,
                rate=rate,
                pause=pause,
            )
        )

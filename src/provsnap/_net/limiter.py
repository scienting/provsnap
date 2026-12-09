# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The limiter: admission, throttling feedback, pauses, and the circuit breaker.

ADR 0033, Network Politeness, admits the requests of each limit group by the
Generic Cell Rate Algorithm (GCRA) with zero burst tolerance. The group's one
timestamp is its stored time: the earliest wall-clock time, in UTC, at which
its next request may start, which the per-user host lock keeps for every
process of the user (ADR 0063). A request is admitted when it wakes and the
stored time has come, never ahead of time, and its admission moves the stored
time one interval past now. Otherwise, it waits until the stored time and asks
again, so it holds no admission while it waits, and a pause or a slower rate
that arrives meanwhile binds it. A pause moves the stored time to at least
its end, and a slower rate to at least one new interval past now; a faster
rate leaves it. A stored time further ahead than both the longest pause and
the interval in force cannot be real: it comes from a change of the clock or
a damaged file. It is read as absent, so it cannot stall a run. Each run also
keeps its own last admission and its interval in memory, and never admits
before that ends, while every time it writes to the stored time is at most
the longest pause past now. So a run slower than one request in the longest
pause holds the other runs for that long at most, and a pause, which is
never longer, reaches every run.

The rest of the politeness state is the process's own: one `GroupState` for
each limit group, in one `Politeness` object that the code that composes the
process creates once (ADR 0009, ADR 0033). It holds the recent throttling
statuses, the count of consecutive 503 or Black responses and that of
consecutive 429 responses, the circuit breaker, and what sets the rate in
force. It also counts the changes that held the group back, so that an
admission decided in a worker thread can be checked against any that came
while it was handed back. A lock guards it, because the event loops and
worker threads of one process share it.

Feedback follows ADR 0060 and ADR 0064:

- PubChem's `X-Throttling-Control` header reports three indicators, and a
  response reports the worst of them. The worst status among the group's
  responses of the recent window sets the rate: Green and Yellow keep the
  policy's rate, while Red, or the worse Black, caps it at `rate_at_red`,
  which never raises a lower rate that a user set. A header that is missing
  or does not parse changes nothing, and is never read as Green.
- A 503 or a Black status pauses the group, for a time that doubles with
  each consecutive one; a 429 pauses it on a schedule of its own. A
  `Retry-After` on a 429, a 503, or a redirect pauses it for the stated
  time, where that is longer, up to the longest that is waited out. Every
  pause lasts at least `shortest_pause`.
- From a pause until the recent window after its end, the run that drew it
  has `rate_after_pause` times the rate that would otherwise apply. No
  request of the run is admitted during the pause, so its requests meet the
  lower rate from the end of the pause. Only a new cap at Red or Black moves
  the stored time for a slower rate. So a pause may be shorter than the
  halved interval, as the pause after a 429, a second long, is at a cap of
  one request a second. The first request after such a pause follows the
  one before it by at least the capped interval, and the halved one binds
  from there.
- The circuit breaker counts the group's consecutive failed attempts: each
  failed response, which `on_response` counts itself, and each error that
  `record_failure` is given. At the threshold it opens for good, with no
  half-open state, and every later admission is refused. An error that
  opens it ends its own request as itself, and every later `net.circuit_open`
  names its code. A response that opens it, a Black 200 included, ends its
  own request with `net.circuit_open` too, from `opened_error`, and every
  such error names the status that opened the breaker.

Everything here is logic. It opens no file and no socket, reads the time
only from what it is given, and waits for nothing, so its tests run under
mutation testing (ADR 0067). The polite client calls it, runs the host
lock's retry loop, and does every wait.
"""

import math
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import Protocol, Self

from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    TlsFailedError,
)
from provsnap._net.events import HeaderState, ThrottleStatus, WaitReason
from provsnap._net.policy import GroupPolicy, Numbers, ThrottleHeader
from provsnap._net.retry import Answer, Attempt, doubling, retry_after
from provsnap._ports import Clock, Headers

BREAKER_ERRORS = (
    ConnectFailedError,
    TlsFailedError,
    PhaseTimeoutError,
    ProtocolError,
)
"""The errors that count as a failed attempt toward the circuit breaker.

They are a failure to connect, a certificate that does not verify, which is
a failure to connect like any other, a phase that timed out, and a malformed
response or a body that ended early (ADR 0064).
"""

_INDICATOR = re.compile(
    r"(Request Count|Request Time|Service) status: (Green|Yellow|Red|Black)"
    r" \([0-9]+%\)"
)
_INDICATORS = frozenset({"Request Count", "Request Time", "Service"})
_STATUS_WORDS: dict[str, ThrottleStatus] = {
    status.value.capitalize(): status for status in ThrottleStatus
}
_SEVERITY = (
    ThrottleStatus.GREEN,
    ThrottleStatus.YELLOW,
    ThrottleStatus.RED,
    ThrottleStatus.BLACK,
)
_SLOWING = frozenset({ThrottleStatus.RED, ThrottleStatus.BLACK})
_OPTIONAL_WHITESPACE = " \t"


class StoredTime(Protocol):
    """Each limit group's stored time, read and updated under its lock.

    The stored time is the earliest wall-clock time, in UTC, at which the
    group's next request may start (ADR 0063). The host lock's files hold it
    in the product, and the tests hold it in memory.
    """

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Read and update one group's stored time as one step under its lock.

        Args:
            group: The limit group's name.
            change: Given the stored time, or `None` if the group has none,
                returns the time to store, or `None` to store none. It runs
                under the lock, so it is short and waits for nothing.

        Returns:
            `True` once `change` has run and its result is stored; `False`,
            without calling `change`, if the lock is held elsewhere.
        """
        ...


@dataclass(frozen=True, slots=True)
class Instant:
    """One moment, as both clocks of the `Clock` port read it.

    Attributes:
        monotonic: The monotonic time, in seconds, which the state of the
            process is kept in.
        wall: The wall-clock time, in UTC, which the stored time is kept in.
    """

    monotonic: float
    wall: datetime

    @classmethod
    def read(cls, clock: Clock) -> Self:
        """Read both clocks of the port.

        Args:
            clock: The clock.

        Returns:
            The moment.
        """
        return cls(clock.monotonic(), clock.wall())


@dataclass(frozen=True, slots=True)
class Admitted:
    """The request is admitted now, and is sent at once.

    Attributes:
        at: The moment of the admission, which stamps the request's event.
        stored: The group's new stored time: now and one interval of the rate
            in force, or the longest pause where that is shorter.
        rate: The rate in force, in requests a second.
    """

    at: Instant
    stored: datetime
    rate: float


@dataclass(frozen=True, slots=True)
class Wait:
    """The request is not admitted yet: it waits, then asks again.

    Attributes:
        at: The moment of the decision, at which the wait begins.
        stored: The group's stored time, unchanged.
        until: The monotonic time to wait until.
        seconds: How long that is after the moment of the decision.
        reason: `PAUSE` while a pause that this process drew lasts, and
            `RATE` otherwise. A pause that another process drew reaches this
            one as a stored time like any other, so it is waited for as a
            rate slot.
    """

    at: Instant
    stored: datetime | None
    until: float
    seconds: float
    reason: WaitReason


@dataclass(frozen=True, slots=True)
class Refused:
    """The group's circuit breaker is open, so the request is not sent.

    `GroupState.check_breaker` raises the error that says so.

    Attributes:
        stored: The group's stored time, unchanged.
    """

    stored: datetime | None


type Admission = Admitted | Wait | Refused
"""What an admission decides."""


class Verdict(StrEnum):
    """What a response means to the circuit breaker (ADR 0064)."""

    FAILURE = "failure"
    """A failed attempt: a 5xx status, a 429, or a Black status."""

    SUCCESS = "success"
    """A success once its body, where the caller reads one, arrives whole: a
    status below 400 with no Black status."""

    NEUTRAL = "neutral"
    """Neither: a 4xx status other than 429, which is the request's own
    fault."""


@dataclass(frozen=True, slots=True)
class Feedback:
    """What one response head did to its limit group.

    Attributes:
        reading: For a group with a throttling header, the worst status that
            the response reports, or why it reports none; `None` for any
            other group.
        status: The worst throttling status among the group's recent
            responses, or `None` if none is recent.
        rate: The rate now in force, in requests a second.
        pause: The pause that the response drew, in seconds, or `None`.
        hold_until: The time that the group's stored time must be moved to,
            at least, for the pause or for a slower rate; `None` when
            neither moves it.
        retry_after_too_long: Whether the response stated a `Retry-After`
            longer than any that is waited out, which fails its request.
        verdict: What the response means to the circuit breaker. A failure
            is counted already; a success is counted by the caller, with
            `record_success`, once the body has arrived whole.
        opened: Whether the response opened the circuit breaker, so that its
            request ends with the error of an open breaker, whatever its
            status; `GroupState.answer` puts that error in the answer that
            the retry rules read first.
    """

    reading: ThrottleStatus | HeaderState | None
    status: ThrottleStatus | None
    rate: float
    pause: float | None
    hold_until: datetime | None
    retry_after_too_long: bool
    verdict: Verdict
    opened: bool


def read_throttling(
    headers: Headers, header: ThrottleHeader
) -> ThrottleStatus | HeaderState:
    """Read the throttling status that a response head reports.

    PubChem's `X-Throttling-Control` holds three indicators, in any order,
    each given once, with commas between them, as in `Request Count status:
    Green (0%), Request Time status: Green (0%), Service status: Yellow (53%)`
    (ADR 0060).

    Args:
        headers: The response's header fields.
        header: The throttling header that the group's provider sends.

    Returns:
        The worst status of the three indicators; `MISSING` if the response
        has no such header; or `INVALID` if its value is not three
        indicators in that format, as when the field is given twice.
    """
    value = headers.get(header)
    if value is None:
        return HeaderState.MISSING
    found: dict[str, ThrottleStatus] = {}
    for item in value.split(","):
        match = _INDICATOR.fullmatch(item.strip(_OPTIONAL_WHITESPACE))
        if match is None or match[1] in found:
            return HeaderState.INVALID
        found[match[1]] = _STATUS_WORDS[match[2]]
    if found.keys() != _INDICATORS:
        return HeaderState.INVALID
    return max(found.values(), key=_SEVERITY.index)


def verdict(status: int, reading: ThrottleStatus | HeaderState | None) -> Verdict:
    """Say what a response means to the circuit breaker (ADR 0064).

    Args:
        status: The response's status.
        reading: The throttling status that it reports, if any.

    Returns:
        `FAILURE` for a 5xx status, a 429, or a Black status; `SUCCESS` for
        any other status below 400; `NEUTRAL` for any other 4xx status.
    """
    if (
        reading is ThrottleStatus.BLACK
        or status == HTTPStatus.TOO_MANY_REQUESTS
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    ):
        return Verdict.FAILURE
    if status < HTTPStatus.BAD_REQUEST:
        return Verdict.SUCCESS
    return Verdict.NEUTRAL


def counts_toward_breaker(error: NetworkError) -> bool:
    """Say whether an error that ended an attempt is a failed attempt.

    Args:
        error: The typed error.

    Returns:
        Whether it is one of `BREAKER_ERRORS`.
    """
    return isinstance(error, BREAKER_ERRORS)


def stored_time_in_force(
    stored: datetime | None, now: datetime, numbers: Numbers, interval: float
) -> datetime | None:
    """Read a group's stored time, or none where it cannot be real.

    No rule moves the stored time further ahead than the longest pause or one
    interval of a rate. A time beyond both comes from a clock that was set
    back or from a damaged file, and is read as absent rather than waited
    for. The interval is the reader's own in force: a slow rate writes a time
    as far ahead as its interval at every admission.

    Args:
        stored: The stored time, or `None`.
        now: The wall-clock time, in UTC.
        numbers: The group's politeness numbers.
        interval: The interval of the rate in force, in seconds.

    Returns:
        The stored time, or `None` if there is none or it lies more than the
        longer of `longest_pause` and `interval` seconds after `now`.
    """
    bound = timedelta(seconds=max(numbers.longest_pause, interval))
    if stored is not None and stored - now > bound:
        return None
    return stored


def hold(
    stored: datetime | None,
    until: datetime,
    now: datetime,
    numbers: Numbers,
    interval: float,
) -> datetime:
    """Move a stored time to at least a given time, for a pause or a slower rate.

    Args:
        stored: The group's stored time, or `None`.
        until: The time it must be at least.
        now: The wall-clock time, in UTC.
        numbers: The group's politeness numbers.
        interval: The interval of the rate in force, in seconds.

    Returns:
        The later of the stored time in force and `until`, but never more than
        the longest pause after `now`.
    """
    current = stored_time_in_force(stored, now, numbers, interval)
    held = until if current is None else max(current, until)
    return min(held, now + timedelta(seconds=numbers.longest_pause))


@dataclass(frozen=True, slots=True)
class _Opened:
    """The failure that opened a group's circuit breaker: an error or a response.

    Attributes:
        code: The string code of the error, or `None` for a response.
        status: The response's status, or `None` for an error.
        black: Whether the response reported a Black status.
    """

    code: str | None
    status: int | None = None
    black: bool = False

    def failure(self) -> str:
        """Say what the failure was, as an error's message words it.

        Returns:
            The error's code, or the response's status and its Black status.
        """
        if self.code is not None:
            return f"failed with {self.code}"
        black = " and a Black throttling status" if self.black else ""
        return f"was answered with status {self.status}{black}"


class GroupState:
    """The politeness state of one limit group in this process.

    Every method is safe to call from several threads.
    """

    def __init__(self, policy: GroupPolicy) -> None:
        """Start with no recent status, no pause, and the breaker closed.

        Args:
            policy: The group's policy.
        """
        self._policy = policy
        self._lock = threading.Lock()
        # The monotonic time at which each status was last reported.
        self._seen: dict[ThrottleStatus, float] = {}
        self._pauses = 0
        self._throttles = 0
        self._paused_until = -math.inf
        self._held_until = -math.inf
        self._halved_until = -math.inf
        self._failures = 0
        # Set once, when the breaker opens, and never cleared.
        self._opened: _Opened | None = None
        self._changes = 0

    @property
    def policy(self) -> GroupPolicy:
        """The group's policy."""
        return self._policy

    @property
    def changes(self) -> int:
        """How many times a response or an error has held the group back.

        The count rises by one with each response that pauses the group,
        slows its rate, or opens its circuit breaker, and with each error that
        opens the breaker. An admission is decided under the group's lock,
        often in a worker thread. A caller that reads the count before the
        decision, and again once the decision is handed back, can tell that it
        rests on a state that has since changed, and ask again (ADR 0064).
        """
        with self._lock:
            return self._changes

    @property
    def name(self) -> str:
        """The group's name."""
        return self._policy.name

    def status(self, now: Instant) -> ThrottleStatus | None:
        """Return the worst throttling status among the recent responses.

        Args:
            now: The moment.

        Returns:
            The status, or `None` if no response with a status is recent.
        """
        with self._lock:
            return self._worst_recent(now.monotonic)

    def rate(self, now: Instant) -> float:
        """Return the rate in force.

        Args:
            now: The moment.

        Returns:
            The policy's rate, capped at `rate_at_red` while the worst recent
            status is Red or Black, and times `rate_after_pause` from a pause
            until the recent window after its end; in requests a second.
        """
        with self._lock:
            return self._rate(now.monotonic)

    def admit(self, stored: datetime | None, now: Instant) -> Admission:
        """Decide whether one request is admitted now.

        Args:
            stored: The group's stored time, as read under its lock.
            now: The moment, as read under the lock.

        Returns:
            `Refused` if the circuit breaker is open. `Wait` if the stored
            time in force has not come, or this process holds the group for a
            pause, a slower rate, or the interval of its own last admission.
            Otherwise, `Admitted`, whose stored time is now and one interval
            of the rate in force, in whole microseconds rounded up, so that
            rounding never lets one more request into a window; the process
            then holds the group for that interval itself.
        """
        with self._lock:
            if self._opened is not None:
                return Refused(stored)
            rate = self._rate(now.monotonic)
            interval = 1 / rate
            until = self._held_until
            current = stored_time_in_force(
                stored, now.wall, self._policy.numbers, interval
            )
            if current is not None:
                ahead = (current - now.wall).total_seconds()
                until = max(until, now.monotonic + ahead)
            if until > now.monotonic:
                paused = now.monotonic < self._paused_until
                reason = WaitReason.PAUSE if paused else WaitReason.RATE
                return Wait(now, stored, until, until - now.monotonic, reason)
            # The run's own slot, kept whatever another run writes or a reader
            # of the stored time takes for damage.
            self._held_until = now.monotonic + interval
        longest = self._policy.numbers.longest_pause
        return Admitted(now, now.wall + _span(min(interval, longest)), rate)

    def hold(self, stored: datetime | None, until: datetime, now: Instant) -> datetime:
        """Move the group's stored time to at least a given time.

        Args:
            stored: The group's stored time, as read under its lock.
            until: The time it must be at least.
            now: The moment, as read under the lock.

        Returns:
            The later of the stored time in force, as this group's interval in
            force reads it, and `until`.
        """
        interval = 1 / self.rate(now)
        return hold(stored, until, now.wall, self._policy.numbers, interval)

    def on_response(self, status: int, headers: Headers, now: Instant) -> Feedback:
        """Take in a response head, before its task yields again.

        Args:
            status: The response's status.
            headers: Its header fields.
            now: The moment it is handled.

        Returns:
            What it did to the group. The caller moves the group's stored time
            to at least `hold_until` with `try_hold`, and hands the retry
            rules what `answer` makes of it. A failed response is counted
            toward the breaker here.
        """
        numbers = self._policy.numbers
        header = self._policy.throttle_header
        reading = None if header is None else read_throttling(headers, header)
        stated = retry_after(status, headers, now.wall)
        too_long = stated is not None and stated > numbers.retry_after_max
        black = reading is ThrottleStatus.BLACK
        judged = verdict(status, reading)
        moment = now.monotonic
        with self._lock:
            opened = judged is Verdict.FAILURE and self._fail(
                _Opened(None, status, black=black)
            )
            cap = self._cap(moment)
            if isinstance(reading, ThrottleStatus):
                self._seen[reading] = moment
            # Each count is of consecutive responses; any other response
            # sets it back to zero.
            unavailable = black or status == HTTPStatus.SERVICE_UNAVAILABLE
            self._pauses = self._pauses + 1 if unavailable else 0
            throttled = status == HTTPStatus.TOO_MANY_REQUESTS
            self._throttles = self._throttles + 1 if throttled else 0
            pause = _pause(self._pauses, self._throttles, stated, numbers)
            holds: list[float] = []
            if pause is not None:
                self._paused_until = max(self._paused_until, moment + pause)
                self._halved_until = max(
                    self._halved_until, moment + pause + numbers.recent_window
                )
                holds.append(pause)
            rate = self._rate(moment)
            if self._cap(moment) < cap:
                holds.append(1 / rate)
            hold_for = max(holds, default=None)
            if hold_for is not None:
                self._held_until = max(self._held_until, moment + hold_for)
            if opened or hold_for is not None:
                self._changes += 1
            worst = self._worst_recent(moment)
        return Feedback(
            reading=reading,
            status=worst,
            rate=rate,
            pause=pause,
            hold_until=None if hold_for is None else now.wall + _span(hold_for),
            retry_after_too_long=too_long,
            verdict=judged,
            opened=opened,
        )

    def record_failure(self, error: NetworkError) -> bool:
        """Count an error that ended an attempt toward the circuit breaker.

        An error that is not one of `BREAKER_ERRORS` is not a failed attempt
        and counts nothing.

        Args:
            error: The typed error, raised before the response head or while
                the body was read.

        Returns:
            Whether this error opened the breaker. Its request then ends with
            the error itself, and every later `net.circuit_open` names its
            code.
        """
        if not isinstance(error, BREAKER_ERRORS):
            return False
        with self._lock:
            opened = self._fail(_Opened(error.code))
            if opened:
                self._changes += 1
            return opened

    def record_success(self) -> None:
        """Set the count of consecutive failed attempts back to zero.

        An open breaker stays open: it has no half-open state (ADR 0033).
        """
        with self._lock:
            self._failures = 0

    def check_breaker(self, *, url: RedactedUrl, attempts_used: int) -> None:
        """Raise if the group's circuit breaker is open.

        Args:
            url: The URL of the request that is not sent, in redacted form.
            attempts_used: How many attempts that request had used.

        Raises:
            CircuitOpenError: If the breaker is open. It names the failure
                that opened it: an error's code, which it also holds as
                `opened_by`, or a response's status.
        """
        with self._lock:
            opened = self._opened
        if opened is None:
            return
        msg = (
            f'the request to "{url}" was not sent: the circuit breaker of the limit'
            f" group {self.name} opened after"
            f" {self._policy.numbers.breaker_threshold} consecutive failed"
            f" attempts, the last of which {opened.failure()}"
        )
        raise CircuitOpenError(
            msg, opened_by=opened.code, url=url, attempts_used=attempts_used
        )

    def opened_error(self, *, url: RedactedUrl, attempts_used: int) -> CircuitOpenError:
        """Return the error that ends a request whose response opened the breaker.

        Args:
            url: The request's URL, in redacted form.
            attempts_used: How many attempts the request used, the one whose
                response opened the breaker included.

        Returns:
            The error, which names the response's status and no code.

        Raises:
            InternalError: If no response opened the breaker: it is closed, or
                an error opened it, which its request raises as its own.
        """
        with self._lock:
            opened = self._opened
        if opened is None or opened.code is not None:
            msg = (
                f"the circuit breaker of the limit group {self.name} was not opened"
                " by a response"
            )
            raise InternalError(msg)
        msg = (
            f'the request to "{url}" {opened.failure()}, which opened the circuit'
            f" breaker of the limit group {self.name} after"
            f" {self._policy.numbers.breaker_threshold} consecutive failed attempts"
        )
        return CircuitOpenError(msg, url=url, attempts_used=attempts_used)

    def answer(self, status: int, feedback: Feedback, attempt: Attempt) -> Answer:
        """Make what a response head did to the group into what the retry rules read.

        Args:
            status: The response's status.
            feedback: What `on_response` returned for it.
            attempt: The attempt that it answered.

        Returns:
            The answer, which holds the error of an open breaker when the
            response opened it, so that the retry rules end the request with
            that error before any other rule.
        """
        opened = (
            self.opened_error(url=attempt.url, attempts_used=attempt.number)
            if feedback.opened
            else None
        )
        return Answer(
            status,
            paused=feedback.pause is not None,
            too_long=feedback.retry_after_too_long,
            opened=opened,
        )

    # The helpers below read the state of the group, so each runs only while
    # the caller holds the lock.

    def _fail(self, opener: _Opened) -> bool:
        # Count one failed attempt, and say whether it opened the breaker.
        self._failures += 1
        if (
            self._opened is not None
            or self._failures < self._policy.numbers.breaker_threshold
        ):
            return False
        self._opened = opener
        return True

    # Each of these takes the monotonic time.

    def _worst_recent(self, now: float) -> ThrottleStatus | None:
        window = self._policy.numbers.recent_window
        return _worst(
            status for status, seen in self._seen.items() if now < seen + window
        )

    def _cap(self, now: float) -> float:
        if self._worst_recent(now) in _SLOWING:
            return min(self._policy.rate, self._policy.numbers.rate_at_red)
        return self._policy.rate

    def _rate(self, now: float) -> float:
        if now < self._halved_until:
            return self._cap(now) * self._policy.numbers.rate_after_pause
        return self._cap(now)


def try_admit(stored: StoredTime, group: GroupState, clock: Clock) -> Admission | None:
    """Ask once for the admission of one request, under the group's lock.

    The clock is read under the lock, after the stored time. The call is
    short and synchronous, so the polite client runs it in a worker thread.

    Args:
        stored: The stored times.
        group: The group's state.
        clock: The clock.

    Returns:
        What the admission decides, with the stored time updated to match;
        or `None` if the group's lock is held elsewhere, so that nothing was
        decided.
    """
    decided: list[Admission] = []

    def change(current: datetime | None) -> datetime | None:
        admission = group.admit(current, Instant.read(clock))
        decided.append(admission)
        return admission.stored

    if not stored.update(group.name, change):
        return None
    return decided[0]


def try_hold(
    stored: StoredTime, group: GroupState, until: datetime, clock: Clock
) -> bool:
    """Move the group's stored time to at least a given time, under its lock.

    Args:
        stored: The stored times.
        group: The group's state.
        until: The time the stored time must be at least, such as a
            `Feedback.hold_until`.
        clock: The clock.

    Returns:
        Whether the stored time was moved; `False` if the group's lock is
        held elsewhere, so that the caller tries again later.
    """
    return stored.update(
        group.name, lambda current: group.hold(current, until, Instant.read(clock))
    )


class Politeness:
    """The politeness state of the whole process, one `GroupState` for each group.

    The code that composes the process creates one and hands it to every
    client, so that every event loop and thread shares each group's recent
    statuses, pauses, breaker, and rate; each test creates its own.
    """

    def __init__(self) -> None:
        """Start with no group."""
        self._lock = threading.Lock()
        self._groups: dict[str, GroupState] = {}

    def group(self, policy: GroupPolicy) -> GroupState:
        """Return the state of a policy's limit group, created on first use.

        Args:
            policy: The group's policy.

        Returns:
            The group's state, the same for every call that names the group.

        Raises:
            InternalError: If the group was first given a different policy,
                since one group has one policy in a process.
        """
        with self._lock:
            state = self._groups.get(policy.name)
            if state is None:
                state = self._groups[policy.name] = GroupState(policy)
        if state.policy != policy:
            msg = f"the limit group {policy.name} was given two different policies"
            raise InternalError(msg)
        return state


def _worst(statuses: Iterable[ThrottleStatus]) -> ThrottleStatus | None:
    return max(statuses, key=_SEVERITY.index, default=None)


def _pause(
    pauses: int, throttles: int, stated: float | None, numbers: Numbers
) -> float | None:
    # The pause that a response drew: the longest of its 503 or Black
    # schedule, its 429 schedule, and its stated wait, but never shorter than
    # the shortest pause. A count is above zero only when this response
    # raised it.
    drawn: list[float] = []
    if pauses:
        drawn.append(
            doubling(numbers.pause_after_503, numbers.pause_after_503_max, pauses)
        )
    if throttles:
        drawn.append(
            doubling(numbers.pause_after_429, numbers.pause_after_429_max, throttles)
        )
    if stated is not None:
        drawn.append(min(stated, numbers.retry_after_max))
    if not drawn:
        return None
    return max(numbers.shortest_pause, *drawn)


def _span(seconds: float) -> timedelta:
    # A stored time keeps whole microseconds, so an interval is rounded up to
    # one: rounded down, three intervals of a third of a second would end
    # inside the second and let a fourth request into it.
    return timedelta(microseconds=math.ceil(seconds * 1_000_000))

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Retries: which failures are tried again, the wait before a retry, and `Retry-After`.

ADR 0033 and ADR 0064 set the rules, and the polite client applies them to
each attempt of a call:

- A call makes at most five attempts in all (`MAX_ATTEMPTS`). A request
  states how many it may still use, so a caller that repeats a call passes
  on only what is left, and a retry is made only while one is left.
- Before its response head, an attempt that failed to connect, timed out in
  a phase, or was answered with a malformed response is tried again, and so
  is a response with status 429, 500, 502, 503, or 504. Nothing else is. A
  certificate or a hostname that does not verify is never tried again
  (ADR 0064).
- A POST is tried again only when its request says that it only reads, as a
  PUG-REST or GraphQL query does; a GET or a HEAD always only reads.
- Before a retry that no pause governs, the request waits for a time drawn
  with full jitter: uniformly from zero to a bound that starts at
  `backoff_base` and doubles with each attempt of the call, up to
  `backoff_cap`. The draw comes from a random source that the caller passes
  in (ADR 0008), so a test can fix it. A retry that a pause governs waits
  for the pause instead, through the limiter, as every retry passes through
  the limiter.
- `Retry-After` is read in both of its forms, a number of seconds and an HTTP
  date, which is set against the wall-clock time of the `Clock` port, and it
  is acted on only on a 429, a 503, or a redirect. A stated time of up to
  `retry_after_max` pauses the group, which is the limiter's to do, and the
  request is tried again after it; a longer one fails the request with
  `RetryAfterTooLongError`.

A failure after the caller has begun to read a body is the caller's to
handle, with the attempts that are left. Like the limiter, this module is
logic alone: it opens no file and no socket, and waits for nothing, so its
tests run under mutation testing (ADR 0067).
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Protocol

from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    CircuitOpenError,
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    RetriesExhaustedError,
    RetryAfterTooLongError,
)
from provsnap._net.policy import Numbers
from provsnap._ports import MAX_ATTEMPTS, Headers, Method, Request

RETRIED_STATUSES = frozenset(
    {
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)
"""The statuses whose request is tried again (ADR 0033)."""

REDIRECT_STATUSES = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    }
)
"""The statuses of a redirect, which the polite client follows by hand."""

RETRY_AFTER_STATUSES = REDIRECT_STATUSES | {
    HTTPStatus.TOO_MANY_REQUESTS,
    HTTPStatus.SERVICE_UNAVAILABLE,
}
"""The statuses whose `Retry-After` is acted on (ADR 0064)."""

RETRIED_ERRORS: tuple[type[NetworkError], ...] = (
    ConnectFailedError,
    PhaseTimeoutError,
    ProtocolError,
)
"""The errors, before a response head, whose request is tried again.

`TlsFailedError` is not among them: a certificate failure is never retried
(ADR 0064).
"""

_RETRY_AFTER = "Retry-After"
_OPTIONAL_WHITESPACE = " \t"
_DELAY = re.compile(r"[0-9]+")
_MONTH = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_DAY_NAME = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_TIME = r"([0-9]{2}):([0-9]{2}):([0-9]{2})"
# The three forms of an HTTP date, each read exactly, with no whitespace
# but single spaces, as RFC 9110 section 5.6.7 has them.
_IMF_FIXDATE = re.compile(
    rf"{_DAY_NAME}, ([0-9]{{2}}) {_MONTH} ([0-9]{{4}}) {_TIME} GMT"
)
_RFC850_DATE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),"
    rf" ([0-9]{{2}})-{_MONTH}-([0-9]{{2}}) {_TIME} GMT"
)
_ASCTIME_DATE = re.compile(
    rf"{_DAY_NAME} {_MONTH} ([0-9]{{2}}| [0-9]) {_TIME} ([0-9]{{4}})"
)
_MONTHS = {
    name: number
    for number, name in enumerate(
        (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        ),
        start=1,
    )
}
_CENTURY = 100
_HALF_CENTURY = 50
_LEAP_SECOND = 60
_LAST_SECOND = "59"


class RandomSource(Protocol):
    """Where the jitter of a backoff is drawn from (ADR 0008).

    `random.Random` is one; the process passes one in, and a test passes one
    with a fixed seed or a fixed sequence of draws.
    """

    def random(self) -> float:
        """Draw a number.

        Returns:
            A number from 0 to 1.
        """
        ...


@dataclass(frozen=True, slots=True)
class Attempt:
    """One attempt of a request, which has just ended.

    Attributes:
        request: The request, which states how many attempts it may use.
        number: The attempt's number among those that the request may use,
            from 1.
        url: The request's URL in redacted form, for an error to hold.
    """

    request: Request
    number: int
    url: RedactedUrl

    def __post_init__(self) -> None:
        """Check the attempt's number.

        Raises:
            InternalError: If the number is not from 1 to the attempts that
                the request may use.
        """
        if (
            type(self.number) is not int
            or not 1 <= self.number <= self.request.attempts_left
        ):
            shown = (
                repr(self.number)
                if type(self.number) is int
                else f"a {type(self.number).__name__}"
            )
            msg = (
                "an attempt is numbered from 1 to the"
                f" {self.request.attempts_left} that its request may use, not {shown}"
            )
            raise InternalError(msg)


@dataclass(frozen=True, slots=True)
class Answer:
    """What answered an attempt with a response head, as the retry rules read it.

    The limiter builds it from what the head did to the group, with
    `GroupState.answer`.

    Attributes:
        status: The response's status.
        paused: Whether the response drew a pause of the group.
        too_long: Whether it stated a `Retry-After` longer than any that is
            waited out.
        opened: The error that ends the request because the response opened
            its group's circuit breaker, or `None`.
    """

    status: int
    paused: bool = False
    too_long: bool = False
    opened: CircuitOpenError | None = None


@dataclass(frozen=True, slots=True)
class Return:
    """Hand the response to the caller, without trying the request again."""


@dataclass(frozen=True, slots=True)
class Retry:
    """Try the request again, through the limiter.

    Attributes:
        backoff: How long to wait first, in seconds. It is zero when the
            attempt drew a pause, because the limiter waits for the pause.
    """

    backoff: float


@dataclass(frozen=True, slots=True)
class Fail:
    """End the request with an error.

    Attributes:
        error: The error, which states the attempts that the request used.
    """

    error: NetworkError


def doubling(first: float, longest: float, count: int) -> float:
    """Return a value of a schedule that starts at `first` and doubles.

    Args:
        first: The schedule's first value, no more than `longest`.
        longest: The value that the schedule never passes.
        count: Which value, from 1.

    Returns:
        `first` doubled `count - 1` times, but never more than `longest`.

    Examples:
        >>> [doubling(10.0, 300.0, count) for count in range(1, 8)]
        [10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0]
    """
    value = first
    # One doubling at a time, so that a long run of counts cannot overflow.
    for _ in range(1, count):
        value = min(longest, 2 * value)
    return value


def may_retry(request: Request) -> bool:
    """Say whether a request may be sent again at all.

    Args:
        request: The request.

    Returns:
        Whether it only reads: a GET, a HEAD, or a POST marked as one that
        only reads.
    """
    return request.method is not Method.POST or request.reads_only


def retry_after(status: int, headers: Headers, now: datetime) -> float | None:
    """Return the wait that a response's `Retry-After` states, where it is acted on.

    Args:
        status: The response's status.
        headers: The response's header fields.
        now: The wall-clock time, in UTC, that a date is set against.

    Returns:
        The stated wait in seconds, zero for a date that has passed, if the
        status is a 429, a 503, or a redirect and the response has one
        `Retry-After` field that parses; otherwise `None`. A field given more
        than once states no one wait, and is not acted on.
    """
    if status not in RETRY_AFTER_STATUSES:
        return None
    values = headers.get_all(_RETRY_AFTER)
    if len(values) != 1:
        return None
    return parse_retry_after(values[0], now)


def parse_retry_after(value: str, now: datetime) -> float | None:
    """Parse the value of a `Retry-After` field.

    RFC 9110 section 10.2.3 gives it two forms, a number of seconds and an
    HTTP date, and section 5.6.7 gives the date three formats, which a
    recipient must all accept: the `IMF-fixdate`, and the obsolete
    `rfc850-date` and `asctime-date`. Each is case-sensitive.

    Args:
        value: The field's value, as served.
        now: The wall-clock time, in UTC, that a date is set against.

    Returns:
        The wait in seconds, zero for a date that has passed, or `None` if the
        value is neither form or names no real time.

    Examples:
        >>> from datetime import UTC, datetime
        >>> now = datetime(2026, 12, 1, 12, tzinfo=UTC)
        >>> parse_retry_after("120", now)
        120.0
        >>> parse_retry_after("Tue, 01 Dec 2026 12:01:30 GMT", now)
        90.0
    """
    text = value.strip(_OPTIONAL_WHITESPACE)
    if _DELAY.fullmatch(text) is not None:
        # A string of digits too long for a float reads as infinity.
        return float(text)
    moment = _http_date(text, now)
    if moment is None:
        return None
    return max(0.0, (moment - now).total_seconds())


def _http_date(text: str, now: datetime) -> datetime | None:
    if (match := _IMF_FIXDATE.fullmatch(text)) is not None:
        day, month, year, hour, minute, second = match.groups()
        return _moment(int(year), month, day, (hour, minute, second))
    if (match := _RFC850_DATE.fullmatch(text)) is not None:
        day, month, year, hour, minute, second = match.groups()
        return _moment(_full_year(int(year), now), month, day, (hour, minute, second))
    if (match := _ASCTIME_DATE.fullmatch(text)) is not None:
        month, day, hour, minute, second, year = match.groups()
        return _moment(int(year), month, day, (hour, minute, second))
    return None


def _full_year(two_digits: int, now: datetime) -> int:
    # The year that ends in the two digits and lies within 50 years of now.
    # RFC 9110 section 5.6.7 reads a year more than 50 years ahead as the
    # most recent past year with those digits. A year 50 years or more behind
    # is read in the next century instead. So near the end of a century, a
    # date that a server means as a moment ahead is not taken as long past.
    year = now.year - now.year % _CENTURY + two_digits
    if year > now.year + _HALF_CENTURY:
        return year - _CENTURY
    if year <= now.year - _HALF_CENTURY:
        return year + _CENTURY
    return year


def _moment(
    year: int, month: str, day: str, clock: tuple[str, str, str]
) -> datetime | None:
    hour, minute, second = clock
    if int(second) == _LEAP_SECOND:
        # RFC 9110 section 5.6.7 lets the second be 60, a leap second, which
        # `datetime` cannot hold. It ends one second after the 59th, at the
        # first second of the minute after, when the wait it asks for ends.
        last = _moment(year, month, day, (hour, minute, _LAST_SECOND))
        return None if last is None else last + timedelta(seconds=1)
    try:
        return datetime(
            year,
            _MONTHS[month],
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=UTC,
        )
    except ValueError:
        # A day, an hour, or a second that no calendar has, such as
        # 30 February or a second of 61, names no time that can be waited for.
        return None


class Retries:
    """The retry rules of one limit group, with the source of its jitter."""

    def __init__(self, numbers: Numbers, source: RandomSource) -> None:
        """Hold the group's numbers and the random source.

        Args:
            numbers: The group's politeness numbers.
            source: Where the jitter of each backoff is drawn from.
        """
        self._numbers = numbers
        self._source = source

    def backoff(self, attempt: int) -> float:
        """Draw the wait before the attempt that follows `attempt`.

        Args:
            attempt: The number of the attempt of the call that failed, from
                1, counted over the whole call.

        Returns:
            A time in seconds, drawn uniformly from zero to the bound,
            `backoff_base` doubled for each attempt before `attempt`, up to
            `backoff_cap`.

        Raises:
            InternalError: If the random source draws a number that is not
                from 0 to 1.
        """
        bound = doubling(self._numbers.backoff_base, self._numbers.backoff_cap, attempt)
        draw = self._source.random()
        if not 0 <= draw <= 1:
            msg = f"a random source drew {draw!r}, which is not from 0 to 1"
            raise InternalError(msg)
        return bound * draw

    def after_response(self, attempt: Attempt, answer: Answer) -> Return | Retry | Fail:
        """Decide what follows an attempt that was answered.

        Args:
            attempt: The attempt.
            answer: What answered it.

        Returns:
            `Fail` with the opening error if the response opened its group's
            circuit breaker, before any other rule and whatever the status,
            a Black 200 included. Otherwise, `Fail` with
            `RetryAfterTooLongError` if the stated wait is too long, whatever
            the request. Otherwise, for a status that is retried, on a request
            that may be sent again: `Retry`, with no backoff when a pause
            governs the retry, while an attempt is left, and else `Fail` with
            `RetriesExhaustedError`. Otherwise, `Return`.
        """
        status = answer.status
        if answer.opened is not None:
            return Fail(answer.opened)
        if answer.too_long:
            msg = (
                f'the request to "{attempt.url}" was answered with status {status} and'
                f" asked by Retry-After to wait more than"
                f" {self._numbers.retry_after_max:g} s, which is never waited out"
            )
            return Fail(
                RetryAfterTooLongError(
                    msg, url=attempt.url, attempts_used=attempt.number
                )
            )
        if status not in RETRIED_STATUSES or not may_retry(attempt.request):
            return Return()
        if attempt.number >= attempt.request.attempts_left:
            msg = (
                f'the request to "{attempt.url}" was answered with status {status} on'
                f" the last of its {attempt.number} attempts"
            )
            return Fail(
                RetriesExhaustedError(
                    msg, url=attempt.url, attempts_used=attempt.number
                )
            )
        return Retry(0.0 if answer.paused else self.backoff(_in_call(attempt)))

    def after_error(
        self, attempt: Attempt, error: NetworkError, *, opened: bool
    ) -> Retry | Fail:
        """Decide what follows an attempt that failed before its response head.

        Args:
            attempt: The attempt.
            error: The typed error that ended it.
            opened: Whether the error opened its group's circuit breaker, as
                the limiter's `GroupState.record_failure` says. The request
                then ends with the error as its own.

        Returns:
            `Retry`, after a backoff, for an error that is retried and did not
            open the breaker, on a request that may be sent again, while an
            attempt is left. Otherwise, `Fail` with a copy of the error that
            states the attempts used.
        """
        if (
            not opened
            and isinstance(error, RETRIED_ERRORS)
            and may_retry(attempt.request)
            and attempt.number < attempt.request.attempts_left
        ):
            return Retry(self.backoff(_in_call(attempt)))
        return Fail(error.with_attempts(attempt.number))

    def before_repeat(self, request: Request) -> float:
        """Draw the wait before a request that repeats a call after a failure.

        A reader that repeats its call, as after a body that broke off or a
        resume that gained nothing, passes on the attempts that are left. The
        repeat waits the backoff of the call's last failed attempt, the
        number that the attempts left give, as the client's own retries do.

        Args:
            request: The request, before its first admission.

        Returns:
            Zero for a request that may use every attempt of a call, which
            repeats nothing; otherwise the backoff for the attempt numbered
            `MAX_ATTEMPTS` less the attempts left.
        """
        failed = MAX_ATTEMPTS - request.attempts_left
        if failed == 0:
            return 0.0
        return self.backoff(failed)


def _in_call(attempt: Attempt) -> int:
    # The attempt's number over the whole call, which may have used attempts
    # in an earlier request before this one.
    return MAX_ATTEMPTS - attempt.request.attempts_left + attempt.number

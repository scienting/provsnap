# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the retry rules, `provsnap._net.retry`.

Every number comes from the policy's `Numbers`, and a test that needs other
numbers builds its own. The random source of a backoff is a fake that draws
a fixed sequence, so no verdict rests on a random draw.
"""

import random
from datetime import UTC, datetime, timedelta

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    CeilingExceededError,
    CircuitOpenError,
    ConnectFailedError,
    DeadlineExceededError,
    EncodingRefusedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    ResponseTooLargeError,
    RetriesExhaustedError,
    RetryAfterTooLongError,
    SecondLayerRefusedError,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.policy import Numbers
from provsnap._net.retry import (
    REDIRECT_STATUSES,
    RETRIED_ERRORS,
    RETRIED_STATUSES,
    RETRY_AFTER_STATUSES,
    Answer,
    Attempt,
    Fail,
    RandomSource,
    Retries,
    Retry,
    Return,
    doubling,
    may_retry,
    parse_retry_after,
    retry_after,
)
from provsnap._net.urls import redact_url
from provsnap._ports import MAX_ATTEMPTS, Headers, Method, Request, ResponseClass

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
URL = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/2244/JSON?key=canary"
SHOWN = redact_url(URL)
NUMBERS = Numbers()


class Draws:
    """A random source that draws the numbers it was given, in turn."""

    def __init__(self, *draws: float) -> None:
        """Hold the draws.

        Args:
            draws: The numbers to draw, in order.
        """
        self._draws = list(draws)
        self.drawn = 0

    def random(self) -> float:
        """Draw the next number.

        Returns:
            The number.
        """
        self.drawn += 1
        return self._draws.pop(0)


def _request(
    method: Method = Method.GET, *, reads_only: bool = False, attempts_left: int = 5
) -> Request:
    body = b"{}" if method is Method.POST else None
    return Request(
        method=method,
        url=URL,
        response_class=ResponseClass.API,
        reads_only=reads_only,
        body=body,
        attempts_left=attempts_left,
    )


def _attempt(number: int = 1, request: Request | None = None) -> Attempt:
    return Attempt(request or _request(), number, SHOWN)


def _retries(*draws: float, numbers: Numbers = NUMBERS) -> tuple[Retries, Draws]:
    source = Draws(*draws)
    return Retries(numbers, source), source


def _error(kind: type[NetworkError]) -> NetworkError:
    return kind(f'the request to "{SHOWN}" failed', url=SHOWN)


def _headers(*fields: tuple[str, str]) -> Headers:
    return Headers(fields)


def test_the_status_sets_are_those_of_the_rules() -> None:
    """Retried statuses, redirects, and where `Retry-After` is acted on."""
    assert {429, 500, 502, 503, 504} == RETRIED_STATUSES
    assert {301, 302, 303, 307, 308} == REDIRECT_STATUSES
    assert {301, 302, 303, 307, 308, 429, 503} == RETRY_AFTER_STATUSES
    assert TlsFailedError not in RETRIED_ERRORS


def test_a_doubling_schedule_starts_at_its_first_value_and_stops_at_its_longest() -> (
    None
):
    """Each value is twice the one before, until the longest holds."""
    assert [doubling(1.0, 60.0, count) for count in range(1, 9)] == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        32.0,
        60.0,
        60.0,
    ]
    assert [doubling(0.3, 1.0, count) for count in range(1, 5)] == [
        0.3,
        0.6,
        1.0,
        1.0,
    ]


def test_a_long_doubling_schedule_does_not_overflow() -> None:
    """A count far past the longest value stays at it."""
    assert doubling(1.0, 60.0, 5000) == 60.0


def test_the_backoff_is_full_jitter_under_a_doubling_bound() -> None:
    """The draw scales the bound, which doubles with the attempt to its cap."""
    retries, _ = _retries(*[0.5] * 8)
    bounds = [
        doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, attempt)
        for attempt in range(1, 9)
    ]
    assert [retries.backoff(attempt) for attempt in range(1, 9)] == [
        bound * 0.5 for bound in bounds
    ]
    assert bounds[:4] == [NUMBERS.backoff_base * 2**exponent for exponent in range(4)]
    assert bounds[-1] == NUMBERS.backoff_cap


def test_the_backoff_spans_zero_to_its_bound() -> None:
    """A draw of 0 waits nothing, and a draw of 1 waits the whole bound."""
    retries, _ = _retries(0.0, 1.0, 0.25)
    assert retries.backoff(3) == 0.0
    assert retries.backoff(3) == 4 * NUMBERS.backoff_base
    assert retries.backoff(1) == 0.25 * NUMBERS.backoff_base


def test_the_backoff_reads_its_numbers_from_the_policy() -> None:
    """A policy's own base and cap set the bounds."""
    numbers = Numbers(backoff_base=0.1, backoff_cap=0.3)
    retries, _ = _retries(1.0, 1.0, 1.0, numbers=numbers)
    assert [retries.backoff(attempt) for attempt in (1, 2, 3)] == [0.1, 0.2, 0.3]


@pytest.mark.parametrize("draw", [-0.1, 1.5, float("nan"), float("inf")])
def test_a_draw_outside_zero_to_one_is_a_defect(draw: float) -> None:
    """A random source that breaks its contract fails loudly."""
    retries, _ = _retries(draw)
    with raises_exactly(
        InternalError, f"a random source drew {draw!r}, which is not from 0 to 1"
    ):
        retries.backoff(1)


def test_a_seeded_source_gives_the_same_backoffs() -> None:
    """The standard library's `random.Random` is a source, and a seed fixes it."""
    first: RandomSource = random.Random(7)  # noqa: S311 - jitter, not a secret
    second = random.Random(7)  # noqa: S311 - jitter, not a secret
    one = Retries(NUMBERS, first)
    two = Retries(NUMBERS, second)
    draws = [one.backoff(attempt) for attempt in range(1, 6)]
    assert draws == [two.backoff(attempt) for attempt in range(1, 6)]
    for attempt, wait in enumerate(draws, start=1):
        assert 0 <= wait <= doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, attempt)


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (_request(Method.GET), True),
        (_request(Method.HEAD), True),
        (_request(Method.POST, reads_only=True), True),
        (_request(Method.POST), False),
    ],
)
def test_only_a_request_that_only_reads_is_sent_again(
    request_: Request, *, expected: bool
) -> None:
    """A POST is retried only when it says that it only reads."""
    assert may_retry(request_) is expected


@pytest.mark.parametrize("status", sorted(RETRY_AFTER_STATUSES))
def test_retry_after_is_read_on_a_429_a_503_or_a_redirect(status: int) -> None:
    """The stated wait comes back for each status that acts on it."""
    assert retry_after(status, _headers(("Retry-After", "120")), NOW) == 120.0
    assert retry_after(status, _headers(("retry-after", "7")), NOW) == 7.0


@pytest.mark.parametrize("status", [200, 204, 300, 304, 400, 404, 500, 502, 504])
def test_retry_after_is_ignored_on_any_other_status(status: int) -> None:
    """A 200 or a 500 that states a wait states none that is acted on."""
    assert retry_after(status, _headers(("Retry-After", "120")), NOW) is None


def test_retry_after_given_twice_or_not_at_all_states_no_wait() -> None:
    """A field given more than once names no one wait; an absent one, none."""
    assert retry_after(503, _headers(), NOW) is None
    twice = _headers(("Retry-After", "5"), ("Retry-After", "5"))
    assert retry_after(503, twice, NOW) is None


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("0", 0.0),
        ("120", 120.0),
        ("007", 7.0),
        (" 30\t", 30.0),
        ("300", 300.0),
        ("301", 301.0),
    ],
)
def test_retry_after_in_seconds(value: str, seconds: float) -> None:
    """A number of seconds is read as it is, around optional whitespace."""
    assert parse_retry_after(value, NOW) == seconds


def test_a_retry_after_too_long_for_a_float_reads_as_infinity() -> None:
    """A hostile value of hundreds of digits is longer than any wait."""
    assert parse_retry_after("9" * 400, NOW) == float("inf")


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "-1",
        "+5",
        "1.5",
        "1e3",
        "12 s",
        "thirty",
        "٣",
        "\xa030",
        "\r30",
    ],
)
def test_a_retry_after_that_does_not_parse_states_no_wait(value: str) -> None:
    """Only ASCII digits are a number of seconds, and only after a space or tab."""
    assert parse_retry_after(value, NOW) is None


@pytest.mark.parametrize(
    "value",
    [
        "Tue, 01 Dec 2026 12:01:30 GMT",
        "Tuesday, 01-Dec-26 12:01:30 GMT",
        "Tue Dec  1 12:01:30 2026",
        "Tue Dec 01 12:01:30 2026",
        " Tue, 01 Dec 2026 12:01:30 GMT\t",
    ],
)
def test_retry_after_as_a_date_in_each_format(value: str) -> None:
    """The `IMF-fixdate`, `rfc850-date`, and `asctime-date` forms, set against now."""
    assert parse_retry_after(value, NOW) == 90.0


def test_a_retry_after_date_that_has_passed_waits_nothing() -> None:
    """A date before now, or now itself, is a wait of zero."""
    assert parse_retry_after("Tue, 01 Dec 2026 11:59:00 GMT", NOW) == 0.0
    assert parse_retry_after("Tue, 01 Dec 2026 12:00:00 GMT", NOW) == 0.0
    assert parse_retry_after("Sun, 06 Nov 1994 08:49:37 GMT", NOW) == 0.0


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("Tue, 01 Dec 2026 12:00:60 GMT", 60.0),
        ("Tuesday, 01-Dec-26 12:00:60 GMT", 60.0),
        ("Tue Dec  1 12:00:60 2026", 60.0),
        ("Tue, 01 Dec 2026 12:00:59 GMT", 59.0),
    ],
)
def test_a_leap_second_ends_where_the_next_minute_begins(
    value: str, seconds: float
) -> None:
    """RFC 9110 allows a second of 60, read as the first second of the next minute."""
    assert parse_retry_after(value, NOW) == seconds


def test_a_leap_second_at_the_end_of_a_year_ends_in_the_next() -> None:
    """The 23:59:60 of 31 December is midnight of the new year."""
    expected = datetime(2027, 1, 1, tzinfo=UTC) - NOW
    value = "Thu, 31 Dec 2026 23:59:60 GMT"
    assert parse_retry_after(value, NOW) == expected.total_seconds()


def test_a_retry_after_date_keeps_its_fraction_of_a_second() -> None:
    """A wall clock between seconds gives a wait with the same fraction."""
    now = NOW + timedelta(microseconds=250_000)
    assert parse_retry_after("Tue, 01 Dec 2026 12:00:10 GMT", now) == 9.75


@pytest.mark.parametrize(
    ("value", "now", "year"),
    [
        ("Wednesday, 01-Dec-76 12:00:00 GMT", NOW, 2076),
        ("Thursday, 01-Dec-77 12:00:00 GMT", NOW, 1977),
        ("Monday, 01-Dec-00 12:00:00 GMT", NOW, 2000),
        ("Saturday, 01-Jan-01 00:00:00 GMT", datetime(2099, 6, 1, tzinfo=UTC), 2101),
        ("Friday, 01-Jan-49 00:00:00 GMT", datetime(2099, 6, 1, tzinfo=UTC), 2149),
        ("Friday, 01-Jan-50 00:00:00 GMT", datetime(2099, 6, 1, tzinfo=UTC), 2050),
    ],
)
def test_a_two_digit_year_lies_within_fifty_years_of_now(
    value: str, now: datetime, year: int
) -> None:
    """RFC 9110 reads a year more than 50 years ahead as one in the past."""
    month, day, hour = (12, 1, 12) if "Dec" in value else (1, 1, 0)
    expected = datetime(year, month, day, hour, tzinfo=UTC)
    assert parse_retry_after(value, now) == max(0.0, (expected - now).total_seconds())


@pytest.mark.parametrize(
    "value",
    [
        "Tue, 30 Feb 2026 12:00:00 GMT",
        "Tue, 01 Dec 2026 24:00:00 GMT",
        "Tue, 01 Dec 2026 12:60:00 GMT",
        "Tue, 01 Dec 2026 12:00:61 GMT",
        "Mon, 30 Feb 2026 23:59:60 GMT",
        "Tue, 01 Dec 0000 12:00:00 GMT",
        "Monday, 30-Feb-26 12:00:00 GMT",
        "Tue Feb 30 12:00:00 2026",
        "tue, 01 Dec 2026 12:01:30 GMT",
        "Tue, 01 dec 2026 12:01:30 GMT",
        "Tue, 01 Dec 2026 12:01:30 gmt",
        "Tue, 01 Dec 2026 12:01:30 UTC",
        "Tue, 1 Dec 2026 12:01:30 GMT",
        "Tue, 01 Dec 26 12:01:30 GMT",
        "Tue,  01 Dec 2026 12:01:30 GMT",
        "Tuesday, 01 Dec 2026 12:01:30 GMT",
        "Tue, 01-Dec-26 12:01:30 GMT",
        "Tuesday, 01-Dec-2026 12:01:30 GMT",
        "Tue Dec 1 12:01:30 2026",
        "Tue Dec  1 12:01:30 26",
        "Tue, 01 Foo 2026 12:01:30 GMT",
        "2026-12-01T12:01:30Z",
    ],
)
def test_a_retry_after_date_that_is_not_a_real_http_date_states_no_wait(
    value: str,
) -> None:
    """A malformed date, or one that no calendar has, is not acted on."""
    assert parse_retry_after(value, NOW) is None


@pytest.mark.parametrize("number", [0, 6, -1])
def test_an_attempt_is_numbered_within_the_request(number: int) -> None:
    """A number outside 1 to the attempts left is a defect of the caller."""
    with raises_exactly(
        InternalError,
        "an attempt is numbered from 1 to the 5 that its request may use, not"
        f" {number}",
    ):
        _attempt(number)


def test_an_attempt_past_a_request_with_fewer_attempts_is_a_defect() -> None:
    """A request that may use three has no fourth attempt."""
    with raises_exactly(
        InternalError,
        "an attempt is numbered from 1 to the 3 that its request may use, not 4",
    ):
        _attempt(4, _request(attempts_left=3))
    assert _attempt(3, _request(attempts_left=3)).number == 3


@pytest.mark.parametrize("number", [True, 1.0, "1"])
def test_an_attempt_number_is_an_integer(number: object) -> None:
    """A number of another type is shown by its type alone."""
    with raises_exactly(
        InternalError,
        "an attempt is numbered from 1 to the 5 that its request may use, not a"
        f" {type(number).__name__}",
    ):
        Attempt(_request(), untyped(number), SHOWN)


@pytest.mark.parametrize("status", sorted(RETRIED_STATUSES))
def test_a_retried_status_is_tried_again_after_a_backoff(status: int) -> None:
    """With no pause, the retry waits a draw under the attempt's bound."""
    retries, source = _retries(0.5)
    step = retries.after_response(_attempt(2), Answer(status))
    assert step == Retry(0.5 * doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, 2))
    assert source.drawn == 1


def test_a_retry_that_a_pause_governs_has_no_backoff() -> None:
    """The limiter waits for the pause, so nothing is drawn."""
    retries, source = _retries()
    for status in (429, 503):
        step = retries.after_response(_attempt(1), Answer(status, paused=True))
        assert step == Retry(0.0)
    assert source.drawn == 0


def test_the_backoff_counts_the_attempts_of_the_whole_call() -> None:
    """A request that may use three is the call's third attempt onward."""
    retries, _ = _retries(1.0, 1.0)
    request = _request(attempts_left=3)
    first = retries.after_response(_attempt(1, request), Answer(500))
    second = retries.after_response(_attempt(2, request), Answer(500))
    assert first == Retry(doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, 3))
    assert second == Retry(doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, 4))


@pytest.mark.parametrize("status", [200, 204, 206, 301, 302, 304, 400, 404, 501, 505])
def test_any_other_status_goes_to_the_caller(status: int) -> None:
    """A status that is not retried is returned, a redirect and a 204 included."""
    retries, source = _retries()
    for paused in (False, True):
        step = retries.after_response(_attempt(1), Answer(status, paused=paused))
        assert step == Return()
    assert source.drawn == 0


def test_a_retried_status_on_the_last_attempt_ends_the_request() -> None:
    """The request fails with the error of retries exhausted."""
    retries, source = _retries()
    for number, request in ((5, _request()), (2, _request(attempts_left=2))):
        step = retries.after_response(
            _attempt(number, request), Answer(503, paused=True)
        )
        assert isinstance(step, Fail)
        assert type(step.error) is RetriesExhaustedError
        assert str(step.error) == (
            f'the request to "{SHOWN}" was answered with status 503 on the last of'
            f" its {number} attempts"
        )
        assert (step.error.url, step.error.attempts_used) == (SHOWN, number)
    assert source.drawn == 0


def test_a_retry_after_too_long_ends_any_request() -> None:
    """Whatever the request and the attempt, the stated wait fails it."""
    retries, source = _retries()
    for request, number in (
        (_request(), 1),
        (_request(), 5),
        (_request(Method.POST), 1),
    ):
        for status in (429, 503, 302):
            step = retries.after_response(
                _attempt(number, request), Answer(status, paused=True, too_long=True)
            )
            assert isinstance(step, Fail)
            assert type(step.error) is RetryAfterTooLongError
            assert str(step.error) == (
                f'the request to "{SHOWN}" was answered with status {status} and'
                " asked by Retry-After to wait more than"
                f" {NUMBERS.retry_after_max:g} s, which is never waited out"
            )
            assert (step.error.url, step.error.attempts_used) == (SHOWN, number)
    assert source.drawn == 0


def test_a_post_that_does_not_only_read_is_never_tried_again() -> None:
    """Its retried status goes to the caller, and its error ends it."""
    retries, source = _retries(0.5, 0.5)
    post = _request(Method.POST)
    assert (
        retries.after_response(_attempt(1, post), Answer(503, paused=True)) == Return()
    )
    step = retries.after_error(
        _attempt(1, post), _error(ConnectFailedError), opened=False
    )
    assert isinstance(step, Fail)
    assert type(step.error) is ConnectFailedError
    reader = _request(Method.POST, reads_only=True)
    assert retries.after_response(
        _attempt(1, reader), Answer(503, paused=True)
    ) == Retry(0.0)
    assert isinstance(
        retries.after_error(
            _attempt(1, reader), _error(ConnectFailedError), opened=False
        ),
        Retry,
    )
    assert source.drawn == 1


@pytest.mark.parametrize("kind", RETRIED_ERRORS)
def test_an_error_before_the_head_is_tried_again(kind: type[NetworkError]) -> None:
    """A failure to connect, a timeout, or a malformed response, after a backoff."""
    retries, source = _retries(0.75)
    step = retries.after_error(_attempt(3), _error(kind), opened=False)
    assert step == Retry(0.75 * doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, 3))
    assert source.drawn == 1


@pytest.mark.parametrize(
    "kind",
    [
        TlsFailedError,
        EncodingRefusedError,
        ResponseTooLargeError,
        DeadlineExceededError,
        UrlNotAllowedError,
        SecondLayerRefusedError,
        CeilingExceededError,
    ],
)
def test_any_other_error_ends_the_request_at_once(kind: type[NetworkError]) -> None:
    """A certificate failure among them: the error comes back with its attempts."""
    retries, source = _retries()
    error = _error(kind)
    step = retries.after_error(_attempt(2), error, opened=False)
    assert isinstance(step, Fail)
    assert type(step.error) is kind
    assert str(step.error) == str(error)
    assert (step.error.url, step.error.attempts_used) == (SHOWN, 2)
    assert error.attempts_used == 0
    assert source.drawn == 0


@pytest.mark.parametrize("kind", [ConnectFailedError, PhaseTimeoutError, ProtocolError])
def test_an_error_on_the_last_attempt_ends_the_request(
    kind: type[NetworkError],
) -> None:
    """With no attempt left, the error itself ends it."""
    retries, source = _retries()
    for number, request in ((5, _request()), (1, _request(attempts_left=1))):
        step = retries.after_error(
            _attempt(number, request), _error(kind), opened=False
        )
        assert isinstance(step, Fail)
        assert type(step.error) is kind
        assert step.error.attempts_used == number
    assert source.drawn == 0


def test_an_error_that_opened_the_breaker_ends_its_request_as_itself() -> None:
    """Even an error that would be retried, with attempts left, is not."""
    retries, source = _retries(0.5)
    for kind in RETRIED_ERRORS:
        step = retries.after_error(_attempt(1), _error(kind), opened=True)
        assert isinstance(step, Fail)
        assert type(step.error) is kind
        assert step.error.attempts_used == 1
    assert source.drawn == 0


@pytest.mark.parametrize("attempts_left", [4, 3, 2, 1])
def test_a_repeat_waits_the_backoff_of_the_call_s_last_failed_attempt(
    attempts_left: int,
) -> None:
    """The attempts left number the call's last failed attempt, whose bound applies."""
    retries, source = _retries(1.0)
    failed = MAX_ATTEMPTS - attempts_left
    wait = retries.before_repeat(_request(attempts_left=attempts_left))
    assert wait == doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, failed)
    assert source.drawn == 1


def test_a_request_with_every_attempt_repeats_nothing_and_waits_nothing() -> None:
    """A call's first request draws no backoff."""
    retries, source = _retries()
    assert retries.before_repeat(_request()) == 0.0
    assert source.drawn == 0


def test_a_repeat_s_backoff_is_drawn_with_jitter() -> None:
    """The draw scales the bound, as for any retry."""
    retries, _ = _retries(0.25)
    wait = retries.before_repeat(_request(attempts_left=2))
    assert wait == 0.25 * doubling(NUMBERS.backoff_base, NUMBERS.backoff_cap, 3)


def test_a_response_that_opened_the_breaker_ends_its_request_with_that_error() -> None:
    """The opening error comes before every other rule.

    It wins over a stated wait that is too long, the last attempt, a retry,
    and a status that would be returned, a Black 200 among them.
    """
    retries, source = _retries(0.5)
    opened = CircuitOpenError(
        f'the request to "{SHOWN}" was answered with status 503, which opened the'
        " circuit breaker of the limit group fault after 5 consecutive failed"
        " attempts",
        url=SHOWN,
        attempts_used=1,
    )
    for number, request, answer in (
        (1, _request(), Answer(503, paused=True, too_long=True, opened=opened)),
        (5, _request(), Answer(503, paused=True, opened=opened)),
        (1, _request(), Answer(500, opened=opened)),
        (1, _request(), Answer(200, paused=True, opened=opened)),
        (1, _request(Method.POST), Answer(429, opened=opened)),
    ):
        step = retries.after_response(_attempt(number, request), answer)
        assert isinstance(step, Fail)
        assert step.error is opened
    assert source.drawn == 0

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for public dates, precision intervals, windows, and `closed`.

Covers "Date Semantics" in the lock specification (`docs/spec/lock-v1.md`), and
ADR 0025. The mutation tester does not change module constants or enumerations,
so each enumeration of `provsnap._core.dates` is compared here with the
specification's list, every member is run through the function that takes it,
and one value outside each list is rejected.
"""

import dataclasses
import datetime as dt
from collections.abc import Iterator
from typing import override

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core import schema
from provsnap._core.dates import (
    WINDOW_ROLE,
    DateBound,
    Excluded,
    Interval,
    Outcome,
    PassClaims,
    PinKind,
    Precision,
    Window,
    accepts_closed,
    closed_value,
    count_excluded,
    parse_window,
    pass_claims,
    pass_shows_public_before,
    public_interval,
    utc_day,
    window_outcome,
)
from provsnap._core.errors import (
    DateOutOfRangeError,
    InternalError,
    InvalidDateError,
    InvalidWindowError,
    ProvsnapError,
)
from provsnap._core.values import (
    FIRST_DAY,
    LAST_DAY,
    date32_string,
    parse_date_string,
)

UTC = dt.UTC
NOT_A_PRECISION = "is not a precision: day, month, year, or unknown"
NULL_RULE = "_public_on is null exactly when _public_precision is unknown"
OUT_OF_RANGE = "a date32 value lies outside 0001-01-01 to 9999-12-31"
NO_BOUND = "a window needs at least one bound: since, before, or both"
NOT_A_DATE_LIKE = "expected a date string, a datetime.date, or a day count, not"


def _day(text: str) -> int:
    return parse_date_string(text)


def _zone(hours: int, minutes: int = 0) -> dt.timezone:
    return dt.timezone(dt.timedelta(hours=hours, minutes=minutes))


def _window(since: str | None, before: str | None) -> Window:
    return parse_window(since, before)


def test_the_enumerations_are_those_of_the_specification() -> None:
    """Each closed list of the lock specification, member by member."""
    assert tuple(Precision) == ("day", "month", "year", "unknown")
    assert tuple(Outcome) == ("pass", "undated", "imprecise", "outside")
    assert tuple(PinKind) == ("as_of", "release", "rolling")
    assert tuple(DateBound) == ("exact", "lower_bound")
    assert [member.name for member in Precision] == ["DAY", "MONTH", "YEAR", "UNKNOWN"]
    assert [member.name for member in PinKind] == ["AS_OF", "RELEASE", "ROLLING"]


def test_the_window_role_is_the_public_date_role() -> None:
    """`date.public` is the role of `_public_on`, a `date32` with `accession`."""
    assert WINDOW_ROLE == "date.public"
    role = schema.ROLES[WINDOW_ROLE]
    assert role.types == {"date32"}
    assert "accession" in role.members
    reserved = schema._RESERVED_FIELDS  # noqa: SLF001 - the reserved fields hold the role
    public_on = [field.name for field in reserved if field.role == WINDOW_ROLE]
    assert public_on == ["_public_on"]


def test_the_schema_takes_its_bounds_from_here() -> None:
    """A date field's `bound` has the two values of `DateBound`."""
    assert tuple(DateBound) == schema._BOUNDS  # noqa: SLF001 - a constant under test


PRECISION_DATES = {
    Precision.DAY: "2021-09-29",
    Precision.MONTH: "2021-09-01",
    Precision.YEAR: "2021-01-01",
    Precision.UNKNOWN: None,
}


@pytest.mark.parametrize("precision", list(Precision))
def test_every_precision_is_accepted(precision: Precision) -> None:
    """Each precision, as a `str` or a member, gives one interval."""
    public_on = PRECISION_DATES[precision]
    assert public_interval(public_on, precision.value) == public_interval(
        public_on, precision
    )


@pytest.mark.parametrize(
    "precision", ["week", "Day", "DAY", "", " day", "day ", "days", "unknow"]
)
def test_a_precision_outside_the_list_is_rejected(precision: str) -> None:
    """One more value would let a record through with no interval rule."""
    with raises_exactly(InvalidDateError, f"{precision!r} {NOT_A_PRECISION}"):
        public_interval(None, precision)


@pytest.mark.parametrize("precision", [None, 1, b"day", ["day"]])
def test_a_precision_that_is_not_text_is_rejected(precision: object) -> None:
    """Only a string names a precision."""
    with raises_exactly(InvalidDateError, f"{precision!r} {NOT_A_PRECISION}"):
        public_interval(None, precision)


@pytest.mark.parametrize("kind", list(PinKind))
def test_every_pin_kind_is_accepted(kind: PinKind) -> None:
    """Each pin kind, as a `str` or a member."""
    as_of = "2026-11-25" if kind is PinKind.AS_OF else None
    window = _window(None, "2021-10-01")
    expected = True if kind is PinKind.AS_OF else None
    assert closed_value(kind, as_of, window, accession=True) is expected
    assert closed_value(kind.value, as_of, window, accession=True) is expected


@pytest.mark.parametrize("kind", ["snapshot", "AS_OF", "as-of", "", None, 1])
def test_a_pin_kind_outside_the_list_is_rejected(kind: object) -> None:
    """A pin kind comes from a checked pin, so another one is a defect."""
    message = f"{kind!r} is not a pin kind: as_of, release, or rolling"
    with raises_exactly(InternalError, message):
        closed_value(untyped(kind), None, _window(None, "2021-10-01"), accession=True)


CLAIMS = [
    ("exact", ("2019-01-01", "2021-10-01"), True, True),
    ("exact", ("2019-01-01", None), True, False),
    ("exact", (None, "2021-10-01"), False, True),
    ("lower_bound", ("2019-01-01", "2021-10-01"), True, False),
    ("lower_bound", ("2019-01-01", None), True, False),
    ("lower_bound", (None, "2021-10-01"), False, False),
]
"""A bound type, a window, and the two claims that a pass shows for them."""


@pytest.mark.parametrize(("bound", "bounds", "since", "before"), CLAIMS)
def test_every_bound_shows_what_its_row_says(
    bound: str,
    bounds: tuple[str | None, str | None],
    *,
    since: bool,
    before: bool,
) -> None:
    """Each bound type against each kind of window, as a `str` or a member."""
    window = parse_window(*bounds)
    claims = PassClaims(since=since, before=before)
    assert pass_claims(bound, window) == claims
    assert pass_claims(DateBound(bound), window) == claims
    assert pass_shows_public_before(bound, window) is before
    assert pass_shows_public_before(DateBound(bound), window) is before


@pytest.mark.parametrize("bound", ["upper_bound", "Exact", "lower-bound", "", None])
def test_a_bound_outside_the_list_is_rejected(bound: object) -> None:
    """A checked schema description holds only the two bounds."""
    message = f"{bound!r} is not a date bound: exact or lower_bound"
    window = _window(None, "2021-10-01")
    with raises_exactly(InternalError, message):
        pass_claims(untyped(bound), window)
    with raises_exactly(InternalError, message):
        pass_shows_public_before(untyped(bound), window)


@pytest.mark.parametrize("bound", ["exact", "lower_bound"])
def test_the_claims_take_a_window(bound: str) -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected a Window, not tuple"):
        pass_claims(bound, untyped((None, 5)))
    with raises_exactly(InternalError, "expected a Window, not tuple"):
        pass_shows_public_before(bound, untyped((None, 5)))


@pytest.mark.parametrize(
    ("outcome", "counts"),
    [
        (Outcome.PASS, (0, 0)),
        (Outcome.UNDATED, (0, 1)),
        (Outcome.IMPRECISE, (1, 0)),
        (Outcome.OUTSIDE, (0, 0)),
    ],
)
def test_every_outcome_is_counted_as_its_row_says(
    outcome: Outcome, counts: tuple[int, int]
) -> None:
    """Only `undated` and `imprecise` are counted."""
    excluded = count_excluded([outcome])
    assert (excluded.imprecise, excluded.undated) == counts


@pytest.mark.parametrize(
    ("timestamp", "day"),
    [
        (dt.datetime(2021, 9, 29, tzinfo=UTC), "2021-09-29"),
        (dt.datetime(2021, 9, 29, 23, 59, 59, tzinfo=UTC), "2021-09-29"),
        (dt.datetime(2021, 9, 29, 23, 30, tzinfo=_zone(-5)), "2021-09-30"),
        (dt.datetime(2021, 9, 29, 12, tzinfo=_zone(-12)), "2021-09-30"),
        (dt.datetime(2021, 9, 30, 1, tzinfo=_zone(2)), "2021-09-29"),
        (dt.datetime(2021, 9, 30, 9, 59, tzinfo=_zone(14)), "2021-09-29"),
        (dt.datetime(2021, 9, 30, 5, 29, tzinfo=_zone(5, 30)), "2021-09-29"),
        (dt.datetime(2021, 9, 30, 5, 30, tzinfo=_zone(5, 30)), "2021-09-30"),
        (dt.datetime(2020, 3, 1, 0, 30, tzinfo=_zone(1)), "2020-02-29"),
        (dt.datetime(1, 1, 1, tzinfo=UTC), "0001-01-01"),
        (dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC), "9999-12-31"),
        (dt.datetime(9999, 12, 31, 23, tzinfo=_zone(1)), "9999-12-31"),
        (dt.datetime(1, 1, 1, 1, tzinfo=_zone(-5)), "0001-01-01"),
    ],
)
def test_a_timestamp_takes_its_date_in_utc(timestamp: dt.datetime, day: str) -> None:
    """The offset is applied before the date is taken, never a local zone."""
    assert date32_string(utc_day(timestamp)) == day


@pytest.mark.parametrize(
    "timestamp",
    [
        dt.datetime(9999, 12, 31, 23, tzinfo=_zone(-5)),
        dt.datetime(1, 1, 1, 1, tzinfo=_zone(5)),
    ],
)
def test_a_timestamp_whose_utc_date_leaves_the_calendar_is_rejected(
    timestamp: dt.datetime,
) -> None:
    """Its date in UTC is not a date that a lock can hold."""
    message = (
        f"the timestamp {timestamp.isoformat()} falls outside 0001-01-01 to"
        " 9999-12-31 in UTC"
    )
    with raises_exactly(DateOutOfRangeError, message):
        utc_day(timestamp)


class _NoOffset(dt.tzinfo):
    """A time zone that does not know its offset."""

    @override
    def utcoffset(self, _: dt.datetime | None) -> None:
        """Know no offset."""

    @override
    def dst(self, _: dt.datetime | None) -> None:
        """Know no daylight saving time."""

    @override
    def tzname(self, _: dt.datetime | None) -> None:
        """Have no name."""


@pytest.mark.parametrize(
    "timestamp",
    [
        dt.datetime(2021, 9, 29, 12),  # noqa: DTZ001 - a naive timestamp under test
        dt.datetime(2021, 9, 29, 12, tzinfo=_NoOffset()),
    ],
)
def test_a_timestamp_without_a_time_zone_has_no_utc_date(
    timestamp: dt.datetime,
) -> None:
    """Never read as UTC or in a local zone."""
    message = (
        "the timestamp 2021-09-29T12:00:00 has no time zone, so it has no UTC date"
    )
    with raises_exactly(InvalidDateError, message):
        utc_day(timestamp)


@pytest.mark.parametrize("value", [dt.date(2021, 9, 29), 18899, None, b"2021"])
def test_utc_day_takes_only_a_timestamp(value: object) -> None:
    """A date or a day count is already a date, and bytes are not text."""
    message = (
        f"expected a datetime.datetime or RFC 3339 text, not {type(value).__name__}"
    )
    with raises_exactly(InternalError, message):
        utc_day(untyped(value))


TEXT_DAYS = [
    ("2021-09-29T00:00:00Z", "2021-09-29"),
    ("2021-09-29t00:00:00z", "2021-09-29"),
    ("2021-09-29t23:59:59Z", "2021-09-29"),
    ("2021-09-29T23:59:59z", "2021-09-29"),
    ("2021-09-30t19:00:00-05:00", "2021-10-01"),
    ("2021-09-30t04:59:00+05:00", "2021-09-29"),
    ("2021-09-29T23:59:59Z", "2021-09-29"),
    ("2021-09-29T23:59:60Z", "2021-09-29"),
    ("2021-09-29T23:59:59.999999Z", "2021-09-29"),
    ("2021-09-30T18:59:00-05:00", "2021-09-30"),
    ("2021-09-30T19:00:00-05:00", "2021-10-01"),
    ("2021-09-30T04:59:00+05:00", "2021-09-29"),
    ("2021-09-30T05:00:00+05:00", "2021-09-30"),
    ("2021-09-30T05:29:00+05:30", "2021-09-29"),
    ("2021-09-30T05:30:00+05:30", "2021-09-30"),
    ("2021-09-30T00:00:00+00:00", "2021-09-30"),
    ("2021-09-30T00:00:00-00:00", "2021-09-30"),
    ("2021-09-29T23:59:00+23:59", "2021-09-29"),
    ("2021-09-29T23:58:00+23:59", "2021-09-28"),
    ("2021-09-29T00:00:00-23:59", "2021-09-29"),
    ("2021-09-29T00:01:00-23:59", "2021-09-30"),
    ("2020-02-28T23:30:00-01:00", "2020-02-29"),
    ("0001-01-01T00:00:00Z", "0001-01-01"),
    ("0001-01-01T05:00:00+05:00", "0001-01-01"),
    ("9999-12-31T23:59:59Z", "9999-12-31"),
    ("9999-12-31T18:59:00-05:00", "9999-12-31"),
]
"""RFC 3339 text and its date in UTC, at each side of a day's boundary."""


@pytest.mark.parametrize(("text", "day"), TEXT_DAYS)
def test_timestamp_text_takes_its_date_in_utc(text: str, day: str) -> None:
    """The offset moves the instant to UTC, in whole minutes."""
    assert date32_string(utc_day(text)) == day


NOT_RFC_3339 = (
    "is not an RFC 3339 timestamp: YYYY-MM-DDTHH:MM:SS, then Z or an offset"
    " +HH:MM or -HH:MM"
)


@pytest.mark.parametrize(
    ("text", "error", "message"),
    [
        (
            "2021-09-30T23:30:00",
            InvalidDateError,
            (
                "the timestamp '2021-09-30T23:30:00' has no time zone, so it has"
                " no UTC date"
            ),
        ),
        (
            "0000-12-31T23:30:00-01:00",
            InvalidDateError,
            "'0000-12-31' names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            "0000-01-01T00:00:00",
            InvalidDateError,
            "'0000-01-01' names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            "2021-02-29T00:00:00Z",
            InvalidDateError,
            "'2021-02-29' names no day from 0001-01-01 to 9999-12-31",
        ),
        ("2021-09-30T24:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T23:60:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T23:59:61Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00+24:00", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00+05:60", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00-05:60", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30 12:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30 12:00:00z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30 12:00:00+05:00", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30_12:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30S12:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00Y", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30\uff5412:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00\uff5a", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00+0500", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00.Z", InvalidDateError, NOT_RFC_3339),
        ("2021-09-30T12:00:00Z\n", InvalidDateError, NOT_RFC_3339),
        ("\u0662021-09-30T12:00:00Z", InvalidDateError, NOT_RFC_3339),
        ("", InvalidDateError, NOT_RFC_3339),
        (
            "0001-01-01T00:30:00+02:00",
            DateOutOfRangeError,
            (
                "the timestamp '0001-01-01T00:30:00+02:00' falls outside"
                " 0001-01-01 to 9999-12-31 in UTC"
            ),
        ),
        (
            "9999-12-31T23:30:00-02:00",
            DateOutOfRangeError,
            (
                "the timestamp '9999-12-31T23:30:00-02:00' falls outside"
                " 0001-01-01 to 9999-12-31 in UTC"
            ),
        ),
    ],
)
def test_timestamp_text_that_breaks_a_rule_is_rejected(
    text: str, error: type[ProvsnapError], message: str
) -> None:
    """Text that breaks a rule for source timestamps, or that is not RFC 3339.

    No zone, a stated date that is not a date string, or a UTC date outside
    the calendar.
    """
    expected = message if message != NOT_RFC_3339 else f"{text!r} {NOT_RFC_3339}"
    with raises_exactly(error, expected):
        utc_day(text)


INTERVALS = [
    ("2021-09-29", "day", "2021-09-29", "2021-09-30"),
    ("2021-12-31", "day", "2021-12-31", "2022-01-01"),
    ("2020-02-29", "day", "2020-02-29", "2020-03-01"),
    ("0001-01-01", "day", "0001-01-01", "0001-01-02"),
    ("2021-01-01", "month", "2021-01-01", "2021-02-01"),
    ("2020-02-01", "month", "2020-02-01", "2020-03-01"),
    ("2021-02-01", "month", "2021-02-01", "2021-03-01"),
    ("2021-09-01", "month", "2021-09-01", "2021-10-01"),
    ("2021-11-01", "month", "2021-11-01", "2021-12-01"),
    ("2021-12-01", "month", "2021-12-01", "2022-01-01"),
    ("2021-01-01", "year", "2021-01-01", "2022-01-01"),
    ("2020-01-01", "year", "2020-01-01", "2021-01-01"),
    ("0001-01-01", "year", "0001-01-01", "0002-01-01"),
]
"""A public date, its precision, the first day, and the day after the last."""


@pytest.mark.parametrize(("public_on", "precision", "start", "end"), INTERVALS)
def test_a_public_date_stands_for_its_interval(
    public_on: str, precision: str, start: str, end: str
) -> None:
    """The day, its month, or its year, half-open, in each form of a date."""
    expected = Interval(_day(start), _day(end))
    assert public_interval(public_on, precision) == expected
    assert public_interval(dt.date.fromisoformat(public_on), precision) == expected
    assert public_interval(_day(public_on), precision) == expected


@pytest.mark.parametrize(
    ("public_on", "precision", "days"),
    [
        ("2021-09-29", "day", 1),
        ("2020-02-01", "month", 29),
        ("2021-02-01", "month", 28),
        ("2021-04-01", "month", 30),
        ("2021-12-01", "month", 31),
        ("2020-01-01", "year", 366),
        ("2021-01-01", "year", 365),
        ("1900-01-01", "year", 365),
        ("2000-01-01", "year", 366),
    ],
)
def test_an_interval_holds_the_days_of_its_period(
    public_on: str, precision: str, days: int
) -> None:
    """Leap days are counted by the proleptic Gregorian calendar."""
    interval = public_interval(public_on, precision)
    assert interval is not None
    assert interval.end - interval.start == days


@pytest.mark.parametrize(
    ("public_on", "precision"),
    [("9999-12-31", "day"), ("9999-12-01", "month"), ("9999-01-01", "year")],
)
def test_an_interval_may_end_after_the_last_date(
    public_on: str, precision: str
) -> None:
    """The day after 9999-12-31 is one past the last day count."""
    interval = public_interval(public_on, precision)
    assert interval == Interval(_day(public_on), LAST_DAY + 1)


def test_unknown_precision_has_no_interval() -> None:
    """A record with no date stands for no days at all."""
    assert public_interval(None, "unknown") is None
    assert public_interval(None, Precision.UNKNOWN) is None


@pytest.mark.parametrize(
    ("public_on", "precision", "error", "message"),
    [
        (None, "day", InvalidDateError, NULL_RULE),
        (None, "month", InvalidDateError, NULL_RULE),
        (None, "year", InvalidDateError, NULL_RULE),
        ("2021-01-01", "unknown", InvalidDateError, NULL_RULE),
        (
            "2021-09-29",
            "week",
            InvalidDateError,
            f"'week' {NOT_A_PRECISION}",
        ),
        (
            "2021-09-02",
            "month",
            InvalidDateError,
            "a month-precision date is the first of its month, not 2021-09-02",
        ),
        (
            "2021-03-01",
            "year",
            InvalidDateError,
            "a year-precision date is January 1, not 2021-03-01",
        ),
        (
            "2021-01-02",
            "year",
            InvalidDateError,
            "a year-precision date is January 1, not 2021-01-02",
        ),
        (
            "2021-9-29",
            "day",
            InvalidDateError,
            "'2021-9-29' is not a date string of the form YYYY-MM-DD",
        ),
        (
            "2021-02-29",
            "day",
            InvalidDateError,
            "'2021-02-29' names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            dt.datetime(2021, 9, 29, tzinfo=UTC),
            "day",
            InvalidDateError,
            "2021-09-29T00:00:00+00:00 is a date-time where a date is expected",
        ),
        (LAST_DAY + 1, "day", DateOutOfRangeError, OUT_OF_RANGE),
        (FIRST_DAY - 1, "year", DateOutOfRangeError, OUT_OF_RANGE),
        (18899.0, "day", InternalError, f"{NOT_A_DATE_LIKE} float"),
        (True, "day", InternalError, f"{NOT_A_DATE_LIKE} bool"),
        (["2021-09-29"], "day", InternalError, f"{NOT_A_DATE_LIKE} list"),
    ],
)
def test_a_public_date_that_breaks_the_table_is_rejected(
    public_on: object, precision: str, error: type[ProvsnapError], message: str
) -> None:
    """A record that breaks the precision table is `date.invalid`."""
    with raises_exactly(error, message):
        public_interval(public_on, precision)


def test_an_interval_holds_at_least_one_day_of_the_calendar() -> None:
    """Two day counts, the first smaller, and both in the calendar.

    `end` may be the day after 9999-12-31, and no later.
    """
    for start, end in (
        (0, 1),
        (FIRST_DAY, FIRST_DAY + 1),
        (LAST_DAY, LAST_DAY + 1),
        (FIRST_DAY, LAST_DAY + 1),
    ):
        interval = Interval(start, end)
        assert (interval.start, interval.end) == (start, end)
    for start, end in (
        (0, 0),
        (1, 0),
        (True, 2),
        (0, 1.0),
        (None, 1),
        (FIRST_DAY - 1, FIRST_DAY + 1),
        (LAST_DAY, LAST_DAY + 2),
        (LAST_DAY + 1, LAST_DAY + 2),
    ):
        message = (
            "an interval is two day counts, the first smaller, from 0001-01-01 up"
            f" to the day after 9999-12-31: not {start!r}, {end!r}"
        )
        with raises_exactly(InternalError, message):
            Interval(untyped(start), untyped(end))


@pytest.mark.parametrize(
    ("since", "before"),
    [
        ("2019-01-01", None),
        (None, "2021-10-01"),
        ("2019-01-01", "2021-10-01"),
        ("2021-09-30", "2021-10-01"),
        ("0001-01-01", "9999-12-31"),
    ],
)
def test_a_window_takes_either_bound_or_both(
    since: str | None, before: str | None
) -> None:
    """Each bound, alone or with the other, in each form of a date."""
    window = parse_window(since, before)
    assert window.since == (None if since is None else _day(since))
    assert window.before == (None if before is None else _day(before))
    as_dates = [
        None if b is None else dt.date.fromisoformat(b) for b in (since, before)
    ]
    as_days = [None if b is None else _day(b) for b in (since, before)]
    assert parse_window(*as_dates) == window
    assert parse_window(*as_days) == window
    assert Window(window.since, window.before) == window


@pytest.mark.parametrize(
    ("since", "before", "error", "message"),
    [
        (None, None, InvalidWindowError, NO_BOUND),
        (
            "2021-10-01",
            "2021-10-01",
            InvalidWindowError,
            "a window's since, 2021-10-01, must be earlier than its before, 2021-10-01",
        ),
        (
            "2021-10-02",
            "2021-10-01",
            InvalidWindowError,
            "a window's since, 2021-10-02, must be earlier than its before, 2021-10-01",
        ),
        (
            "2021-13-01",
            None,
            InvalidDateError,
            "'2021-13-01' names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            None,
            "2021-10-01T00:00:00Z",
            InvalidDateError,
            "'2021-10-01T00:00:00Z' is not a date string of the form YYYY-MM-DD",
        ),
        (
            None,
            dt.datetime(2021, 10, 1, tzinfo=UTC),
            InvalidDateError,
            "2021-10-01T00:00:00+00:00 is a date-time where a date is expected",
        ),
        (LAST_DAY + 1, None, DateOutOfRangeError, OUT_OF_RANGE),
        (None, FIRST_DAY - 1, DateOutOfRangeError, OUT_OF_RANGE),
        (None, 1.5, InternalError, f"{NOT_A_DATE_LIKE} float"),
        (False, None, InternalError, f"{NOT_A_DATE_LIKE} bool"),
    ],
)
def test_an_invalid_window_is_rejected(
    since: object, before: object, error: type[ProvsnapError], message: str
) -> None:
    """No bound, an empty window, or a bound that is not a date."""
    with raises_exactly(error, message):
        parse_window(untyped(since), untyped(before))


@pytest.mark.parametrize(
    ("since", "before", "error", "message"),
    [
        (None, None, InvalidWindowError, NO_BOUND),
        (
            5,
            5,
            InvalidWindowError,
            "a window's since, 1970-01-06, must be earlier than its before, 1970-01-06",
        ),
        (
            dt.date(2021, 1, 1),
            None,
            InternalError,
            "expected a day count or None as a window bound, not date",
        ),
        (
            None,
            True,
            InternalError,
            "expected a day count or None as a window bound, not bool",
        ),
        (
            None,
            "2021-10-01",
            InternalError,
            "expected a day count or None as a window bound, not str",
        ),
        (LAST_DAY + 1, None, DateOutOfRangeError, OUT_OF_RANGE),
        (None, FIRST_DAY - 1, DateOutOfRangeError, OUT_OF_RANGE),
    ],
)
def test_a_window_checks_itself(
    since: object, before: object, error: type[ProvsnapError], message: str
) -> None:
    """A window built from day counts holds the same rules."""
    with raises_exactly(error, message):
        Window(untyped(since), untyped(before))


def test_the_types_are_frozen_values() -> None:
    """Equal values are equal and hash alike, and nothing can be changed."""
    window = parse_window("2019-01-01", None)
    assert window == Window(_day("2019-01-01"), None)
    assert hash(window) == hash(Window(_day("2019-01-01"), None))
    for value, member in (
        (window, "since"),
        (Interval(0, 1), "end"),
        (Excluded(imprecise=0, undated=0), "undated"),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(untyped(value), member, 2)


OUTCOMES = [
    # Day precision: the bounds themselves.
    ("2019-01-01", "day", "2019-01-01", "2021-10-01", Outcome.PASS),
    ("2021-09-30", "day", "2019-01-01", "2021-10-01", Outcome.PASS),
    ("2021-10-01", "day", "2019-01-01", "2021-10-01", Outcome.OUTSIDE),
    ("2018-12-31", "day", "2019-01-01", "2021-10-01", Outcome.OUTSIDE),
    ("2020-05-05", "day", None, "2021-10-01", Outcome.PASS),
    ("2020-05-05", "day", "2019-01-01", None, Outcome.PASS),
    ("2018-05-05", "day", "2019-01-01", None, Outcome.OUTSIDE),
    ("2022-05-05", "day", None, "2021-10-01", Outcome.OUTSIDE),
    ("9999-12-31", "day", "2019-01-01", None, Outcome.PASS),
    ("0001-01-01", "day", None, "0001-01-02", Outcome.PASS),
    # Month precision.
    ("2021-09-01", "month", "2019-01-01", "2021-10-01", Outcome.PASS),
    ("2021-10-01", "month", "2019-01-01", "2021-10-01", Outcome.OUTSIDE),
    ("2021-09-01", "month", None, "2021-09-30", Outcome.IMPRECISE),
    ("2020-12-01", "month", "2020-12-15", None, Outcome.IMPRECISE),
    ("2020-12-01", "month", "2020-12-31", None, Outcome.IMPRECISE),
    ("2018-12-01", "month", "2019-01-01", None, Outcome.OUTSIDE),
    ("2019-01-01", "month", "2019-01-01", None, Outcome.PASS),
    # Year precision.
    ("2021-01-01", "year", None, "2021-10-01", Outcome.IMPRECISE),
    ("2021-01-01", "year", None, "2022-01-01", Outcome.PASS),
    ("2021-01-01", "year", "2021-10-01", None, Outcome.IMPRECISE),
    ("2021-01-01", "year", "2021-01-01", "2022-01-01", Outcome.PASS),
    ("2021-01-01", "year", "2021-03-01", "2021-06-01", Outcome.IMPRECISE),
    ("2021-01-01", "year", "2020-06-01", "2021-01-02", Outcome.IMPRECISE),
    ("2015-01-01", "year", "2019-01-01", "2021-10-01", Outcome.OUTSIDE),
    ("2018-01-01", "year", "2019-01-01", None, Outcome.OUTSIDE),
    ("2022-01-01", "year", None, "2022-01-01", Outcome.OUTSIDE),
    ("2022-01-01", "year", "2019-01-01", "2022-01-01", Outcome.OUTSIDE),
    ("9999-01-01", "year", None, "9999-12-31", Outcome.IMPRECISE),
    ("9999-12-31", "day", None, "9999-12-31", Outcome.OUTSIDE),
    ("9999-12-01", "month", "9999-12-01", None, Outcome.PASS),
    ("9999-01-01", "year", "9999-01-01", None, Outcome.PASS),
    # No date.
    (None, "unknown", "2019-01-01", None, Outcome.UNDATED),
    (None, "unknown", None, "2021-10-01", Outcome.UNDATED),
]
"""A public date, its precision, a window, and their outcome."""


@pytest.mark.parametrize(
    ("public_on", "precision", "since", "before", "outcome"), OUTCOMES
)
def test_an_interval_passes_only_if_it_fits(
    public_on: str | None,
    precision: str,
    since: str | None,
    before: str | None,
    outcome: Outcome,
) -> None:
    """`since` is inclusive and `before` exclusive, for the whole interval."""
    interval = public_interval(public_on, precision)
    assert window_outcome(interval, parse_window(since, before)) is outcome


def test_window_outcome_takes_an_interval_and_a_window() -> None:
    """Anything else is a defect in the caller, even beside a null interval."""
    window = _window("2019-01-01", None)
    with raises_exactly(InternalError, "expected a Window, not tuple"):
        window_outcome(None, untyped((None, 5)))
    with raises_exactly(InternalError, "expected an Interval or None, not tuple"):
        window_outcome(untyped((0, 1)), window)


@pytest.mark.parametrize(
    ("outcomes", "imprecise", "undated"),
    [
        ([], 0, 0),
        ([Outcome.PASS, Outcome.OUTSIDE, Outcome.PASS], 0, 0),
        (
            [
                Outcome.IMPRECISE,
                Outcome.UNDATED,
                Outcome.PASS,
                Outcome.IMPRECISE,
                Outcome.OUTSIDE,
                Outcome.UNDATED,
                Outcome.UNDATED,
            ],
            2,
            3,
        ),
    ],
)
def test_the_excluded_counts_tally_two_outcomes(
    outcomes: list[Outcome], imprecise: int, undated: int
) -> None:
    """`outside` is counted in neither count, `pass` is selected."""
    expected = Excluded(imprecise=imprecise, undated=undated)
    assert count_excluded(outcomes) == expected
    assert count_excluded(iter(outcomes)) == expected


def test_count_excluded_takes_outcomes() -> None:
    """A string is not an outcome, even one that spells an outcome."""
    with raises_exactly(InternalError, "expected an Outcome, not str"):
        count_excluded([Outcome.PASS, untyped("imprecise")])


def _counted(outcomes: list[Outcome], seen: list[Outcome]) -> Iterator[Outcome]:
    for outcome in outcomes:
        seen.append(outcome)
        yield outcome


def test_count_excluded_reads_each_outcome_once() -> None:
    """The work is linear in the number of candidates."""
    outcomes = [Outcome.IMPRECISE, Outcome.UNDATED, Outcome.PASS] * 10_000
    seen: list[Outcome] = []
    assert count_excluded(_counted(outcomes, seen)) == Excluded(
        imprecise=10_000, undated=10_000
    )
    assert len(seen) == len(outcomes)


@pytest.mark.parametrize(
    ("imprecise", "undated", "wrong"),
    [
        (-1, 0, "-1"),
        (0, -1, "-1"),
        (True, 0, "True"),
        (0, 1.0, "1.0"),
        (None, 0, "None"),
    ],
)
def test_the_excluded_counts_are_counts(
    imprecise: object, undated: object, wrong: str
) -> None:
    """Each count is an `int` of at least 0."""
    message = f"an excluded count is an int of at least 0, not {wrong}"
    with raises_exactly(InternalError, message):
        Excluded(imprecise=untyped(imprecise), undated=untyped(undated))


AS_OF = "2026-11-25"

CLOSED = [
    ("as_of", AS_OF, (None, "2021-10-01"), True, True),
    ("as_of", AS_OF, (None, "2026-11-25"), True, True),
    ("as_of", AS_OF, (None, "2026-11-26"), True, True),
    ("as_of", AS_OF, (None, "2026-11-27"), True, False),
    ("as_of", AS_OF, ("2019-01-01", "2026-11-26"), True, True),
    ("as_of", AS_OF, ("2019-01-01", None), True, False),
    ("as_of", AS_OF, ("2027-01-01", None), True, False),
    ("as_of", AS_OF, ("2027-01-01", "2027-02-01"), True, False),
    ("as_of", AS_OF, (None, "2021-10-01"), False, None),
    ("as_of", AS_OF, (None, "2026-11-27"), False, None),
    ("as_of", "9999-12-31", (None, "9999-12-31"), True, True),
    ("as_of", "0001-01-01", (None, "0001-01-02"), True, True),
    ("as_of", "0001-01-01", (None, "0001-01-03"), True, False),
    ("release", None, (None, "2021-10-01"), True, None),
    ("release", None, (None, "2021-10-01"), False, None),
    ("release", None, ("2019-01-01", None), True, None),
    ("rolling", None, (None, "2021-10-01"), True, None),
    ("rolling", None, ("2019-01-01", None), False, None),
]
"""A pin, a window, `accession`, and the `closed` that they give."""


@pytest.mark.parametrize(("kind", "as_of", "bounds", "accession", "closed"), CLOSED)
def test_closed_follows_the_pin_and_the_upper_bound(
    kind: str,
    as_of: str | None,
    bounds: tuple[str | None, str | None],
    *,
    accession: bool,
    closed: bool | None,
) -> None:
    """True only when `before` is on or before the day after `as_of`."""
    window = parse_window(*bounds)
    assert closed_value(kind, as_of, window, accession=accession) is closed
    if as_of is not None:
        for form in (dt.date.fromisoformat(as_of), _day(as_of)):
            assert closed_value(kind, form, window, accession=accession) is closed


@pytest.mark.parametrize(
    ("kind", "as_of", "before", "accepted"),
    [
        ("as_of", AS_OF, "2021-10-01", {None, True}),
        ("as_of", AS_OF, "2026-11-27", {None, False}),
        ("as_of", AS_OF, None, {None, False}),
        ("release", None, "2021-10-01", {None}),
        ("release", None, None, {None}),
        ("rolling", None, "2021-10-01", {None}),
    ],
)
def test_a_reader_accepts_null_or_the_rule(
    kind: str, as_of: str | None, before: str | None, accepted: set[bool | None]
) -> None:
    """A bare lock does not show `accession`, so null is always accepted."""
    window = parse_window(None if before is not None else "2019-01-01", before)
    for closed in (None, True, False):
        allowed = accepts_closed(kind, as_of, window, closed=closed)
        assert allowed is (closed in accepted)


@pytest.mark.parametrize(
    ("kind", "as_of", "message"),
    [
        (
            "as_of",
            None,
            "as_of is a date exactly when the pin kind is as_of, not for as_of",
        ),
        (
            "release",
            AS_OF,
            "as_of is a date exactly when the pin kind is as_of, not for release",
        ),
        (
            "rolling",
            AS_OF,
            "as_of is a date exactly when the pin kind is as_of, not for rolling",
        ),
    ],
)
def test_as_of_is_a_date_exactly_for_an_as_of_pin(
    kind: str, as_of: str | None, message: str
) -> None:
    """The caller checks the pin first, so a mismatch is a defect."""
    window = _window(None, "2021-10-01")
    for accession in (True, False):
        with raises_exactly(InternalError, message):
            closed_value(kind, as_of, window, accession=accession)
    with raises_exactly(InternalError, message):
        accepts_closed(kind, as_of, window, closed=None)


@pytest.mark.parametrize("accession", [True, False])
@pytest.mark.parametrize(
    ("as_of", "error", "message"),
    [
        (
            "2026-11-31",
            InvalidDateError,
            "'2026-11-31' names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            dt.datetime(2026, 11, 25, tzinfo=UTC),
            InvalidDateError,
            "2026-11-25T00:00:00+00:00 is a date-time where a date is expected",
        ),
        (LAST_DAY + 1, DateOutOfRangeError, OUT_OF_RANGE),
        (b"2026-11-25", InternalError, f"{NOT_A_DATE_LIKE} bytes"),
    ],
)
def test_as_of_is_checked_whatever_the_accession(
    as_of: object, error: type[ProvsnapError], message: str, *, accession: bool
) -> None:
    """A malformed `as_of` is rejected even when `closed` will be null."""
    window = _window(None, "2021-10-01")
    with raises_exactly(error, message):
        closed_value("as_of", untyped(as_of), window, accession=accession)


def test_the_closed_rule_takes_a_window_and_a_boolean_accession() -> None:
    """Anything else is a defect in the caller."""
    window = _window(None, "2021-10-01")
    with raises_exactly(InternalError, "expected a Window, not tuple"):
        closed_value("as_of", AS_OF, untyped((None, 5)), accession=True)
    with raises_exactly(InternalError, "expected a bool as accession, not int"):
        closed_value("as_of", AS_OF, window, accession=untyped(1))
    with raises_exactly(InternalError, "expected a bool as accession, not NoneType"):
        closed_value("release", None, window, accession=untyped(None))
    for closed, kind in ((1, "int"), ("true", "str")):
        message = f"expected a bool or None as closed, not {kind}"
        with raises_exactly(InternalError, message):
            accepts_closed("as_of", AS_OF, window, closed=untyped(closed))
    message = "'snapshot' is not a pin kind: as_of, release, or rolling"
    with raises_exactly(InternalError, message):
        accepts_closed(untyped("snapshot"), None, window, closed=None)

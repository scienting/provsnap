# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Public dates, their precision intervals, and date windows.

Implements "Date Semantics" in the lock specification (`docs/spec/lock-v1.md`):
UTC dates, the half-open interval that a date and its precision stand for, and
half-open windows with the four outcomes of an interval against one. It also
gives a window's `closed` flag and what a lower-bound date can show, and counts
a window's `excluded` units, as "The Window" in the lock specification defines
them. ADR 0025, Date Windows and Record Dates, gives the reasons.

Every day is a `date32` day count, as in `provsnap._core.values`: days from
1970-01-01, which is day 0. Day counts compare exactly, and an interval that
reaches 9999-12-31 still has an end, one past `values.LAST_DAY`. A function
that takes a date takes it in any of three forms, a `DateLike`:

- A date string, `YYYY-MM-DD`, as a lock writes it.
- A `datetime.date`, as a TOML local date or a pyarrow `date32` gives it.
- A `date32` day count.

A `datetime.datetime` is a date-time, never a date, and is rejected with
`date.invalid`. A source timestamp becomes a date only through `utc_day`,
which takes it as a `datetime.datetime` or as RFC 3339 text.

A typical use, the selection of one record by a window:

>>> window = parse_window("2019-01-01", "2021-10-01")
>>> window_outcome(public_interval("2021-01-01", "year"), window)
<Outcome.IMPRECISE: 'imprecise'>
"""

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from provsnap._core.canonical import misuse
from provsnap._core.errors import (
    DateOutOfRangeError,
    InternalError,
    InvalidDateError,
    InvalidWindowError,
)
from provsnap._core.values import (
    FIRST_DAY,
    LAST_DAY,
    date32_days,
    date32_string,
    date_of,
    parse_date_string,
)

type DateLike = str | dt.date | int
"""A date: a date string, a `datetime.date`, or a `date32` day count."""

WINDOW_ROLE = "date.public"
"""The role of the date that a window tests, the only one in lock version 1."""

_DECEMBER = 12

_TIMESTAMP = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"[Tt](?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2})"
    r"(?:\.[0-9]+)?"
    r"(?P<zone>[Zz]|(?P<sign>[+-])"
    r"(?P<offset_hour>[0-9]{2}):(?P<offset_minute>[0-9]{2}))?",
    re.ASCII,
)
_LAST_HOUR = 23
_LAST_MINUTE = 59
_LAST_SECOND = 60  # A leap second, which RFC 3339 allows.
_MINUTES_PER_HOUR = 60
_MINUTES_PER_DAY = 1440


class Precision(StrEnum):
    """The precision of a public date, `_public_precision`."""

    DAY = "day"
    """The date is the day itself."""

    MONTH = "month"
    """The date is the first day of its month and stands for the month."""

    YEAR = "year"
    """The date is January 1 of its year and stands for the year."""

    UNKNOWN = "unknown"
    """There is no date, and no interval."""


class Outcome(StrEnum):
    """The outcome of an interval against a window."""

    PASS = "pass"  # noqa: S105 - an outcome of a window, not a password
    """Every day of the interval is in the window. Selected."""

    UNDATED = "undated"
    """There is no interval. Not selected; counted in `excluded.undated`."""

    IMPRECISE = "imprecise"
    """Some day is in the window and some is not. Not selected; counted in
    `excluded.imprecise`."""

    OUTSIDE = "outside"
    """No day of the interval is in the window. Not selected; not counted."""


class PinKind(StrEnum):
    """What fixes the state of a source."""

    AS_OF = "as_of"
    """The recipe states a date, which resolves to a release."""

    RELEASE = "release"
    """The recipe names a release."""

    ROLLING = "rolling"
    """The source has no releases, and the recipe states neither."""


class DateBound(StrEnum):
    """What a date field's value says about the true date.

    The bound is a member of the date field in the schema description, so it
    is covered by `schema_sha256`.
    """

    EXACT = "exact"
    """The true date lies in the interval of the recorded date."""

    LOWER_BOUND = "lower_bound"
    """The record was public no earlier than the recorded date, and perhaps
    later, as for PubChem's Create Date."""


@dataclass(frozen=True, slots=True)
class Interval:
    """A half-open range of days: `start` up to, and not including, `end`.

    An interval holds at least one day, and its days lie from 0001-01-01 to
    9999-12-31. Build the interval of a public date with `public_interval`.

    Attributes:
        start: The first day, as a `date32` day count.
        end: The day after the last day, as a `date32` day count. For an
            interval that ends with 9999-12-31, it is one past
            `values.LAST_DAY`, which no date string can name.
    """

    start: int
    end: int

    def __post_init__(self) -> None:
        """Check that the interval holds at least one day of the calendar.

        Raises:
            InternalError: If a bound is not an `int`, `start` is not
                earlier than `end`, `start` is before 0001-01-01, or
                `end` is after the day after 9999-12-31.
        """
        _check_interval(self.start, self.end)


@dataclass(frozen=True, slots=True)
class Window:
    """A date window: `since` up to, and not including, `before`.

    An absent bound leaves its side unbounded. At least one bound is present,
    and when both are, `since` is earlier than `before`. Build a window from
    dates with `parse_window`.

    Attributes:
        since: The inclusive lower bound as a `date32` day count, or `None`.
        before: The exclusive upper bound as a `date32` day count, or `None`.
    """

    since: int | None
    before: int | None

    def __post_init__(self) -> None:
        """Check the window.

        Raises:
            InternalError: If a bound is neither an `int` nor `None`.
            DateOutOfRangeError: If a bound lies outside 0001-01-01 to
                9999-12-31.
            InvalidWindowError: If the window has no bound, or `since` is
                not earlier than `before`.
        """
        _check_window(self.since, self.before)


@dataclass(frozen=True, slots=True)
class PassClaims:
    """What a pass through a window shows about a record's first public day.

    What a pass shows depends on the bound type of the date. Compute the
    claims with `pass_claims`.

    Attributes:
        since: Whether a pass shows that the record was first public on or
            after the window's `since`.
        before: Whether a pass shows that the record was first public before
            the window's `before`.
    """

    since: bool
    before: bool


@dataclass(frozen=True, slots=True)
class Excluded:
    """The two counts of a window's `excluded` object.

    A selection window counts its candidate selection units, and a
    derivation by a window counts the records of its input record set. Count
    them with `count_excluded`.

    Attributes:
        imprecise: The candidates whose interval overlaps the window without
            fitting inside it.
        undated: The candidates with no public date.
    """

    imprecise: int
    undated: int

    def __post_init__(self) -> None:
        """Check the counts.

        Raises:
            InternalError: If a count is not an `int` of at least 0.
        """
        _check_count(self.imprecise)
        _check_count(self.undated)


def utc_day(timestamp: dt.datetime | str) -> int:
    """Return the UTC date of a source timestamp.

    The timestamp is converted to UTC before its date is taken, so
    `2021-09-29T23:30:00-05:00` falls on 2021-09-30. A timestamp names an
    instant only when it carries a time zone, so one without a zone has no
    UTC date: it is never read as UTC or in a local zone.
    Where a source documents the zone of a field whose values carry none, the
    adapter attaches that zone before it calls this function.

    The date that a timestamp states, before any conversion, is a real day
    from 0001-01-01 to 9999-12-31. A `datetime.datetime` always states one.
    Text can state another, such as a day of the year 0000, and is then
    rejected even when its UTC date is in the calendar.

    Args:
        timestamp: A `datetime.datetime`, with the time zone that the
            source's timestamp carries; or RFC 3339 text,
            `YYYY-MM-DDTHH:MM:SS`, with optional fractional seconds, then
            `Z` or an offset `+HH:MM` or `-HH:MM`. `T` and `Z` may
            be in either letter case, matched as the ASCII letters
            themselves with no case mapping; a space in place of `T` is not
            that form. A leap second, `60`, is allowed.

    Returns:
        The day count of its date in UTC.

    Raises:
        InvalidDateError: If `timestamp` has no time zone, or a time zone
            that gives it no UTC offset. It is also raised if its text is not
            of that form, such as one with a space in place of `T`, or states
            a day that is not a real day from 0001-01-01 to 9999-12-31.
        DateOutOfRangeError: If its date in UTC lies outside 0001-01-01 to
            9999-12-31, even when its local date lies inside.
        InternalError: If `timestamp` is neither a `datetime.datetime`
            nor a `str`.

    Examples:
        >>> date32_string(utc_day(dt.datetime(2021, 9, 29, 22, tzinfo=dt.UTC)))
        '2021-09-29'
        >>> date32_string(utc_day("2021-09-30T23:30:00-05:00"))
        '2021-10-01'
    """
    if type(timestamp) is str:
        return _utc_day_of_text(timestamp)
    if type(timestamp) is not dt.datetime:
        raise misuse(timestamp, "a datetime.datetime or RFC 3339 text")
    offset = timestamp.utcoffset()
    if offset is None:
        msg = (
            f"the timestamp {timestamp.isoformat()} has no time zone, so it has"
            " no UTC date"
        )
        raise InvalidDateError(msg)
    try:
        # Aware arithmetic shifts the wall time and keeps the zone, so the
        # wall time less the offset is the time in UTC. Nothing here consults
        # a time zone database or the local zone.
        utc = timestamp - offset
    except OverflowError as error:
        msg = (
            f"the timestamp {timestamp.isoformat()} falls outside 0001-01-01 to"
            " 9999-12-31 in UTC"
        )
        raise DateOutOfRangeError(msg) from error
    return date32_days(utc.date())


def _utc_day_of_text(text: str) -> int:
    # The UTC date is counted in whole minutes from the stated date, so no
    # instant outside the calendar is ever built, and a leap second stays in
    # the minute that it ends.
    match = _TIMESTAMP.fullmatch(text)
    if match is None:
        raise _not_rfc_3339(text)
    hour = int(match["hour"])
    minute = int(match["minute"])
    if (
        hour > _LAST_HOUR
        or minute > _LAST_MINUTE
        or int(match["second"]) > _LAST_SECOND
    ):
        raise _not_rfc_3339(text)
    stated = parse_date_string(match["date"])
    zone = match["zone"]
    if zone is None:
        msg = f"the timestamp {text!r} has no time zone, so it has no UTC date"
        raise InvalidDateError(msg)
    minutes = hour * _MINUTES_PER_HOUR + minute
    if match["sign"] is not None:
        # The zone is an offset, so its hours and minutes are present.
        offset_hour = int(match["offset_hour"])
        offset_minute = int(match["offset_minute"])
        if offset_hour > _LAST_HOUR or offset_minute > _LAST_MINUTE:
            raise _not_rfc_3339(text)
        offset = offset_hour * _MINUTES_PER_HOUR + offset_minute
        # Local time is UTC plus the offset, so UTC is local time less it.
        minutes += offset if match["sign"] == "-" else -offset
    day = stated + minutes // _MINUTES_PER_DAY
    if not FIRST_DAY <= day <= LAST_DAY:
        msg = f"the timestamp {text!r} falls outside 0001-01-01 to 9999-12-31 in UTC"
        raise DateOutOfRangeError(msg)
    return day


def _not_rfc_3339(text: str) -> InvalidDateError:
    msg = (
        f"{text!r} is not an RFC 3339 timestamp: YYYY-MM-DDTHH:MM:SS, then Z or"
        " an offset +HH:MM or -HH:MM"
    )
    return InvalidDateError(msg)


def public_interval(public_on: object, precision: object) -> Interval | None:
    """Check a public date against its precision, and return its interval.

    `_public_on` is null exactly when the precision is `unknown`; a
    month-precision date is the first of its month, and a year-precision date
    is January 1.

    Args:
        public_on: `_public_on`: a `DateLike`, or `None`.
        precision: `_public_precision`: `day`, `month`, `year`, or
            `unknown`, as a `str` or a `Precision`.

    Returns:
        The half-open interval of days that the date stands for: the day, its
        month, or its year. `None` for the precision `unknown`.

    Raises:
        InvalidDateError: If the precision is not one of the four, or if
            `public_on` is null and the precision is not `unknown`, or the
            reverse. It is also raised if the date does not start its month or
            year at those precisions, or if `public_on` is a malformed or
            impossible date string, or a date-time.
        DateOutOfRangeError: If a day count lies outside 0001-01-01 to
            9999-12-31.
        InternalError: If `public_on` is not a `DateLike` or `None`.

    Examples:
        >>> interval = public_interval("2020-02-01", "month")
        >>> date32_string(interval.start), date32_string(interval.end)
        ('2020-02-01', '2020-03-01')
    """
    kind = _precision(precision)
    if (public_on is None) != (kind is Precision.UNKNOWN):
        msg = "_public_on is null exactly when _public_precision is unknown"
        raise InvalidDateError(msg)
    if public_on is None:
        return None
    start = _day(public_on)
    day = date_of(start)
    if kind is Precision.MONTH and day.day != 1:
        msg = f"a month-precision date is the first of its month, not {day}"
        raise InvalidDateError(msg)
    if kind is Precision.YEAR and (day.month, day.day) != (1, 1):
        msg = f"a year-precision date is January 1, not {day}"
        raise InvalidDateError(msg)
    return Interval(start, _interval_end(day, kind))


def _interval_end(day: dt.date, precision: Precision) -> int:
    # The day after the last day of the interval that starts on day.
    if precision is Precision.DAY:
        return date32_days(day) + 1
    if precision is Precision.MONTH and day.month < _DECEMBER:
        return date32_days(day.replace(month=day.month + 1))
    # A year, or a December, ends on December 31. The day after it is counted
    # from it, because the day after 9999-12-31 is not a `datetime.date`.
    return date32_days(day.replace(month=_DECEMBER, day=31)) + 1


def _precision(value: object) -> Precision:
    precision = _member(Precision, value)
    if precision is None:
        msg = f"{value!r} is not a precision: day, month, year, or unknown"
        raise InvalidDateError(msg)
    return precision


def parse_window(since: DateLike | None, before: DateLike | None) -> Window:
    """Build a window from its two bounds.

    Args:
        since: The inclusive lower bound, a `DateLike`, or `None` for no
            lower bound.
        before: The exclusive upper bound, a `DateLike`, or `None` for no
            upper bound.

    Returns:
        The window.

    Raises:
        InvalidDateError: If a bound is a malformed or impossible date
            string, or a date-time.
        DateOutOfRangeError: If a day count lies outside 0001-01-01 to
            9999-12-31.
        InvalidWindowError: If both bounds are `None`, or `since` is not
            earlier than `before`.
        InternalError: If a bound is not a `DateLike` or `None`.

    Examples:
        >>> window = parse_window(None, "2021-10-01")
        >>> window.since, date32_string(window.before)
        (None, '2021-10-01')
    """
    return Window(
        None if since is None else _day(since),
        None if before is None else _day(before),
    )


def window_outcome(interval: Interval | None, window: Window) -> Outcome:
    """Return the outcome of an interval against a window.

    The whole interval must fit for a pass. A window is evaluated in the same
    way whatever the bound of the date, and a selection window tests a
    selection unit's date exactly as a derivation window tests a record's own
    date.

    Args:
        interval: The interval of a public date, from `public_interval`, or
            `None` for a record or unit with no date.
        window: The window.

    Returns:
        `pass`, `undated`, `imprecise`, or `outside`. A `day`
        interval is never `imprecise`.

    Raises:
        InternalError: If `interval` is not an `Interval` or `None`, or
            `window` is not a `Window`.
    """
    if type(window) is not Window:
        raise misuse(window, "a Window")
    if interval is None:
        return Outcome.UNDATED
    if type(interval) is not Interval:
        raise misuse(interval, "an Interval or None")
    starts_inside = window.since is None or window.since <= interval.start
    ends_inside = window.before is None or interval.end <= window.before
    if starts_inside and ends_inside:
        return Outcome.PASS
    # The interval holds at least one day, so it shares a day with the window
    # exactly when each starts before the other ends.
    if (window.since is None or window.since < interval.end) and (
        window.before is None or interval.start < window.before
    ):
        return Outcome.IMPRECISE
    return Outcome.OUTSIDE


def count_excluded(outcomes: Iterable[Outcome]) -> Excluded:
    """Count the candidates that a window excludes.

    The candidates are the units that the selection would hold without the
    window, or for a derivation by a window the records of the input record
    set. The counts do not depend on their order, and for a source
    with several queries the outcomes of all its queries are counted
    together. A candidate whose interval lies wholly outside the window is
    counted in neither count.

    Args:
        outcomes: The outcome of each candidate, from `window_outcome`.

    Returns:
        The number of `imprecise` and of `undated` outcomes.

    Raises:
        InternalError: If an element is not an `Outcome`.
    """
    imprecise = 0
    undated = 0
    for outcome in outcomes:
        if type(outcome) is not Outcome:
            raise misuse(outcome, "an Outcome")
        if outcome is Outcome.IMPRECISE:
            imprecise += 1
        elif outcome is Outcome.UNDATED:
            undated += 1
    return Excluded(imprecise=imprecise, undated=undated)


def _check_interval(start: int, end: int) -> None:
    if (
        type(start) is not int
        or type(end) is not int
        or not FIRST_DAY <= start < end <= LAST_DAY + 1
    ):
        msg = (
            "an interval is two day counts, the first smaller, from 0001-01-01 up"
            f" to the day after 9999-12-31: not {start!r}, {end!r}"
        )
        raise InternalError(msg)


def _check_window(since: int | None, before: int | None) -> None:
    for bound in (since, before):
        if bound is not None:
            if type(bound) is not int:
                raise misuse(bound, "a day count or None as a window bound")
            date32_days(bound)
    if since is None and before is None:
        msg = "a window needs at least one bound: since, before, or both"
        raise InvalidWindowError(msg)
    if since is not None and before is not None and since >= before:
        msg = (
            f"a window's since, {date32_string(since)}, must be earlier than"
            f" its before, {date32_string(before)}"
        )
        raise InvalidWindowError(msg)


def _check_count(count: int) -> None:
    if type(count) is not int or count < 0:
        msg = f"an excluded count is an int of at least 0, not {count!r}"
        raise InternalError(msg)


def closed_value(
    pin_kind: str, as_of: DateLike | None, window: Window, *, accession: bool
) -> bool | None:
    """Return a window's `closed` flag, as a writer sets it.

    `closed` is a boolean only for an `as_of` pin whose selection units are
    dated by an accession date, and then true exactly when `before` is on or
    before the day after `as_of`: `as_of` is inclusive, so the window can
    then gain no member. In every other case it is `None`. `since` plays no
    part.

    Args:
        pin_kind: The pin's `kind`: `as_of`, `release`, or `rolling`,
            as a `str` or a `PinKind`.
        as_of: The pin's `as_of`, a `DateLike`, for an `as_of` pin;
            `None` for the other two kinds.
        window: The selection window.
        accession: Whether the source declares `accession: true` on the
            `_public_on` of the record set that holds one record per
            selection unit.

    Returns:
        `True`, `False`, or `None`.

    Raises:
        InternalError: If the pin kind is not one of the three, `as_of` is
            `None` for an `as_of` pin or a date for another, `window`
            is not a `Window`, or `accession` is not a `bool`.
        InvalidDateError: If `as_of` is a malformed or impossible date
            string, or a date-time.
        DateOutOfRangeError: If `as_of` is a day count outside 0001-01-01
            to 9999-12-31.

    Examples:
        >>> window = parse_window(None, "2026-11-26")
        >>> closed_value("as_of", "2026-11-25", window, accession=True)
        True
        >>> closed_value("release", None, window, accession=True) is None
        True
    """
    kind = _member(PinKind, pin_kind)
    if kind is None:
        msg = f"{pin_kind!r} is not a pin kind: as_of, release, or rolling"
        raise InternalError(msg)
    if type(window) is not Window:
        raise misuse(window, "a Window")
    if type(accession) is not bool:
        raise misuse(accession, "a bool as accession")
    if (as_of is None) != (kind is not PinKind.AS_OF):
        msg = f"as_of is a date exactly when the pin kind is as_of, not for {kind}"
        raise InternalError(msg)
    if as_of is None:
        return None
    as_of_day = _day(as_of)
    if not accession:
        return None
    return window.before is not None and window.before <= as_of_day + 1


def accepts_closed(
    pin_kind: str, as_of: DateLike | None, window: Window, *, closed: bool | None
) -> bool:
    """Tell whether a reader accepts a window's `closed` flag.

    A bare lock does not show the `accession` flag, so for an `as_of` pin a
    reader accepts `None` or the value that `closed_value` gives for an
    accession date, and rejects the opposite boolean. For any other pin it
    accepts only `None`.

    Args:
        pin_kind: The pin's `kind`, as `closed_value` takes it.
        as_of: The pin's `as_of`, as `closed_value` takes it.
        window: The selection window.
        closed: The window's `closed` member.

    Returns:
        Whether `closed` is allowed.

    Raises:
        InternalError: If `closed` is neither a `bool` nor `None`, or
            for the reasons `closed_value` gives.
        InvalidDateError: As `closed_value` raises it.
        DateOutOfRangeError: As `closed_value` raises it.
    """
    if closed is not None and type(closed) is not bool:
        raise misuse(closed, "a bool or None as closed")
    expected = closed_value(pin_kind, as_of, window, accession=True)
    return closed is None or closed is expected


def pass_claims(bound: str, window: Window) -> PassClaims:
    """Return what a pass through a window shows.

    A window is evaluated on the recorded date in the same way for both
    bounds, but a pass shows different things for each:

    - `since`: for both bound types, a pass shows that the record was first
      public on or after `since`. For a `lower_bound` date the true day is
      no earlier than the recorded one, which is no earlier than `since`.
    - `before`: for an `exact` date, a pass shows that the record was
      first public before `before`. For a `lower_bound` date it shows
      nothing, because the true day may be on or after `before`.

    A bound that the window does not state supports no claim, for either
    bound type. A report that states a temporal claim names the bound type of
    the date it used.

    Args:
        bound: The `bound` of the date field: `exact` or
            `lower_bound`, as a `str` or a `DateBound`.
        window: The window that the record passed.

    Returns:
        The two claims.

    Raises:
        InternalError: If `bound` is not one of the two, which a checked
            schema description never holds, or `window` is not a `Window`.

    Examples:
        >>> pass_claims("lower_bound", parse_window("2019-01-01", "2021-10-01"))
        PassClaims(since=True, before=False)
    """
    kind = _member(DateBound, bound)
    if kind is None:
        msg = f"{bound!r} is not a date bound: exact or lower_bound"
        raise InternalError(msg)
    if type(window) is not Window:
        raise misuse(window, "a Window")
    return PassClaims(
        since=window.since is not None,
        before=kind is DateBound.EXACT and window.before is not None,
    )


def pass_shows_public_before(bound: str, window: Window) -> bool:
    """Tell whether a pass shows that a record was public before `before`.

    This is the `before` claim of `pass_claims`. It holds for an `exact`
    date and a window that states `before`, and for nothing else.

    Args:
        bound: The `bound` of the date field, as `pass_claims` takes it.
        window: The window that the record passed.

    Returns:
        `True` for `exact` when the window has a `before`; otherwise
        `False`.

    Raises:
        InternalError: For the reasons that `pass_claims` gives.
    """
    return pass_claims(bound, window).before


def _day(value: object) -> int:
    # A `DateLike` as its day count. A `datetime.datetime` is a date as well, so
    # it is refused first.
    if type(value) is str:
        return parse_date_string(value)
    if isinstance(value, dt.datetime):
        msg = f"{value.isoformat()} is a date-time where a date is expected"
        raise InvalidDateError(msg)
    if type(value) is not int and type(value) is not dt.date:
        raise misuse(value, "a date string, a datetime.date, or a day count")
    return date32_days(value)


def _member[E: StrEnum](enumeration: type[E], value: object) -> E | None:
    # Matching is exact, so "Day" is not the precision day.
    if isinstance(value, str):
        for member in enumeration:
            if member == value:
                return member
    return None

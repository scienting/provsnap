# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on dates, windows, and their outcomes.

Covers "UTC", "Precision and Intervals", and "Windows" in the lock specification
(`docs/spec/lock-v1.md`): the UTC date of a source timestamp, a public date's
precision interval up to the end of the calendar, and windows and the outcome of
an interval against one. It also covers "The Window", "The Derivation Record",
"`closed`", and "Lower-Bound Dates" in the lock specification. They cover the
`excluded` counts and the records that a window keeps, `closed` as a writer sets
it and as a reader accepts it, and what a pass shows. Window bounds are drawn
next to the ends of the interval they test, where the outcomes change.
"""

import datetime as dt

from hypothesis import event, given
from hypothesis import strategies as st
from property.differential import ACCEPTED, DAYS, agree, date_of, date_string, day_of

from oracle.lockv1 import check_window, closed, interval, outcome, pass_shows, rederive
from oracle.lockv1 import utc_day as oracle_utc_day
from provsnap._core.dates import (
    Outcome,
    accepts_closed,
    closed_value,
    count_excluded,
    parse_window,
    pass_claims,
    public_interval,
    utc_day,
    window_outcome,
)
from provsnap._core.values import FIRST_DAY, LAST_DAY, date32_string

DATE_INVALID = "date.invalid"
INVALID_WINDOW = "date.invalid_window"
PRECISIONS = ("day", "month", "year", "unknown")

EDGE_DAYS = st.sampled_from(
    tuple(
        day_of(dt.date.fromisoformat(text))
        for text in (
            "0001-01-01",
            "0001-12-31",
            "1900-02-28",
            "1900-03-01",
            "2000-02-29",
            "2021-09-30",
            "2021-10-01",
            "2024-02-29",
            "9999-01-01",
            "9999-12-01",
            "9999-12-31",
        )
    )
)
CALENDAR_DAYS = DAYS | EDGE_DAYS
"""Days of the calendar, with the ends of months, of leap years, and of the
calendar itself."""

BAD_DATES = (
    "2021-02-30",
    "2021-9-29",
    "2021-09-29T00:00:00Z",
    "0000-01-01",
    "10000-01-01",
    "",
    "2021-13-01",
)


def first_day(day: int, precision: str) -> int:
    """Find the day that `_public_on` holds at a precision.

    Args:
        day: Any day of the interval.
        precision: `day`, `month`, or `year`.

    Returns:
        The first day of the day, month, or year.
    """
    date = date_of(day)
    if precision == "month":
        date = date.replace(day=1)
    elif precision == "year":
        date = date.replace(month=1, day=1)
    return day_of(date)


@st.composite
def public_dates(draw: st.DrawFn) -> tuple[str | None, str]:
    """Draw a valid `_public_on` and `_public_precision`.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The date string, or `None` for the precision `unknown`, and the
        precision.
    """
    precision = draw(st.sampled_from(PRECISIONS))
    if precision == "unknown":
        return None, precision
    return date_string(first_day(draw(CALENDAR_DAYS), precision)), precision


@st.composite
def faulty_public_dates(draw: st.DrawFn) -> tuple[object, object]:
    """Draw a `_public_on` and `_public_precision` that disagree.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The date, and the precision.
    """
    day = draw(CALENDAR_DAYS)
    choices: list[tuple[object, object]] = [
        (
            date_string(day),
            draw(st.sampled_from(("Day", "days", "", "unknown ", "week", None))),
        ),
        (None, draw(st.sampled_from(("day", "month", "year")))),
        (date_string(day), "unknown"),
        (
            draw(st.sampled_from(BAD_DATES)),
            draw(st.sampled_from(("day", "month", "year"))),
        ),
    ]
    if date_of(day).day != 1:
        choices.append((date_string(day), "month"))
    if date_of(day).timetuple().tm_yday != 1:
        choices.append((date_string(day), "year"))
    return draw(st.sampled_from(choices))


def product_interval(public_on: object, precision: object) -> tuple[int, int] | None:
    """Find a public date's interval through provsnap.

    Args:
        public_on: `_public_on`.
        precision: `_public_precision`.

    Returns:
        The first day and the day after the last, or `None`.
    """
    found = public_interval(public_on, precision)
    return None if found is None else (found.start, found.end)


@given(
    st.one_of(
        public_dates().map(lambda case: (*case, ACCEPTED)),
        faulty_public_dates().map(lambda case: (*case, DATE_INVALID)),
    )
)
def test_intervals_agree(case: tuple[object, object, str]) -> None:
    """Both give a public date one interval of days, or reject it."""
    public_on, precision, code = case
    agree(
        lambda: product_interval(public_on, precision),
        lambda: interval(public_on, precision),
        code,
    )


def near(draw: st.DrawFn, span: tuple[int, int]) -> int:
    """Draw a day next to one end of an interval.

    Args:
        draw: Hypothesis's draw function.
        span: The interval's first day and the day after its last.

    Returns:
        A day of the calendar within two days of either end, or anywhere.
    """
    base = draw(st.sampled_from(span)) + draw(st.integers(-2, 2))
    return min(LAST_DAY, max(FIRST_DAY, draw(st.just(base) | DAYS)))


@st.composite
def windows(draw: st.DrawFn, span: tuple[int, int]) -> tuple[str | None, str | None]:
    """Draw a valid window whose bounds lie next to an interval's ends.

    Args:
        draw: Hypothesis's draw function.
        span: The interval.

    Returns:
        `since` and `before` as date strings, at least one of them, with
        `since` earlier than `before`.
    """
    since = near(draw, span) if draw(st.booleans()) else None
    before = near(draw, span) if draw(st.booleans()) else None
    if since is None and before is None:
        since = span[0]
    if since is not None and before is not None and since >= before:
        since, before = before, since
        if since == before:
            since = None
    return (None if since is None else date_string(since)), (
        None if before is None else date_string(before)
    )


@st.composite
def faulty_windows(draw: st.DrawFn) -> tuple[str | None, str | None, str]:
    """Draw a window with one fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        `since`, `before`, and the condition that the fault gives.
    """
    day = draw(DAYS)
    other = draw(st.integers(FIRST_DAY, day))
    choices: list[tuple[str | None, str | None, str]] = [
        (None, None, INVALID_WINDOW),
        (date_string(day), date_string(other), INVALID_WINDOW),
        (draw(st.sampled_from(BAD_DATES)), None, DATE_INVALID),
        (None, draw(st.sampled_from(BAD_DATES)), DATE_INVALID),
    ]
    return draw(st.sampled_from(choices))


def _as_window(window: tuple[str | None, str | None]) -> tuple[int | None, int | None]:
    found = parse_window(*window)
    return found.since, found.before


@given(
    st.one_of(
        public_dates()
        .flatmap(lambda date: windows(_span(*date)))
        .map(lambda w: (*w, ACCEPTED)),
        faulty_windows(),
    )
)
def test_windows_agree(case: tuple[str | None, str | None, str]) -> None:
    """Both read a window's bounds alike, or reject the window alike."""
    since, before, code = case
    agree(
        lambda: _as_window((since, before)), lambda: check_window(since, before), code
    )


def _span(public_on: str | None, precision: str) -> tuple[int, int]:
    # An interval to draw window bounds next to; any day for an undated one.
    found = product_interval(public_on, precision)
    return found or (day_of(dt.date(2021, 10, 1)), day_of(dt.date(2021, 10, 2)))


@st.composite
def dated_windows(draw: st.DrawFn) -> tuple[str | None, str, str | None, str | None]:
    """Draw a public date and a window next to its interval.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        `_public_on`, `_public_precision`, `since`, and `before`.
    """
    public_on, precision = draw(public_dates())
    since, before = draw(windows(_span(public_on, precision)))
    return public_on, precision, since, before


@given(dated_windows())
def test_outcomes_agree(case: tuple[str | None, str, str | None, str | None]) -> None:
    """Both give an interval and a window one of the four outcomes."""
    public_on, precision, since, before = case
    found = agree(
        lambda: (
            window_outcome(
                public_interval(public_on, precision), parse_window(since, before)
            ).value
        ),
        lambda: outcome(interval(public_on, precision), since, before),
        ACCEPTED,
    )
    event(f"outcome {found.value}")


@given(st.data(), st.lists(public_dates(), max_size=12))
def test_window_derivations_agree(
    data: st.DataObject, dates: list[tuple[str | None, str]]
) -> None:
    """Both keep the same records and count the same exclusions."""
    rows = [
        {"_public_on": public_on, "_public_precision": precision}
        for public_on, precision in dates
    ]
    since, before = data.draw(windows(_span(*dates[0]) if dates else (0, 1)))

    def derive() -> tuple[list[dict[str, str | None]], dict[str, int]]:
        window = parse_window(since, before)
        outcomes = [
            window_outcome(
                public_interval(row["_public_on"], row["_public_precision"]), window
            )
            for row in rows
        ]
        kept = [
            row
            for row, found in zip(rows, outcomes, strict=True)
            if found is Outcome.PASS
        ]
        excluded = count_excluded(outcomes)
        return kept, {"imprecise": excluded.imprecise, "undated": excluded.undated}

    transform = {
        "id": "provsnap.window",
        "version": 1,
        "params": {"role": "date.public", "since": since, "before": before},
    }
    agree(derive, lambda: rederive(transform, rows), ACCEPTED)


@st.composite
def pins_and_windows(draw: st.DrawFn) -> tuple[str, str | None, str | None, str | None]:
    """Draw a pin and a window whose `before` lies next to the pin's `as_of`.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The pin's kind, its `as_of` (only for `as_of`), and the window's
        `since` and `before`.
    """
    kind = draw(st.sampled_from(("as_of", "as_of", "release", "rolling")))
    day = draw(CALENDAR_DAYS)
    as_of = date_string(day) if kind == "as_of" else None
    since, before = draw(windows((day, min(day + 1, LAST_DAY))))
    return kind, as_of, since, before


@given(pins_and_windows(), st.booleans())
def test_closed_values_agree(
    case: tuple[str, str | None, str | None, str | None],
    accession: bool,  # noqa: FBT001 - a drawn flag
) -> None:
    """Both set `closed` alike from the pin, `before`, and accession."""
    kind, as_of, since, before = case
    agree(
        lambda: closed_value(
            kind, as_of, parse_window(since, before), accession=accession
        ),
        lambda: closed(kind, as_of, accession=accession, before=before),
        ACCEPTED,
    )


@given(pins_and_windows(), st.sampled_from((None, True, False)))
def test_closed_flags_are_accepted_alike(
    case: tuple[str, str | None, str | None, str | None],
    flag: bool | None,  # noqa: FBT001 - a drawn flag
) -> None:
    """A reader accepts only null or the boolean that `before` and `as_of` give.

    The verifier states this rule inside its lock reader, so its side here is
    the rule written over its `closed`, with `accession` taken as true.
    """
    kind, as_of, since, before = case
    agree(
        lambda: accepts_closed(kind, as_of, parse_window(since, before), closed=flag),
        lambda: (
            flag is None or flag == closed(kind, as_of, accession=True, before=before)
        ),
        ACCEPTED,
    )


@given(st.sampled_from(("exact", "lower_bound")), dated_windows())
def test_pass_claims_agree(
    bound: str, case: tuple[str | None, str, str | None, str | None]
) -> None:
    """Both say what a pass shows for each bound type."""
    _, _, since, before = case

    def claims() -> dict[str, bool]:
        found = pass_claims(bound, parse_window(since, before))
        return {"since": found.since, "before": found.before}

    agree(claims, lambda: pass_shows(bound, since, before), ACCEPTED)


@st.composite
def timestamps(draw: st.DrawFn) -> tuple[str, str]:
    """Draw a source timestamp in RFC 3339 form, perhaps malformed.

    `T` and `Z` may be in either letter case, as RFC 3339 section 5.6
    allows, and a space in place of `T`, which RFC 3339 lets an application
    choose, is `date.invalid`.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The timestamp, and its outcome: `ACCEPTED`, `date.invalid` for a
        malformed timestamp or one with no time zone, or
        `canonical.date_out_of_range` for a UTC date outside the calendar.
    """
    malformed = False
    edge = draw(st.integers(0, 9))
    if edge == 0:
        # An instant just outside the calendar in UTC, though its local date
        # is inside.
        early = draw(st.booleans())
        timestamp = (
            f"0001-01-01T00:30:00+0{draw(st.integers(1, 9))}:00"
            if early
            else f"9999-12-31T23:30:00-0{draw(st.integers(1, 9))}:00"
        )
        return timestamp, "canonical.date_out_of_range"
    if edge > 1:
        day = draw(CALENDAR_DAYS)
        date = date_string(day)
    else:
        day, date, malformed = (
            0,
            draw(
                st.sampled_from(
                    ("0000-12-31", "2021-02-30", "2021-1-01", "10000-01-01")
                )
            ),
            True,
        )
    hour, minute, second = (
        draw(st.integers(0, 25)),
        draw(st.integers(0, 61)),
        draw(st.integers(0, 61)),
    )
    malformed |= hour > 23 or minute > 59 or second > 60
    fraction = draw(st.sampled_from(("", ".5", ".000001", ".123456789")))
    zone = draw(
        st.sampled_from(("Z", "offset", "offset", "none", "bad offset", "bad form"))
    )
    offset = 0
    if zone == "Z":
        text = draw(st.sampled_from("Zz"))
    elif zone == "offset":
        sign, zone_hour, zone_minute = (
            draw(st.sampled_from("+-")),
            draw(st.integers(0, 23)),
            draw(st.integers(0, 59)),
        )
        offset = (zone_hour * 60 + zone_minute) * (1 if sign == "+" else -1)
        text = f"{sign}{zone_hour:02d}:{zone_minute:02d}"
    elif zone == "bad offset":
        text, malformed = (
            draw(st.sampled_from(("+24:00", "-05:60", "+0500", "+5:00", "UTC", "+05"))),
            True,
        )
    elif zone == "bad form":
        text, malformed = "Z", True
        fraction = draw(st.sampled_from((",5", ".", "")))
        if not fraction:
            second = -1
    else:
        text = ""
    clock = f"{hour:02d}:{minute:02d}" + ("" if second < 0 else f":{second:02d}")
    separator = draw(st.sampled_from(("T", "T", "t", " ")))
    malformed |= separator == " "
    timestamp = f"{date}{separator}{clock}{fraction}{text}"
    if malformed or zone == "none":
        return timestamp, DATE_INVALID
    utc = day + (hour * 60 + minute - offset) // (24 * 60)
    return (
        timestamp,
        ACCEPTED if FIRST_DAY <= utc <= LAST_DAY else "canonical.date_out_of_range",
    )


@given(timestamps())
def test_utc_days_agree(case: tuple[str, str]) -> None:
    """Both give a source timestamp one UTC date, or reject it alike."""
    timestamp, code = case
    agree(
        lambda: date32_string(utc_day(timestamp)),
        lambda: oracle_utc_day(timestamp),
        code,
    )

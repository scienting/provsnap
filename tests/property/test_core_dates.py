# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of precision intervals, windows, and `closed`.

Covers "Date Semantics" and "The Window" in the lock specification
(`docs/spec/lock-v1.md`), the latter for its `excluded` counts, and ADR 0025.
"""

import datetime as dt
from random import Random

from exact_errors import raises_exactly
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.dates import (
    DateBound,
    Excluded,
    Interval,
    Outcome,
    Window,
    accepts_closed,
    closed_value,
    count_excluded,
    pass_claims,
    pass_shows_public_before,
    public_interval,
    utc_day,
    window_outcome,
)
from provsnap._core.errors import DateOutOfRangeError, InvalidDateError
from provsnap._core.values import FIRST_DAY, LAST_DAY, date32_string, date_of

DAYS = st.integers(FIRST_DAY, LAST_DAY)


def _aligned(day: int, precision: str) -> int:
    # The first day of the day's month or year, as a public date must be.
    date = date_of(day)
    if precision == "month":
        date = date.replace(day=1)
    elif precision == "year":
        date = date.replace(month=1, day=1)
    return date.toordinal() - dt.date(1970, 1, 1).toordinal()


DATED = st.tuples(DAYS, st.sampled_from(["day", "month", "year"])).map(
    lambda pair: (_aligned(*pair), pair[1])
)
"""A public date with a precision other than `unknown`."""

PUBLIC_DATES = DATED | st.just((None, "unknown"))
"""A public date and its precision, as a record holds them."""


@st.composite
def windows(draw: st.DrawFn) -> Window:
    """Draw a window with one bound or both."""
    since, before = sorted(draw(st.lists(DAYS, min_size=2, max_size=2, unique=True)))
    kept = draw(st.sampled_from(["both", "since", "before"]))
    return Window(
        since if kept != "before" else None, before if kept != "since" else None
    )


def _days_inside(interval: Interval, window: Window) -> int:
    # How many days of the interval lie in the window, counted from the two
    # ranges' overlap: a reference that does not use the outcome's rules.
    low = interval.start if window.since is None else max(interval.start, window.since)
    high = interval.end if window.before is None else min(interval.end, window.before)
    return max(0, high - low)


ZONES = st.integers(-1439, 1439).map(
    lambda minutes: dt.timezone(dt.timedelta(minutes=minutes))
)
"""Every whole-minute offset that RFC 3339 can write."""


@given(
    st.datetimes(timezones=ZONES),
    st.sampled_from("Tt"),
    st.sampled_from(["+00:00", "-00:00", "Z", "z"]),
)
def test_timestamp_text_and_its_datetime_agree(
    timestamp: dt.datetime, separator: str, utc: str
) -> None:
    """The text and the datetime of one instant give one UTC date.

    `T` and `Z` may be in either letter case, and UTC has four spellings.
    """
    text = timestamp.isoformat()
    text = text[:10] + separator + text[11:]
    if text.endswith("+00:00"):
        text = text.removesuffix("+00:00") + utc
    try:
        expected: object = utc_day(timestamp)
    except DateOutOfRangeError:
        expected = DateOutOfRangeError
    try:
        actual: object = utc_day(text)
    except DateOutOfRangeError:
        actual = DateOutOfRangeError
    assert actual == expected


@given(
    st.integers(1, 12),
    st.integers(1, 28),
    st.integers(0, 1439),
    st.none() | st.integers(-1439, 1439),
)
def test_timestamp_text_in_the_year_0000_is_malformed(
    month: int, day: int, minute: int, offset: int | None
) -> None:
    """The date that a timestamp states is checked before any conversion."""
    zone = ""
    if offset is not None:
        sign = "-" if offset < 0 else "+"
        zone = f"{sign}{abs(offset) // 60:02}:{abs(offset) % 60:02}"
    text = f"0000-{month:02}-{day:02}T{minute // 60:02}:{minute % 60:02}:00{zone}"
    with raises_exactly(
        InvalidDateError,
        f"'0000-{month:02}-{day:02}' names no day from 0001-01-01 to 9999-12-31",
    ):
        utc_day(text)


@given(PUBLIC_DATES, windows())
def test_the_outcome_counts_the_days_inside(
    public_date: tuple[int | None, str], window: Window
) -> None:
    """An outcome is all days inside, some, or none; or no interval at all."""
    interval = public_interval(*public_date)
    outcome = window_outcome(interval, window)
    if interval is None:
        assert outcome is Outcome.UNDATED
        return
    inside = _days_inside(interval, window)
    length = interval.end - interval.start
    if inside == length:
        assert outcome is Outcome.PASS
    elif inside == 0:
        assert outcome is Outcome.OUTSIDE
    else:
        assert outcome is Outcome.IMPRECISE


@given(
    public_date=PUBLIC_DATES,
    days=st.lists(DAYS, min_size=1, max_size=3, unique=True),
    open_below=st.booleans(),
    open_above=st.booleans(),
)
def test_windows_that_meet_at_a_bound_never_share_a_record(
    *,
    public_date: tuple[int | None, str],
    days: list[int],
    open_below: bool,
    open_above: bool,
) -> None:
    """A record that passes one side of a split is outside the other."""
    days.sort()
    split = days[len(days) // 2]
    low = None if open_below or days[0] == split else days[0]
    high = None if open_above or days[-1] == split else days[-1]
    interval = public_interval(*public_date)
    outcomes = [
        window_outcome(interval, Window(low, split)),
        window_outcome(interval, Window(split, high)),
    ]
    assert outcomes.count(Outcome.PASS) <= 1
    if Outcome.PASS in outcomes:
        assert Outcome.OUTSIDE in outcomes
    if interval is not None and interval.start < split < interval.end:
        assert Outcome.PASS not in outcomes


@given(st.integers(1, 9999), st.data())
def test_a_year_never_passes_a_window_that_ends_or_starts_inside_it(
    year: int, data: st.DataObject
) -> None:
    """A year-precision record straddles any bound inside its year."""
    interval = public_interval(dt.date(year, 1, 1), "year")
    assert interval is not None
    bound = data.draw(st.integers(interval.start + 1, interval.end - 1))
    assert window_outcome(interval, Window(None, bound)) is Outcome.IMPRECISE
    assert window_outcome(interval, Window(bound, None)) is Outcome.IMPRECISE
    since = data.draw(st.none() | st.integers(FIRST_DAY, bound - 1))
    assert window_outcome(interval, Window(since, bound)) is not Outcome.PASS


@given(DAYS, windows())
def test_a_day_is_never_imprecise(day: int, window: Window) -> None:
    """A day lies wholly inside a window or wholly outside it."""
    outcome = window_outcome(public_interval(day, "day"), window)
    assert outcome in {Outcome.PASS, Outcome.OUTSIDE}


@given(DATED, windows(), st.data())
def test_a_pass_survives_a_wider_window(
    public_date: tuple[int, str], window: Window, data: st.DataObject
) -> None:
    """Moving `since` earlier or `before` later never loses a record."""
    interval = public_interval(*public_date)
    if window_outcome(interval, window) is not Outcome.PASS:
        return
    since = window.since
    if since is not None:
        since = data.draw(st.none() | st.integers(FIRST_DAY, since))
    before = window.before
    if before is not None:
        before = data.draw(st.none() | st.integers(before, LAST_DAY))
    if since is None and before is None:
        since = FIRST_DAY
    assert window_outcome(interval, Window(since, before)) is Outcome.PASS


@given(
    st.lists(PUBLIC_DATES, max_size=20),
    windows(),
    st.integers(0, 20),
    st.randoms(use_true_random=False),
)
def test_the_excluded_counts_ignore_order_and_add_over_queries(
    public_dates: list[tuple[int | None, str]],
    window: Window,
    cut: int,
    random: Random,
) -> None:
    """Counts depend on the set of candidates, and sum over a source's queries."""
    outcomes = [window_outcome(public_interval(*pair), window) for pair in public_dates]
    whole = count_excluded(outcomes)
    shuffled = list(outcomes)
    random.shuffle(shuffled)
    assert count_excluded(shuffled) == whole
    first, second = count_excluded(outcomes[:cut]), count_excluded(outcomes[cut:])
    assert whole == Excluded(
        imprecise=first.imprecise + second.imprecise,
        undated=first.undated + second.undated,
    )
    assert whole.undated == sum(day is None for day, _ in public_dates)


@given(st.lists(DAYS, max_size=20), windows())
def test_dates_of_day_precision_exclude_nothing(
    days: list[int], window: Window
) -> None:
    """Both `excluded` counts are 0 for day dates that are never null."""
    outcomes = [window_outcome(public_interval(day, "day"), window) for day in days]
    assert count_excluded(outcomes) == Excluded(imprecise=0, undated=0)


@given(DAYS)
def test_an_interval_starts_on_its_date_and_nests_in_coarser_ones(day: int) -> None:
    """A day lies in its month, and its month in its year, in every form."""
    date = date_of(day)
    by_day = public_interval(day, "day")
    by_month = public_interval(date.replace(day=1), "month")
    by_year = public_interval(date32_string(_aligned(day, "year")), "year")
    assert by_day == public_interval(date, "day")
    assert by_day == public_interval(date32_string(day), "day")
    assert by_day is not None
    assert by_month is not None
    assert by_year is not None
    assert by_day.start == day
    assert by_year.start <= by_month.start <= by_day.start
    assert by_day.end <= by_month.end <= by_year.end


@given(windows(), st.sampled_from(list(DateBound)))
def test_a_claim_needs_its_bound_and_before_needs_an_exact_date(
    window: Window, bound: DateBound
) -> None:
    """A bound that the window does not state supports no claim."""
    claims = pass_claims(bound, window)
    assert claims.since is (window.since is not None)
    assert claims.before is (bound is DateBound.EXACT and window.before is not None)
    assert pass_shows_public_before(bound, window) is claims.before


@given(DAYS, windows(), st.sampled_from(["as_of", "release", "rolling"]))
def test_closed_means_the_window_ends_by_as_of(
    as_of_day: int, window: Window, kind: str
) -> None:
    """`closed` is true exactly when no day of the window is after `as_of`.

    That holds for an `as_of` pin with accession dates; every other pin, or
    a date that is not an accession date, gives null.
    """
    as_of = as_of_day if kind == "as_of" else None
    for accession in (True, False):
        value = closed_value(kind, as_of, window, accession=accession)
        if kind != "as_of" or not accession:
            assert value is None
            continue
        ends_by_as_of = window.before is not None and window.before - 1 <= as_of_day
        assert value is ends_by_as_of
        # The rule reads no lower bound.
        if window.before is not None:
            without_since = Window(None, window.before)
            assert closed_value(kind, as_of, without_since, accession=True) is value
        # A reader accepts what a writer writes, whatever the accession.
        assert accepts_closed(kind, as_of, window, closed=value)
        assert not accepts_closed(kind, as_of, window, closed=not value)

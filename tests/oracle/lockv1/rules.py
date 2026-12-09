# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The rules that decide rather than digest.

This module implements "The Verdict" and "Date Semantics" in the lock
specification (`docs/spec/lock-v1.md`), and the window outcomes that
"The Derivation Record" in the lock specification also uses. ADR 0030 records
the reasons for the verdict, and ADR 0025 those for dates and windows.
"""

import calendar
import re
from collections.abc import Iterable, Mapping
from itertools import combinations

from .canonical import FIRST_DAY, LAST_DAY, format_date, parse_date
from .errors import fail
from .licenses import check_registry_license_ids, is_reserved_license
from .records import check_precision

END_OF_CALENDAR = "10000-01-01"
"""How the day after 9999-12-31 is shown as the end of an interval."""

_SOURCE_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]+)?"
    r"(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))?"
)
_LAST_HOUR, _LAST_MINUTE, _LAST_SECOND = 23, 59, 60

BLOCKING = frozenset(
    {
        "unverified",
        "redistribution_forbidden",
        "redistribution_unknown",
        "share_alike_unknown",
        "share_alike_conflict",
        "share_alike_with_non_commercial",
    }
)
"""The blocking reason codes of the verdict."""

OBLIGATIONS = frozenset(
    {
        "commercial_use_forbidden",
        "commercial_use_unknown",
        "share_alike_required",
        "attribution_required",
        "attribution_unknown",
    }
)
"""The obligation reason codes of the verdict."""


type Facts = Mapping[str, str]
"""A license's four facts in the registry: redistribution, commercial_use,
share_alike, and attribution."""


def verdict(
    license_ids: Iterable[str],
    registry: Mapping[str, Facts | None],
    compatible: Iterable[Iterable[str]],
) -> dict[str, object]:
    """Decide the verdict over a set of license IDs.

    Each reason code holds as the table of "The Verdict" in the lock
    specification says.

    Args:
        license_ids: The license IDs across all record sets of a lock.
        registry: Each license's facts; `None` or no entry when the registry
            does not hold it.
        compatible: The share-alike pairs that the registry declares compatible.

    Returns:
        The `licensing.verdict` object.

    Raises:
        LockV1Error: `registry.invalid` for a registry that holds two license IDs
            that differ only in letter case.
    """
    check_registry_license_ids(i for i, facts in registry.items() if facts is not None)
    ids = set(license_ids)
    verified: dict[str, Facts] = {}
    for license_id in ids:
        # A reserved ID is unverified in any letter case, whatever facts the
        # registry gives it; any other ID is looked up by its bytes.
        facts = registry.get(license_id)
        if not is_reserved_license(license_id) and facts is not None:
            verified[license_id] = facts
    pairs = {frozenset(pair) for pair in compatible}

    def holds(fact: str, state: str) -> list[str]:
        """List the verified licenses with a fact in a state."""
        return sorted(i for i, facts in verified.items() if facts[fact] == state)

    share_alike, non_commercial = (
        holds("share_alike", "required"),
        holds("commercial_use", "forbidden"),
    )
    codes = {
        f"{fact}_{state}"
        for fact, state in (
            ("redistribution", "forbidden"),
            ("redistribution", "unknown"),
            ("share_alike", "unknown"),
            ("commercial_use", "forbidden"),
            ("commercial_use", "unknown"),
            ("share_alike", "required"),
            ("attribution", "required"),
            ("attribution", "unknown"),
        )
        if holds(fact, state)
    }
    if len(verified) < len(ids):
        codes.add("unverified")
    if any(frozenset(pair) not in pairs for pair in combinations(share_alike, 2)):
        codes.add("share_alike_conflict")
    if any(a != b for a in share_alike for b in non_commercial):
        codes.add("share_alike_with_non_commercial")
    return summarize(sorted(codes))


def summarize(reason_codes: list[str]) -> dict[str, object]:
    """Derive the verdict object from its reason codes.

    Each of the three summary members follows from the codes alone, which is
    what lets a reader check them without the registry.

    Args:
        reason_codes: The codes that hold, sorted.

    Returns:
        The verdict object.
    """
    codes = set(reason_codes)
    if codes & BLOCKING:
        outcome = "blocked"
    else:
        outcome = "ok-with-obligations" if codes & OBLIGATIONS else "ok"
    return {
        "verdict": outcome,
        "commercial_use": _summary(codes, "commercial_use", "forbidden", "allowed"),
        "share_alike": _summary(codes, "share_alike", "required", "not_required"),
        "reason_codes": reason_codes,
    }


def _summary(codes: set[str], fact: str, bad: str, good: str) -> str:
    """Derive `commercial_use` or `share_alike` from the reason codes."""
    if f"{fact}_{bad}" in codes:
        return bad
    return "unknown" if {"unverified", f"{fact}_unknown"} & codes else good


def check_window(
    since: str | None, before: str | None
) -> tuple[int | None, int | None]:
    """Check a window's bounds.

    Args:
        since: The inclusive lower bound, or `None`.
        before: The exclusive upper bound, or `None`.

    Returns:
        The bounds as `date32` day counts.

    Raises:
        LockV1Error: `date.invalid` for a bound that is not a date string, and
            `date.invalid_window` for a window with no bound or with `since` not
            earlier than `before`.
    """
    if since is None and before is None:
        fail("date.invalid_window", "a window needs at least one bound")
    lower = None if since is None else parse_date(since)
    upper = None if before is None else parse_date(before)
    if lower is not None and upper is not None and lower >= upper:
        fail("date.invalid_window", "since must be earlier than before")
    return lower, upper


def interval(public_on: object, precision: object) -> tuple[int, int] | None:
    """Find the half-open interval of days of a public date.

    Args:
        public_on: The date string, or `None`.
        precision: `day`, `month`, `year`, or `unknown`.

    Returns:
        The first day and the day after the last, or `None` for `unknown`.

    Raises:
        LockV1Error: `date.invalid` for an unknown precision, or a date that disagrees
            with it.
    """
    check_precision(public_on, precision)
    if public_on is None:
        return None
    text = str(public_on)
    first, year, month = parse_date(text), int(text[:4]), int(text[5:7])
    if precision == "day":
        length = 1
    elif precision == "month":
        length = calendar.monthrange(year, month)[1]
    else:
        length = 366 if calendar.isleap(year) else 365
    return first, first + length


def outcome(span: tuple[int, int] | None, since: str | None, before: str | None) -> str:
    """Decide how a date interval meets a window.

    Args:
        span: The interval from `interval`, or `None`.
        since: The window's inclusive lower bound, or `None`.
        before: The window's exclusive upper bound, or `None`.

    Returns:
        `pass`, `undated`, `imprecise`, or `outside`.

    Raises:
        LockV1Error: The codes of `check_window`.
    """
    lower, upper = check_window(since, before)
    if span is None:
        return "undated"
    first, end = span
    low = first if lower is None else lower
    high = end if upper is None else upper
    if low <= first and end <= high:
        return "pass"
    if end <= low or high <= first:
        return "outside"
    return "imprecise"


def interval_object(span: tuple[int, int] | None) -> list[str] | None:
    """Write an interval in the vectors' result shape.

    Args:
        span: The interval, or `None`.

    Returns:
        The first day and the day after the last, as date strings, except that
        the day after 9999-12-31 is written `10000-01-01`, which is not a date
        string.

    Raises:
        LockV1Error: `canonical.date_out_of_range` for an interval outside the
            calendar.
    """
    if span is None:
        return None
    first, end = span
    if not FIRST_DAY <= first < end <= LAST_DAY + 1:
        fail("canonical.date_out_of_range", f"the interval {first} to {end}")
    return [format_date(first), END_OF_CALENDAR if end > LAST_DAY else format_date(end)]


def closed(
    kind: str, as_of: str | None, *, accession: bool, before: str | None
) -> bool | None:
    """Decide whether a selection window can gain members.

    Args:
        kind: The pin's kind.
        as_of: The pin's `as_of` date, or `None`.
        accession: Whether the units' public date is an accession date.
        before: The window's upper bound, or `None`.

    Returns:
        `None` unless the pin is `as_of` and the date an accession date;
        otherwise whether `before` is on or before the day after `as_of`.

    Raises:
        LockV1Error: `date.invalid` for a date that is not a date string.
    """
    if kind != "as_of" or not accession:
        return None
    return before is not None and parse_date(before) <= parse_date(as_of) + 1


def pass_shows(bound: str, since: str | None, before: str | None) -> dict[str, bool]:
    """Tell what a pass shows about the day a record was first public.

    A pass shows the claim about `since` for both bound types, and the claim
    about `before` for an exact date only: the true day of a lower-bound date
    may be later than the recorded one. A bound that the window does not state
    supports no claim.

    Args:
        bound: The date field's `bound`: `exact` or `lower_bound`.
        since: The window's lower bound, or `None`.
        before: The window's upper bound, or `None`.

    Returns:
        `since` and `before`: whether a pass shows the claim about each.

    Raises:
        LockV1Error: `schema.invalid_field` for another `bound`, and the codes of
            `check_window`.
    """
    if not isinstance(bound, str) or bound not in {"exact", "lower_bound"}:
        fail("schema.invalid_field", "bound is exact or lower_bound")
    check_window(since, before)
    return {
        "since": since is not None,
        "before": before is not None and bound == "exact",
    }


def utc_day(timestamp: object) -> str:
    """Take the UTC date of a source timestamp.

    The timestamp is read in the RFC 3339 form of the vectors, in which `T`
    and `Z` may be in either case and a second may be a leap second. Its
    date is the date of its instant in UTC, which the time of day and the
    offset decide.

    Args:
        timestamp: The timestamp.

    Returns:
        The UTC date as a date string.

    Raises:
        LockV1Error: `date.invalid` for a timestamp with no time zone, and for
            one that is malformed or names no real day, time, or offset; and
            `canonical.date_out_of_range` for a UTC date outside 0001-01-01 to
            9999-12-31.
    """
    found = (
        _SOURCE_TIMESTAMP.fullmatch(timestamp) if isinstance(timestamp, str) else None
    )
    if found is None:
        fail("date.invalid", "not an RFC 3339 timestamp")
    local, hour, minute, second, zulu, sign, zone_hour, zone_minute = found.groups()
    if zulu is None and sign is None:
        fail("date.invalid", "a timestamp with no time zone has no UTC date")
    day = parse_date(local)
    if (
        int(hour) > _LAST_HOUR
        or int(minute) > _LAST_MINUTE
        or int(second) > _LAST_SECOND
    ):
        fail("date.invalid", "not a real time of day")
    offset = 0
    if sign is not None:
        if int(zone_hour) > _LAST_HOUR or int(zone_minute) > _LAST_MINUTE:
            fail("date.invalid", "not a real offset")
        offset = (int(zone_hour) * 60 + int(zone_minute)) * (1 if sign == "+" else -1)
    # The local time less the offset is the UTC time; whole days carry over.
    day += (int(hour) * 60 + int(minute) - offset) // (24 * 60)
    if not FIRST_DAY <= day <= LAST_DAY:
        fail(
            "canonical.date_out_of_range",
            "the UTC date is outside 0001-01-01 to 9999-12-31",
        )
    return format_date(day)

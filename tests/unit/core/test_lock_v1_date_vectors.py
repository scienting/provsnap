# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The known-answer vectors of dates and windows, against the date core.

Every vector of "Date Semantics" and "The Window" in the lock specification
(`docs/spec/lock-v1.md`), subsections included, runs here. The two vectors of
"Precision and Intervals" in the lock specification also run with the record
hash in `test_lock_v1_vectors`; here they run through the record hash and
through `public_interval` alone. An accepted vector must give exactly its
canonical bytes and its digest; a rejected one must raise the error whose code
it names. A test fails if a vector of these sections is missing, or if a vector
names a subsection of "Date Semantics" in the lock specification that this file
does not know. It also fails if a vector has an input that no handler knows, or
if a member of a vector is left unread.
"""

import datetime as dt
import json
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from lock_v1_vectors import Vector, carrier_record, load_vectors

from provsnap._core.canonical import JsonValue, canonical_json, digest
from provsnap._core.dates import (
    Interval,
    Outcome,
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
from provsnap._core.errors import ProvsnapError
from provsnap._core.records import record_object
from provsnap._core.schema import Schema, parse_schema
from provsnap._core.values import LAST_DAY, date32_string

VECTORS = load_vectors()
BY_ID = {vector["id"]: vector for vector in VECTORS}

SECTIONS = {"9.5": 0, "12.1": 11, "12.2": 2, "12.3": 17, "12.4": 7, "12.5": 5}
"""The sections run here, each with the number of vectors it has."""

RFC_3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})?",
    re.ASCII,
)
"""The timestamps of the vector file: RFC 3339, or the same with no zone or
with a space in place of `T`."""

COVERED = [vector for vector in VECTORS if vector["section"] in SECTIONS]


def _schema(vector: Vector) -> Schema:
    return parse_schema(BY_ID[vector.input("schema_vector")]["input"]["schema"])


def _bounds(window: dict[str, Any]) -> tuple[Any, Any]:
    assert set(window) == {"since", "before"}
    return window["since"], window["before"]


def _result(call: Callable[[], int]) -> tuple[str, object]:
    try:
        return "day", call()
    except ProvsnapError as error:
        return "error", error.code


def _utc_day(vector: Vector) -> JsonValue:
    # The core reads the vector's RFC 3339 text itself. Where a datetime can
    # hold the timestamp, the core gives it the same answer; a datetime cannot
    # state a day of the year 0000. Python reads a space as the separator and
    # no lowercase `z`, so the datetime is built from the text with `T` and `Z`.
    text = vector.input("timestamp")
    assert RFC_3339.fullmatch(text) is not None
    from_text = _result(lambda: utc_day(text))
    if text[10] in "Tt":
        try:
            parsed = dt.datetime.fromisoformat(
                text[:10] + "T" + text[11:].replace("z", "Z")
            )
        except ValueError:
            assert text.startswith("0000-")
        else:
            assert _result(lambda: utc_day(parsed)) == from_text
    return date32_string(utc_day(text))


def _record_date(vector: Vector) -> JsonValue:
    # A record whose public date breaks the precision table: the record hash
    # rejects it, and so does the interval of its date alone.
    schema = _schema(vector)
    record = carrier_record(schema.description, vector.input("record"))
    with pytest.raises(ProvsnapError) as alone:
        public_interval(record["_public_on"], record["_public_precision"])
    assert alone.value.code == vector["error"]
    return record_object(schema, record)


def _day_text(day: int) -> str:
    # The vector file writes an interval's end as a date, and the end of an
    # interval in the year 9999 is the day after the last date string.
    if day == LAST_DAY + 1:
        return "10000-01-01"
    return date32_string(day)


def _rendered(interval: Interval | None, outcome: Outcome) -> JsonValue:
    span: JsonValue = None
    if interval is not None:
        span = [_day_text(interval.start), _day_text(interval.end)]
    return {"interval": span, "outcome": outcome.value}


def _outcome(vector: Vector) -> JsonValue:
    interval = public_interval(
        vector.input("_public_on"), vector.input("_public_precision")
    )
    window = parse_window(*_bounds(vector.input("window")))
    return _rendered(interval, window_outcome(interval, window))


def _excluded(vector: Vector) -> JsonValue:
    # Each candidate must be a valid record of its schema.
    schema = _schema(vector)
    window = parse_window(*_bounds(vector.input("window")))
    outcomes = []
    for candidate in vector.input("candidates"):
        record = carrier_record(schema.description, candidate)
        record_object(schema, record)
        interval = public_interval(record["_public_on"], record["_public_precision"])
        outcomes.append(window_outcome(interval, window))
    excluded = count_excluded(outcomes)
    assert count_excluded(reversed(outcomes)) == excluded
    return {
        "excluded": {"imprecise": excluded.imprecise, "undated": excluded.undated},
        "passed": outcomes.count(Outcome.PASS),
    }


def _window(vector: Vector) -> JsonValue:
    window = parse_window(*_bounds(vector.input("window")))
    return {"since": window.since, "before": window.before}


def _closed_windows(window: dict[str, Any]) -> list[Window]:
    # The vector gives only the member that the rule reads, `before`. Without
    # `before`, a window needs `since`; the rule does not read it, so every
    # `since` gives the same answer.
    assert set(window) == {"before"}
    before = window["before"]
    if before is None:
        sinces = ["0001-01-01", "2026-11-25", "9999-12-31"]
    else:
        sinces = [None, "0001-01-01"]
    return [parse_window(since, before) for since in sinces]


def _closed(vector: Vector) -> JsonValue:
    # The note says that `pin` and `window` are fragments, which `_closed_windows`
    # completes; it states nothing else.
    assert "fragments" in vector.input("note")
    pin = vector.input("pin")
    assert set(pin) == {"kind", "as_of"}
    accession = vector.input("accession")
    values = set()
    for window in _closed_windows(vector.input("window")):
        value = closed_value(pin["kind"], pin["as_of"], window, accession=accession)
        values.add(value)
        # A reader accepts null and the writer's value, never the opposite.
        assert accepts_closed(pin["kind"], pin["as_of"], window, closed=None)
        assert accepts_closed(pin["kind"], pin["as_of"], window, closed=value)
        if value is not None:
            assert not accepts_closed(
                pin["kind"], pin["as_of"], window, closed=not value
            )
    (value,) = values
    return {"closed": value}


def _claims(vector: Vector) -> JsonValue:
    bound = vector.input("bound")
    window = parse_window(*_bounds(vector.input("window")))
    claims = pass_claims(bound, window)
    assert pass_shows_public_before(bound, window) is claims.before
    return {"since": claims.since, "before": claims.before}


HANDLERS: tuple[tuple[str, Callable[[Vector], JsonValue]], ...] = (
    ("record", _record_date),
    ("candidates", _excluded),
    ("_public_precision", _outcome),
    ("pin", _closed),
    ("timestamp", _utc_day),
    ("bound", _claims),
    ("window", _window),
)
"""Each handler, keyed by an input member that its vectors have, in order."""


def _handler(vector: Vector) -> Callable[[Vector], JsonValue]:
    for key, handler in HANDLERS:
        if vector.has_input(key):
            return handler
    pytest.fail(f"{vector.id}: no handler knows this input")


def test_every_vector_of_these_sections_runs() -> None:
    """The file holds exactly the expected vectors of each section run here."""
    counts = Counter(vector["section"] for vector in COVERED)
    assert {section: counts[section] for section in SECTIONS} == SECTIONS
    in_section_12 = {
        vector["section"] for vector in VECTORS if vector["section"].startswith("12.")
    }
    assert in_section_12 <= SECTIONS.keys()


@pytest.mark.parametrize("data", COVERED, ids=[vector["id"] for vector in COVERED])
def test_the_vector_holds(data: dict[str, Any]) -> None:
    """Each vector gives its canonical bytes and digest, or its error."""
    vector = Vector(data)
    handler = _handler(vector)
    if vector.has("rejected"):
        assert vector["rejected"] is True
        with pytest.raises(ProvsnapError) as caught:
            handler(vector)
        assert caught.value.code == vector["error"]
        assert vector["canonical_bytes"] is None
        assert vector["sha256"] is None
    else:
        expected = vector["canonical_bytes"].encode()
        assert digest(expected) == vector["sha256"]
        assert canonical_json(handler(vector)) == expected
    assert vector.unread() == []


def test_an_interval_in_the_last_year_renders() -> None:
    """The harness writes the day after 9999-12-31 as the vector file would."""
    interval = public_interval("9999-01-01", "year")
    rendered = _rendered(interval, Outcome.PASS)
    assert rendered == {"interval": ["9999-01-01", "10000-01-01"], "outcome": "pass"}
    assert _rendered(None, Outcome.UNDATED) == {"interval": None, "outcome": "undated"}


def test_a_record_that_reaches_the_end_of_the_calendar_is_accepted() -> None:
    """The end of its interval is a day count past the last `date32` value.

    The end is day 2,932,897, and the record is not rejected.
    """
    schema = parse_schema(BY_ID["schema-activities"]["input"]["schema"])
    (candidate, *_) = BY_ID["win-excluded-counts"]["input"]["candidates"]
    for public_on, precision in (
        ("9999-01-01", "year"),
        ("9999-12-01", "month"),
        ("9999-12-31", "day"),
    ):
        changed = {
            **candidate,
            "_public_on": public_on,
            "_public_precision": precision,
        }
        record = carrier_record(schema.description, changed)
        record_object(schema, record)
        interval = public_interval(record["_public_on"], record["_public_precision"])
        assert interval is not None
        assert interval.end == LAST_DAY + 1 == 2932897


def test_the_windows_of_the_lock_example_follow_these_rules() -> None:
    """The example lock's windows are valid, and their `closed` is accepted.

    The ChEMBL window's counts are those of win-excluded-counts, whose
    candidates are that selection's.
    """
    lock = BY_ID["lock-snapshot-id"]["input"]["lock"]
    windows = 0
    for source in lock["content"]["sources"]:
        window = source["select"]["window"]
        if window is None:
            continue
        windows += 1
        pin = source["pin"]
        parsed = parse_window(window["since"], window["before"])
        assert accepts_closed(
            pin["kind"], pin["as_of"], parsed, closed=window["closed"]
        )
        if source["id"] == "chembl":
            counted = json.loads(BY_ID["win-excluded-counts"]["canonical_bytes"])
            assert window["excluded"] == counted["excluded"]
    assert windows == 2

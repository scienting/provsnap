# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the list-backed event sink of the tests, `fakes.sinks`."""

from datetime import UTC, datetime

from fakes.sinks import ListSink
from provsnap._net.errors import RedactedUrl
from provsnap._net.events import (
    ClosedEvent,
    EventSink,
    ThrottleEvent,
    WaitEvent,
    WaitReason,
)
from provsnap._ports import Method

WALL = datetime(2026, 12, 1, tzinfo=UTC)


def test_the_list_sink_keeps_every_event_in_order() -> None:
    """It is an `EventSink`, which `ty` checks, and it finds the events of a kind."""
    wait = WaitEvent(
        seq=1,
        monotonic=0.0,
        wall=WALL,
        origin="https://data.rcsb.org",
        method=Method.GET,
        target=RedactedUrl("/"),
        attempt=1,
        group="rcsb-api",
        reason=WaitReason.RATE,
        seconds=0.1,
    )
    throttle = ThrottleEvent(
        seq=2, monotonic=0.1, wall=WALL, group="rcsb-api", status=None, rate=5.0
    )
    closed = ClosedEvent(seq=3, monotonic=0.2, wall=WALL)
    sink = ListSink()
    receive: EventSink = sink
    for event in (wait, throttle, closed):
        receive(event)
    assert sink.events == (wait, throttle, closed)
    assert sink.of_kind(WaitEvent) == (wait,)
    assert sink.of_kind(ClosedEvent) == (closed,)


def test_a_new_sink_holds_nothing() -> None:
    """Each sink keeps its own events."""
    first, second = ListSink(), ListSink()
    first(ClosedEvent(seq=0, monotonic=0.0, wall=WALL))
    assert second.events == ()
    assert second.of_kind(ClosedEvent) == ()

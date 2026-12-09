# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The count of the changes that held a limit group back, `GroupState.changes`.

A response that pauses the group, slows its rate, or opens its circuit
breaker raises the count by one, and so does an error that opens the
breaker. Nothing else moves it. The polite client reads it before an
admission is decided in a worker thread and again once the decision is
handed back. These tests open no socket and no file, so the mutation run
can select them (ADR 0067).
"""

from datetime import UTC, datetime, timedelta

import pytest

from provsnap._net.errors import (
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.limiter import GroupState, Instant
from provsnap._net.policy import GroupPolicy, Host, HostKind, Numbers, ThrottleHeader
from provsnap._net.urls import redact_url
from provsnap._ports import Headers

START = datetime(2026, 12, 1, tzinfo=UTC)
URL = redact_url("https://localhost:8443/x?key=canary")


def _at(seconds: float) -> Instant:
    return Instant(seconds, START + timedelta(seconds=seconds))


def _state(numbers: Numbers | None = None) -> GroupState:
    return GroupState(
        GroupPolicy(
            name="fault",
            hosts=(Host(host="localhost", port=8443, kind=HostKind.API),),
            rate=4.0,
            connections=4,
            throttle_header=ThrottleHeader.X_THROTTLING_CONTROL,
            numbers=numbers or Numbers(),
        )
    )


def _status(service: str) -> Headers:
    value = (
        "Request Count status: Green (10%), Request Time status: Green (20%),"
        f" Service status: {service} (30%)"
    )
    return Headers([("X-Throttling-Control", value)])


def _retry_after(value: str) -> Headers:
    return Headers([("Retry-After", value)])


def _error(kind: type[NetworkError]) -> NetworkError:
    return kind("failed", url=URL)


def test_a_new_group_has_no_change() -> None:
    """Nothing has held it back yet."""
    assert _state().changes == 0


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (503, Headers()),
        (429, Headers()),
        (302, _retry_after("5")),
        (200, _status("Black")),
    ],
    ids=["503", "429", "redirect-retry-after", "black"],
)
def test_a_response_that_pauses_the_group_is_one_change(
    status: int, headers: Headers
) -> None:
    """Each kind of pause counts once."""
    state = _state()
    assert state.on_response(status, headers, _at(0)).pause is not None
    assert state.changes == 1


def test_a_red_status_that_slows_the_rate_is_one_change() -> None:
    """The first Red lowers the rate; a second, within the window, does not."""
    state = _state()
    state.on_response(200, _status("Red"), _at(0))
    assert state.changes == 1
    state.on_response(200, _status("Red"), _at(1))
    assert state.changes == 1


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (200, Headers()),
        (200, _status("Green")),
        (200, _status("Yellow")),
        (200, _retry_after("5")),
        (204, Headers()),
        (302, Headers()),
        (404, Headers()),
        (500, Headers()),
    ],
    ids=["200", "green", "yellow", "200-retry-after", "204", "302", "404", "500"],
)
def test_a_response_that_holds_nothing_back_is_no_change(
    status: int, headers: Headers
) -> None:
    """A response that neither pauses, slows, nor opens the breaker."""
    state = _state()
    feedback = state.on_response(status, headers, _at(0))
    assert (feedback.pause, feedback.hold_until, feedback.opened) == (None, None, False)
    assert state.changes == 0


def test_a_response_that_opens_the_breaker_is_one_change() -> None:
    """A 500 at the threshold pauses nothing, but opens the breaker."""
    state = _state(Numbers(breaker_threshold=1))
    feedback = state.on_response(500, Headers(), _at(0))
    assert (feedback.opened, feedback.pause) == (True, None)
    assert state.changes == 1


def test_a_response_that_pauses_and_opens_the_breaker_is_one_change() -> None:
    """One response is one change, whatever it did."""
    state = _state(Numbers(breaker_threshold=1))
    feedback = state.on_response(503, Headers(), _at(0))
    assert feedback.opened
    assert feedback.pause is not None
    assert state.changes == 1


def test_each_response_that_holds_the_group_back_counts_again() -> None:
    """Three answers of 503 in a row, three changes."""
    state = _state()
    for second in range(3):
        state.on_response(503, Headers(), _at(second))
    assert state.changes == 3


@pytest.mark.parametrize(
    "kind", [ConnectFailedError, PhaseTimeoutError, ProtocolError, TlsFailedError]
)
def test_an_error_that_opens_the_breaker_is_one_change(
    kind: type[NetworkError],
) -> None:
    """Only the failure that opens it; those before it and after it are none."""
    state = _state(Numbers(breaker_threshold=2))
    assert not state.record_failure(_error(kind))
    assert state.changes == 0
    assert state.record_failure(_error(kind))
    assert state.changes == 1
    assert not state.record_failure(_error(kind))
    assert state.changes == 1


def test_an_error_that_opens_the_breaker_counts_after_a_pause() -> None:
    """A 503 pauses the group, then an error at the threshold opens the breaker."""
    state = _state(Numbers(breaker_threshold=2))
    state.on_response(503, Headers(), _at(0))
    assert state.changes == 1
    assert state.record_failure(_error(ConnectFailedError))
    assert state.changes == 2


def test_an_error_that_the_breaker_does_not_count_is_no_change() -> None:
    """A defect of the caller is no failure of the host."""
    state = _state(Numbers(breaker_threshold=1))
    assert not state.record_failure(_error(UrlNotAllowedError))
    assert state.changes == 0


def test_admissions_holds_and_successes_change_nothing() -> None:
    """Only what holds the group back moves the count."""
    state = _state()
    state.admit(None, _at(0))
    state.admit(START + timedelta(seconds=5), _at(1))
    state.hold(None, START + timedelta(seconds=10), _at(2))
    state.record_success()
    state.rate(_at(3))
    state.status(_at(3))
    assert state.changes == 0

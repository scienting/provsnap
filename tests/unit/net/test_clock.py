# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the system clock behind the `Clock` port, `provsnap._clock`.

No verdict here depends on how long anything took: each test checks an order
of readings, or what holds once a wait has ended.
"""

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import anyio
import pytest

from fakes.clock import FakeClock
from provsnap._clock import SystemClock

if TYPE_CHECKING:
    from provsnap._ports import Clock


def test_the_clocks_are_clocks() -> None:
    """The system clock and the fake both satisfy the port, which `ty` checks."""
    clocks: list[Clock] = [SystemClock(), FakeClock()]
    assert len(clocks) == 2


def test_the_monotonic_time_is_the_system_s() -> None:
    """It reads the same clock as `time.monotonic`."""
    before = time.monotonic()
    reading = SystemClock().monotonic()
    after = time.monotonic()
    assert before <= reading <= after


def test_the_wall_time_is_aware_and_in_utc() -> None:
    """The wall clock is the system's, in UTC."""
    before = datetime.now(UTC)
    reading = SystemClock().wall()
    after = datetime.now(UTC)
    assert reading.utcoffset() == timedelta(0)
    assert before <= reading <= after


@pytest.mark.anyio
async def test_a_wait_ends_no_earlier_than_its_time() -> None:
    """After the wait, the monotonic time is at least the time waited for."""
    clock = SystemClock()
    when = clock.monotonic() + 0.01
    await clock.wait_until(when)
    assert clock.monotonic() >= when


@pytest.mark.anyio
async def test_a_wait_for_a_past_time_ends_at_once() -> None:
    """A time that has passed needs no sleep, so the wait returns."""
    clock = SystemClock()
    before = clock.monotonic()
    await clock.wait_until(before - 3600)
    assert clock.monotonic() >= before


@pytest.mark.anyio
async def test_every_wait_is_a_checkpoint() -> None:
    """Even a wait for a past time can be canceled."""
    clock = SystemClock()
    with anyio.CancelScope() as scope:
        scope.cancel()
        await clock.wait_until(clock.monotonic() - 1)
    assert scope.cancelled_caught

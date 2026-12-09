# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the in-memory stored time of the tests, `fakes.stored_time`."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from fakes.stored_time import InMemoryStoredTime

START = datetime(2026, 12, 1, tzinfo=UTC)


def test_a_group_starts_with_no_time() -> None:
    """Nothing is stored until an update stores it."""
    stored = InMemoryStoredTime()
    assert stored.read("pubchem") is None
    assert stored.updates == 0


def test_an_update_sees_the_time_and_stores_what_it_returns() -> None:
    """The function gets the stored time, or `None`, and its result is stored."""
    stored = InMemoryStoredTime()
    seen: list[datetime | None] = []

    def admit(current: datetime | None) -> datetime:
        seen.append(current)
        return (current or START) + timedelta(seconds=0.25)

    assert stored.update("pubchem", admit) is True
    assert stored.update("pubchem", admit) is True
    assert seen == [None, START + timedelta(seconds=0.25)]
    assert stored.read("pubchem") == START + timedelta(seconds=0.5)
    assert stored.updates == 2


def test_an_update_may_store_no_time() -> None:
    """A function that returns `None` leaves the group with no time."""
    stored = InMemoryStoredTime()
    assert stored.update("pubchem", lambda _: START)
    assert stored.update("pubchem", lambda _: None)
    assert stored.read("pubchem") is None
    assert stored.update("pubchem", lambda current: current)
    assert stored.read("pubchem") is None


def test_the_groups_are_apart() -> None:
    """Each group has its own time, and the fake applies no rule to it."""
    stored = InMemoryStoredTime()
    far = START + timedelta(days=365)
    stored.update("pubchem", lambda _: far)
    stored.update("rcsb-api", lambda _: START)
    assert stored.read("pubchem") == far
    assert stored.read("rcsb-api") == START


def test_a_held_lock_refuses_the_update() -> None:
    """While another holder has the group's lock, the function is not called."""
    stored = InMemoryStoredTime()
    calls: list[datetime | None] = []

    def record(current: datetime | None) -> datetime:
        calls.append(current)
        return START

    with stored.hold("pubchem"):
        assert stored.update("pubchem", record) is False
        assert stored.update("rcsb-api", record) is True
    assert calls == [None]
    assert stored.read("pubchem") is None
    assert stored.update("pubchem", record) is True
    assert stored.read("pubchem") == START
    assert stored.updates == 2


def test_a_lock_is_held_once() -> None:
    """A test that holds a held lock has a defect; the lock is free after either."""
    stored = InMemoryStoredTime()
    with stored.hold("pubchem"):
        with pytest.raises(ValueError, match=r"^the lock of pubchem is already held$"):  # noqa: SIM117 - the inner hold must fail while the outer is held
            with stored.hold("pubchem"):
                pass
        assert stored.update("pubchem", lambda _: START) is False
    assert stored.update("pubchem", lambda _: START) is True


def test_the_lock_is_released_when_the_block_raises() -> None:
    """A test that fails while it holds the lock leaves it free."""
    stored = InMemoryStoredTime()
    with pytest.raises(RuntimeError), stored.hold("pubchem"):
        raise RuntimeError
    assert stored.update("pubchem", lambda _: START) is True


def test_updates_from_many_threads_are_each_one_step() -> None:
    """No read and update is split by another, as the host lock ensures."""
    stored = InMemoryStoredTime()
    stored.update("pubchem", lambda _: START)
    step = timedelta(seconds=0.25)

    def admit_many() -> None:
        for _ in range(200):
            stored.update("pubchem", lambda current: (current or START) + step)

    threads = [threading.Thread(target=admit_many) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert stored.read("pubchem") == START + 1600 * step
    assert stored.updates == 1601

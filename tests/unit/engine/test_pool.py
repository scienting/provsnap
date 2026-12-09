# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for bounded work, `provsnap._engine.pool` (ADR 0009).

No test measures a duration. A test that must see the pool at its fullest
holds every worker at a gate and waits until every task is blocked, which
anyio's testing helper tells it on either backend. The stepped cancellation
test releases a blocking worker thread one step at a time.
"""

import threading
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from typing import NoReturn

import anyio
import anyio.from_thread
import anyio.lowlevel
import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.errors import InternalError, StoreError
from provsnap._engine.pool import run_pool, run_steps_in_thread
from provsnap._net.policy import Numbers

pytestmark = pytest.mark.anyio

ITEMS = 20
"""How many items a test feeds to its pool, far more than it has workers."""

WORKERS = 3
"""How many workers a test's pool has."""


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for member in error.exceptions for leaf in _leaves(member)]
    return [error]


async def test_every_item_is_worked_on_once() -> None:
    """Each item reaches exactly one worker."""
    done: list[int] = []

    async def work(item: int) -> None:
        await anyio.lowlevel.checkpoint()
        done.append(item)

    await run_pool(range(ITEMS), work, workers=WORKERS)
    assert sorted(done) == list(range(ITEMS))


async def test_no_items_need_no_work() -> None:
    """An empty source ends the pool at once."""

    async def work(item: int) -> NoReturn:
        raise AssertionError(item)

    await run_pool([], work, workers=WORKERS)


async def test_the_pool_starts_its_workers_and_no_task_for_an_item() -> None:
    """At its fullest, the pool has one task per worker, and items wait their turn.

    Every worker holds an item at a gate, and the calling task holds the one
    item that it has drawn and cannot hand over. So no more tasks are alive
    than the workers, and no more items are drawn than one per worker and
    one more.
    """
    drawn: list[int] = []
    done: list[int] = []
    gate = anyio.Event()

    def source() -> Iterator[int]:
        for item in range(ITEMS):
            drawn.append(item)
            yield item

    async def work(item: int) -> None:
        await gate.wait()
        done.append(item)

    async def run() -> None:
        await run_pool(source(), work, workers=WORKERS)

    alone = len(anyio.get_running_tasks())
    async with anyio.create_task_group() as group:
        group.start_soon(run)
        await anyio.wait_all_tasks_blocked()
        # This task, the pool's calling task, and its workers.
        assert len(anyio.get_running_tasks()) == alone + 1 + WORKERS
        assert len(drawn) == WORKERS + 1
        assert done == []
        gate.set()
    assert sorted(done) == list(range(ITEMS))


async def test_a_failed_item_cancels_the_rest_and_raises_its_group() -> None:
    """The pool raises the group of what failed, and stops handing out items.

    The first item fails, and every other worker waits on its item until it
    is canceled.
    """
    drawn: list[int] = []

    def source() -> Iterator[int]:
        for item in range(ITEMS):
            drawn.append(item)
            yield item

    async def work(item: int) -> None:
        if item == 0:
            msg = "the disk is full"
            raise StoreError(msg)
        await anyio.sleep_forever()

    with pytest.raises(ExceptionGroup) as caught:
        await run_pool(source(), work, workers=WORKERS)
    (leaf,) = _leaves(caught.value)
    assert type(leaf) is StoreError
    assert str(leaf) == "the disk is full"
    assert len(drawn) <= WORKERS + 1


async def test_an_async_source_is_worked_through() -> None:
    """Items may come from an async iterable."""
    done: list[int] = []

    async def source() -> AsyncIterator[int]:
        for item in range(ITEMS):
            await anyio.lowlevel.checkpoint()
            yield item

    async def work(item: int) -> None:
        done.append(item)

    await run_pool(source(), work, workers=WORKERS)
    assert sorted(done) == list(range(ITEMS))


async def test_an_async_iterable_that_is_no_generator_is_worked_through() -> None:
    """An async iterable of another kind has nothing to close, and is used as it is."""
    done: list[int] = []

    class Source:
        """Items from an async iterator that is not a generator."""

        def __init__(self) -> None:
            self._items = iter(range(ITEMS))

        def __aiter__(self) -> "Source":
            return self

        async def __anext__(self) -> int:
            await anyio.lowlevel.checkpoint()
            try:
                return next(self._items)
            except StopIteration:
                raise StopAsyncIteration from None

    async def work(item: int) -> None:
        done.append(item)

    await run_pool(Source(), work, workers=WORKERS)
    assert sorted(done) == list(range(ITEMS))


async def test_an_async_source_is_closed_in_a_shielded_scope() -> None:
    """A pool that fails closes its source, whose own cleanup may wait.

    The source's cleanup awaits, which a canceled scope would cut short, so
    it ends only in a shielded one.
    """
    closed: list[str] = []

    async def source() -> AsyncIterator[int]:
        try:
            for item in range(ITEMS):
                yield item
        finally:
            await anyio.lowlevel.checkpoint()
            closed.append("closed")

    async def work(item: int) -> NoReturn:
        msg = f"item {item} failed"
        raise StoreError(msg)

    with pytest.raises(ExceptionGroup):
        await run_pool(source(), work, workers=WORKERS)
    assert closed == ["closed"]


async def test_closing_an_async_source_is_bounded_by_the_policy() -> None:
    """A source whose cleanup never ends is given up after the policy's time.

    A test policy sets a short time to close. Without the bound, the pool
    would wait forever, and the test with it.
    """
    closing: list[str] = []

    async def source() -> AsyncIterator[int]:
        try:
            for item in range(ITEMS):
                yield item
        finally:
            closing.append("started")
            await anyio.sleep_forever()
            closing.append("finished")

    async def work(item: int) -> NoReturn:
        msg = f"item {item} failed"
        raise StoreError(msg)

    grace = Numbers(close_grace=0.05).close_grace
    with pytest.raises(ExceptionGroup):
        await run_pool(source(), work, workers=WORKERS, close_grace=grace)
    assert closing == ["started"]


@pytest.mark.parametrize("workers", [0, -1, untyped(value=True), 1.5, "3"])
async def test_a_pool_needs_a_whole_number_of_workers(workers: int) -> None:
    """Fewer than one worker, or a count that is not an integer, is refused."""

    async def work(item: int) -> NoReturn:
        raise AssertionError(item)

    with raises_exactly(InternalError, "a pool needs one worker or more"):
        await run_pool(range(ITEMS), work, workers=workers)


@pytest.mark.parametrize("grace", [0, -1.0, float("inf"), untyped("5")])
async def test_the_closing_time_must_be_a_positive_number(grace: float) -> None:
    """A time to close a source that is not a positive, finite number is refused."""

    async def work(item: int) -> NoReturn:
        raise AssertionError(item)

    with raises_exactly(
        InternalError, "close_grace must be a positive, finite number of seconds"
    ):
        await run_pool(range(ITEMS), work, workers=WORKERS, close_grace=grace)


async def test_a_short_closing_time_comes_from_a_policy() -> None:
    """A pool given a policy's own closing time works through its items."""
    done: list[int] = []

    async def work(item: int) -> None:
        done.append(item)

    grace = Numbers(close_grace=0.5).close_grace
    await run_pool(range(ITEMS), work, workers=WORKERS, close_grace=grace)
    assert sorted(done) == list(range(ITEMS))


async def test_the_steps_run_in_order_in_one_worker_thread() -> None:
    """Every step runs, in order, on one thread that is not the event loop's."""
    loop_thread = threading.get_ident()
    record: list[tuple[int, int]] = []

    def step(index: int) -> Callable[[], None]:
        return lambda: record.append((index, threading.get_ident()))

    await run_steps_in_thread([step(index) for index in range(5)])
    assert [index for index, _ in record] == list(range(5))
    threads = {thread for _, thread in record}
    assert len(threads) == 1
    assert loop_thread not in threads


async def test_a_failed_step_ends_the_steps() -> None:
    """A step's error comes out, and the steps after it never start."""
    started: list[int] = []

    def fail() -> NoReturn:
        started.append(1)
        msg = "the disk is full"
        raise StoreError(msg)

    with raises_exactly(StoreError, "the disk is full"):
        await run_steps_in_thread(
            [lambda: started.append(0), fail, lambda: started.append(2)]
        )
    assert started == [0, 1]


async def test_a_canceled_worker_stops_at_its_next_poll() -> None:
    """The stepped cancellation test: a canceled worker finishes its step and stops.

    The worker thread blocks in each of its first three steps until the test
    releases it. The test releases two, cancels the worker while the third
    blocks, and then releases the third. The worker must stop at its next
    poll, which raises, and never start the fourth step. The steps after the
    third need no release, so a worker that did not poll would run them and
    end, and the test would fail instead of waiting.
    """
    gated = 3
    started: list[int] = []
    reached = [anyio.Event() for _ in range(gated)]
    gates = [threading.Semaphore(0) for _ in range(gated)]
    raised: list[list[str]] = []
    scope = anyio.CancelScope()

    def step(index: int) -> Callable[[], None]:
        def run() -> None:
            started.append(index)
            if index < gated:
                anyio.from_thread.run_sync(reached[index].set)
                gates[index].acquire()

        return run

    async def worker() -> None:
        with scope:
            try:
                await run_steps_in_thread([step(index) for index in range(gated + 2)])
            except anyio.get_cancelled_exc_class() as cancellation:
                raised.append(
                    [
                        frame.name
                        for frame in traceback.extract_tb(cancellation.__traceback__)
                    ]
                )
                raise

    async with anyio.create_task_group() as group:
        group.start_soon(worker)
        for index in range(gated - 1):
            await reached[index].wait()
            gates[index].release()
        await reached[gated - 1].wait()
        scope.cancel()
        gates[gated - 1].release()
    assert started == list(range(gated))
    assert scope.cancelled_caught
    (frames,) = raised
    assert "check_cancelled" in frames

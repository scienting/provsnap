# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Bounded work: a fixed pool of workers, and blocking steps that can be canceled.

ADR 0009 keeps the memory of a run bounded and the run interruptible,
whatever the size of a selection.

- `run_pool` feeds items to a fixed number of workers through a memory
  stream that buffers nothing, so a worker takes an item only when it is
  free, and no task is started for an item. At most one item per worker,
  and the one that waits to be taken, is in flight at a time. So the memory
  in flight is bounded by the worker count times what one worker holds,
  such as one chunk of a body.
- `run_steps_in_thread` runs blocking work, such as hashing or decompressing
  a large file, in one worker thread as a series of short steps. It polls
  for cancellation before each, so that a canceled run stops at the next
  step and not at the end of the work.

Cleanup runs in shielded scopes, each bounded by the policy's
`close_grace` (ADR 0064). The pool's own cleanup is closing its streams,
which never waits, and closing an async source, which may.
"""

import functools
import math
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Iterable,
)

import anyio
import anyio.from_thread
import anyio.to_thread
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from provsnap._core.errors import InternalError
from provsnap._net.policy import POLICIES


async def run_pool[T](
    items: Iterable[T] | AsyncIterable[T],
    work: Callable[[T], Awaitable[object]],
    *,
    workers: int,
    close_grace: float = POLICIES.default.numbers.close_grace,
) -> None:
    """Do the work on each item, with a fixed number of workers.

    The calling task feeds the items to the workers one at a time. When the
    work on one item fails, the others are canceled, and the pool raises the
    group of what failed, as a task group does.

    Args:
        items: The items, from an iterable or an async iterable. The pool
            closes an async generator when it stops, even one with items
            left.
        work: What to do with one item. What it returns is ignored.
        workers: How many items may be worked on at once.
        close_grace: How long closing an async source may take, in seconds;
            the default policy's by default.

    Raises:
        InternalError: If `workers` is not a positive integer, or
            `close_grace` is not a positive, finite number.
    """
    if type(workers) is not int or workers < 1:
        msg = "a pool needs one worker or more"
        raise InternalError(msg)
    if not (
        type(close_grace) in {int, float}
        and math.isfinite(close_grace)
        and close_grace > 0
    ):
        msg = "close_grace must be a positive, finite number of seconds"
        raise InternalError(msg)
    send, receive = anyio.create_memory_object_stream[T](max_buffer_size=0)
    async with anyio.create_task_group() as group:
        with receive:
            for _ in range(workers):
                group.start_soon(functools.partial(_serve, receive.clone(), work))
        await _feed(items, send, close_grace)


async def _serve[T](
    receive: MemoryObjectReceiveStream[T], work: Callable[[T], Awaitable[object]]
) -> None:
    with receive:
        async for item in receive:
            await work(item)


async def _feed[T](
    items: Iterable[T] | AsyncIterable[T],
    send: MemoryObjectSendStream[T],
    close_grace: float,
) -> None:
    # Closing the stream ends each worker's loop once the items are taken.
    with send:
        if not isinstance(items, AsyncIterable):
            for item in items:
                await send.send(item)
            return
        source = aiter(items)
        try:
            async for item in source:
                await send.send(item)
        finally:
            if isinstance(source, AsyncGenerator):
                with anyio.move_on_after(close_grace, shield=True):
                    await source.aclose()


async def run_steps_in_thread(steps: Iterable[Callable[[], object]]) -> None:
    """Run blocking steps one after another in one worker thread.

    The thread polls for cancellation before each step, so a canceled caller
    waits for the step that is running, if any, and no other. Each step must
    therefore be short; taking the next step from `steps` should do no work.

    Args:
        steps: Functions with no arguments, each one short step of the work.
            What each returns is ignored.

    Raises:
        BaseException: The backend's cancellation, raised in the thread at the
            first poll after the caller was canceled.
    """

    def run() -> None:
        for step in steps:
            anyio.from_thread.check_cancelled()
            step()

    await anyio.to_thread.run_sync(run)

# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The store lock: shared by every run, exclusive for `gc` and the rebuild.

ADR 0037 has every run hold an advisory `flock` on the store, shared, and
`gc` take it exclusively, so that `gc` never removes a file that a running
process needs. ADR 0080 settles what each one does when it finds the lock
held.

**The file.**
The lock is held on `store.lock` at the store's root, a file that holds
nothing. It is opened through the store's disk seam, for reading and
writing and without following a link, and checked to be a regular file.
Where it is missing, it is created exclusively, with the catalog's mode:
0600 in a private store, and 0660 in a store declared shared (ADR 0073).
It is opened for writing because Linux emulates `flock` on NFS
with a byte-range lock over the whole file, and an exclusive one needs a
file open for writing. A lock belongs to its open file, so two opens of
one store contend as two processes do, even within one process.

**Runs hold it shared.**
Every operation that opens the store holds the lock shared from its opening
to its close, one that only reads included, since `gc` could otherwise
remove a blob while it is read. Shared holders coexist. A run that finds the
lock held exclusively, as by `gc` or a rebuild, hands `WAIT_NOTICE` once to
a callable of its caller's, which the command-line interface prints. It then
tries again every `LOCK_RETRY` seconds through the `Clock` port, with no
limit, until it has the lock or is canceled, so a long `gc` or rebuild slows
the runs started meanwhile and never fails them.

**`gc` and the rebuild hold it exclusively.**
They fail at once with `StoreLockedError` when another holds the lock,
shared or not. A stream of runs could keep it shared without a gap, so an
exclusive request that waited could wait forever, and those commands are
the user's own to run again.

**Letting it go.**
Each holder lets the lock go on every exit path, and then closes the file.
Both are system calls in a worker thread (ADR 0009), made in a shielded
scope that the grace of a canceled run's cleanup bounds. So a cancellation
cannot leave the lock held, and a call that hangs, as on a network file
system, cannot hold the exit. The thread is the release's own, taken from a
limiter of its own, so worker threads busy elsewhere cannot keep the release
from starting before the bound. A worker thread passed over at the bound
closes the file when its call returns, and the end of the process lets the
lock go in any case. A failure to let go is raised as the store's error
after a block that succeeded, and passed over after one that raised, so
that the block's error is the one that goes on.
"""

import errno
import math
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress

import anyio
import anyio.to_thread

from provsnap._core.errors import InternalError, StoreError
from provsnap._net.policy import POLICIES
from provsnap._ports import Clock
from provsnap._store.disk import StoreRoot, describe
from provsnap._store.errors import StoreLockedError, StoreUnusableError
from provsnap._store.layout import STORE_LOCK

LOCK_RETRY = 0.05
"""How long a run that finds the store lock held exclusively waits before it
tries again, in seconds (ADR 0080)."""

WAIT_NOTICE = (
    "another provsnap process holds the store exclusively, as gc or a rebuild"
    " of the catalog does; waiting until it lets go"
)
"""What a run reports, once, when it starts to wait for the store lock."""

# The bound of shielded cleanup (ADR 0009), whose 5 seconds live in the
# default policy's numbers (ADR 0064), read from there as the engine's pool
# reads it.
_CLOSE_GRACE = POLICIES.default.numbers.close_grace
_READ_ONLY_ERRNOS = frozenset({errno.EACCES, errno.EROFS, errno.EPERM})


def _is_read_only_error(error: StoreError) -> bool:
    cause = error.__cause__
    return isinstance(cause, OSError) and cause.errno in _READ_ONLY_ERRNOS


class StoreLock:
    """The store lock, held through an open `store.lock` until it is let go."""

    def __init__(self, root: StoreRoot, handle: int | None, *, exclusive: bool) -> None:
        """Hold the lock that a descriptor of `store.lock` has taken.

        Args:
            root: The store's open root.
            handle: The descriptor, which the object now owns.
            exclusive: Whether the lock is held exclusively, rather than
                shared.
        """
        self._root = root
        self._handle: int | None = handle
        self._exclusive = exclusive

    @property
    def exclusive(self) -> bool:
        """Whether the lock is held exclusively, rather than shared."""
        return self._exclusive

    @property
    def held(self) -> bool:
        """Whether the lock is still held: not yet let go."""
        return self._handle is not None

    def release(self) -> None:
        """Release the lock, then close its file; a second call does nothing.

        The file is closed once, even when letting go fails, since another
        thread may already have the descriptor's number again.

        Raises:
            IoFailedError: If the lock cannot be let go, or the file closed.
        """
        handle, self._handle = self._handle, None
        if handle is None:
            return
        # Unlocked before the close, so that a copy of the descriptor in a
        # child that another thread forked meanwhile holds no lock.
        try:
            self._root.unlock(handle, STORE_LOCK)
        except StoreError:
            _close_quietly(self._root, handle)
            raise
        self._root.close_handle(handle, STORE_LOCK)


@asynccontextmanager
async def shared_lock(  # noqa: PLR0913 - read_only extends the store lock options
    root: StoreRoot,
    *,
    clock: Clock,
    notice: Callable[[str], object],
    retry: float = LOCK_RETRY,
    close_grace: float = _CLOSE_GRACE,
    read_only: bool = False,
) -> AsyncGenerator[StoreLock]:
    """Hold the store lock shared for the block, waiting for it if it must.

    Args:
        root: The store's open root.
        clock: The clock through which a run waits for the lock.
        notice: What is handed `WAIT_NOTICE`, once, when the lock is found
            held exclusively, before the first wait; what it returns is
            ignored.
        retry: How long to wait before each new try, in seconds.
        close_grace: How long letting the lock go may hold the block's exit,
            in seconds.
        read_only: When true, allow falling back to a read-only descriptor on
            a read-only `store.lock`, or proceeding unlocked when `store.lock`
            is absent on a read-only store directory.

    Yields:
        The lock, held shared (or without an open descriptor when `read_only`
        meets a missing `store.lock` on a read-only store).

    Raises:
        InternalError: If `retry` or `close_grace` is not a positive, finite
            number.
        StoreUnusableError: If `store.lock` is a link or not a regular file,
            or cannot be opened or created.
        NoSpaceError: If the disk has no room to create it.
        IoFailedError: If the lock cannot be taken or let go for another
            reason than another holder.
    """
    _check_seconds(retry, "the store lock's retry")
    _check_seconds(close_grace, "the store lock's close_grace")
    handle = await anyio.to_thread.run_sync(
        lambda: _open_lock_file(root, read_only=read_only)
    )
    if handle is None:
        yield StoreLock(root, None, exclusive=False)
        return
    try:
        await _wait_for_shared(root, handle, clock, notice, retry)
    except BaseException:
        await _bounded(lambda: _close_quietly(root, handle), close_grace)
        raise
    lock = StoreLock(root, handle, exclusive=False)
    async with _held(lock, close_grace):
        yield lock


@asynccontextmanager
async def exclusive_lock(
    root: StoreRoot, *, close_grace: float = _CLOSE_GRACE
) -> AsyncGenerator[StoreLock]:
    """Hold the store lock exclusively for the block, or fail at once.

    Args:
        root: The store's open root.
        close_grace: How long letting the lock go may hold the block's exit,
            in seconds.

    Yields:
        The lock, held exclusively.

    Raises:
        InternalError: If `close_grace` is not a positive, finite number.
        StoreLockedError: If another holds the lock, shared or exclusively.
        StoreUnusableError: If `store.lock` is a link or not a regular file,
            or cannot be opened or created.
        NoSpaceError: If the disk has no room to create it.
        IoFailedError: If the lock cannot be taken or let go for another
            reason than another holder.
    """
    _check_seconds(close_grace, "the store lock's close_grace")
    lock = await anyio.to_thread.run_sync(lambda: _take_exclusive(root))
    async with _held(lock, close_grace):
        yield lock


async def _wait_for_shared(
    root: StoreRoot,
    handle: int,
    clock: Clock,
    notice: Callable[[str], object],
    retry: float,
) -> None:
    noticed = False
    while not await anyio.to_thread.run_sync(
        lambda: root.lock(handle, STORE_LOCK, exclusive=False)
    ):
        if not noticed:
            notice(WAIT_NOTICE)
            noticed = True
        await clock.wait_until(clock.monotonic() + retry)


def _take_exclusive(root: StoreRoot) -> StoreLock:
    handle = _open_lock_file(root)
    if handle is None:  # pragma: no cover - exclusive opens require write access
        msg = f"{describe(STORE_LOCK)} could not be opened"
        raise StoreUnusableError(msg)
    try:
        taken = root.lock(handle, STORE_LOCK, exclusive=True)
    except StoreError:
        _close_quietly(root, handle)
        raise
    if not taken:
        _close_quietly(root, handle)
        msg = (
            f"another provsnap process holds {describe(STORE_LOCK)}, so the store"
            " cannot be held exclusively; try again once no other provsnap process"
            " uses it"
        )
        raise StoreLockedError(msg)
    return StoreLock(root, handle, exclusive=True)


def _open_lock_file(root: StoreRoot, *, read_only: bool = False) -> int | None:
    try:
        handle = root.open_file(root.handle, STORE_LOCK, write=True)
    except StoreUnusableError as error:
        if not (read_only and _is_read_only_error(error)):
            raise
        return root.open_file(root.handle, STORE_LOCK, write=False)
    if handle is None:
        try:
            handle = root.create_file(root.handle, STORE_LOCK, root.access.common_mode)
        except StoreUnusableError as error:
            if read_only and _is_read_only_error(error):
                return None
            raise
    if handle is None:
        # Another process created it between the two calls.
        try:
            handle = root.open_file(root.handle, STORE_LOCK, write=True)
        except StoreUnusableError as error:
            if not (read_only and _is_read_only_error(error)):
                raise
            handle = root.open_file(root.handle, STORE_LOCK, write=False)
    if handle is None:
        msg = f"{describe(STORE_LOCK)} was removed as it was created"
        raise StoreUnusableError(msg)
    return handle


@asynccontextmanager
async def _held(lock: StoreLock, close_grace: float) -> AsyncGenerator[None]:
    try:
        yield
    except BaseException:
        with suppress(StoreError):
            await _bounded(lock.release, close_grace)
        raise
    await _bounded(lock.release, close_grace)


async def _bounded(cleanup: Callable[[], None], close_grace: float) -> None:
    # A cleanup in a worker thread, in a shielded scope bounded by the grace
    # (ADR 0009). Past the bound the thread is passed over and finishes on
    # its own; its outcome is then lost. A limiter of its own means that it
    # never waits for a token of the default limiter, which other calls may
    # hold for longer than the grace, so only a call that hangs in the system
    # is passed over.
    with anyio.move_on_after(close_grace, shield=True):
        await anyio.to_thread.run_sync(
            cleanup, abandon_on_cancel=True, limiter=anyio.CapacityLimiter(1)
        )


def _close_quietly(root: StoreRoot, handle: int) -> None:
    # A close on the way out of a failure, whose own failure is passed over
    # so that the first error is the one raised.
    with suppress(StoreError):
        root.close_handle(handle, STORE_LOCK)


def _check_seconds(value: float, what: str) -> None:
    if not (type(value) in {int, float} and math.isfinite(value) and value > 0):
        msg = f"{what} must be a positive, finite number of seconds"
        raise InternalError(msg)

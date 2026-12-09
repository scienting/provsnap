# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Each limit group's stored time, held in memory in place of the host lock.

Each limit group has one stored time: the earliest wall-clock time, in UTC,
at which its next request may start (ADR 0063). In the product it lives in
the group's host-lock file, where every process of the user reads and moves
it, and a process holds the file's lock only for one short read and update. This
fake holds the times in memory for the tests that need no file, such as the
limiter's, so that they open no file.

The interface is the one read and update under the group's lock: `update`
reads the group's time, hands it to a function that returns the new one, and
stores that, as one step that no other caller can split. When the lock is
held elsewhere it changes nothing and says so, and the caller tries again
later through the `Clock` port; `hold` makes a test the other holder.

The fake stores what it is given and applies no rule of its own: a time far
ahead is handed to the function as it is.
"""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime


class InMemoryStoredTime:
    """The stored time of each limit group, by its name.

    Safe to use from several threads, as from the worker threads that the
    product runs each read and update in.
    """

    def __init__(self) -> None:
        """Start with no stored time for any group and no lock held."""
        self._guard = threading.Lock()
        self._times: dict[str, datetime] = {}
        self._held: set[str] = set()
        self._updates = 0

    def update(
        self, group: str, change: Callable[[datetime | None], datetime | None]
    ) -> bool:
        """Read and update one group's stored time as one step under its lock.

        Args:
            group: The limit group's name.
            change: Given the stored time, or `None` if the group has none,
                returns the time to store, or `None` to store none. It runs
                under the lock, so it must be short and must not wait.

        Returns:
            `True` once `change` has run and its result is stored; `False`,
            without calling `change`, if the group's lock is held elsewhere.
        """
        with self._guard:
            if group in self._held:
                return False
            stored = change(self._times.get(group))
            if stored is None:
                self._times.pop(group, None)
            else:
                self._times[group] = stored
            self._updates += 1
            return True

    def read(self, group: str) -> datetime | None:
        """Return a group's stored time, for a test to check.

        Args:
            group: The limit group's name.

        Returns:
            The stored time, or `None` if the group has none.
        """
        with self._guard:
            return self._times.get(group)

    @property
    def updates(self) -> int:
        """How many updates have run, across every group."""
        with self._guard:
            return self._updates

    @contextmanager
    def hold(self, group: str) -> Generator[None]:
        """Hold a group's lock for the block, as another process would.

        While it is held, every `update` of the group returns `False`.

        Args:
            group: The limit group's name.

        Yields:
            Nothing; the lock is held while the block runs.

        Raises:
            ValueError: If the lock is already held.
        """
        with self._guard:
            if group in self._held:
                msg = f"the lock of {group} is already held"
                raise ValueError(msg)
            self._held.add(group)
        try:
            yield
        finally:
            with self._guard:
                self._held.discard(group)

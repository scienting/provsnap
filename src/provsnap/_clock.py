# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The system clock behind the `Clock` port (ADR 0008).

The process that composes provsnap's parts passes one `SystemClock` to the
code that reads the time or waits; the tests pass a fake that runs on
virtual time instead.
"""

import time
from datetime import UTC, datetime

import anyio
import anyio.lowlevel


class SystemClock:
    """The time of the machine, and waits on the running event loop."""

    def monotonic(self) -> float:
        """Return the system's monotonic time.

        Returns:
            The time, in seconds from an arbitrary start, which never
            decreases.
        """
        return time.monotonic()

    def wall(self) -> datetime:
        """Return the system's wall-clock time.

        Returns:
            The time, in UTC, as an aware `datetime`.
        """
        return datetime.now(UTC)

    async def wait_until(self, when: float) -> None:
        """Wait until the monotonic time is at least `when`.

        The wait is always a checkpoint. A timer of the event loop may fire a
        little before its time, so the wait sleeps again until the time has
        come.

        Args:
            when: A monotonic time, in seconds, as `monotonic` gives it.
        """
        await anyio.lowlevel.checkpoint()
        while True:
            remaining = when - time.monotonic()
            if remaining <= 0:
                return
            await anyio.sleep(remaining)

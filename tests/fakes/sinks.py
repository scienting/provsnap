# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An event sink that keeps the network's events in a list (ADR 0066)."""

from provsnap._net.events import NetEvent


class ListSink:
    """An `EventSink` that appends each event it is handed to a list."""

    def __init__(self) -> None:
        """Start with no events."""
        self._events: list[NetEvent] = []

    def __call__(self, event: NetEvent) -> None:
        """Keep one event.

        Args:
            event: The event.
        """
        self._events.append(event)

    @property
    def events(self) -> tuple[NetEvent, ...]:
        """Every event handed to the sink, in order."""
        return tuple(self._events)

    def of_kind[E: NetEvent](self, kind: type[E]) -> tuple[E, ...]:
        """Return the events of one class, in order.

        Args:
            kind: The class, such as `AttemptEvent`.

        Returns:
            The events of that class.
        """
        return tuple(event for event in self._events if isinstance(event, kind))

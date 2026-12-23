"""hare-core's overview stream: session.created, session.updated and session.closed.

    overview = OverviewBus()
    unsubscribe = overview.subscribe(connection.send_event)
    overview.emit(session_id, SessionCreatedEvent(summary=...))

The counterpart of a session's EventBus (hare_code.agent.events) for the whole daemon:
it numbers its own events (seq, from 1) and stamps their time. It carries wire events,
summaries only, so they go out as they are; a session's bus carries the agent's own
events, which core.wire translates. SessionRegistry owns them, and is the only one to emit:
one bus has every session, for local connections, and one more for each owner has theirs
(ADR 0014). A bus each, not a filter, so that no gap in seq tells of other people's sessions.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from hare_code.protocol.events import (
    EventParams,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
)

log = logging.getLogger(__name__)

type OverviewEvent = SessionCreatedEvent | SessionUpdatedEvent | SessionClosedEvent
type OverviewHandler = Callable[[EventParams], None]


def _now() -> datetime:
    return datetime.now(UTC)


class OverviewBus:
    """Fans each overview event out to every subscriber, in the order they subscribed.

    A subscriber that raises is logged and skipped, as on a session's EventBus.
    """

    def __init__(self, clock: Callable[[], datetime] = _now) -> None:
        self._clock = clock
        # Keyed by subscription, not by handler: the same handler may subscribe twice.
        self._handlers: dict[object, OverviewHandler] = {}
        self._seq = 0

    @property
    def last_seq(self) -> int:
        """seq of the last event emitted; 0 before the first."""
        return self._seq

    def subscribe(self, handler: OverviewHandler) -> Callable[[], None]:
        """Returns a function that unsubscribes; calling it twice is harmless."""
        key = object()
        self._handlers[key] = handler

        def unsubscribe() -> None:
            self._handlers.pop(key, None)

        return unsubscribe

    def emit(self, session_id: str, event: OverviewEvent) -> None:
        self._seq += 1
        params = EventParams(session_id=session_id, seq=self._seq, at=self._clock(), event=event)
        for handler in tuple(self._handlers.values()):  # a copy: handlers may unsubscribe meanwhile
            try:
                handler(params)
            except Exception:
                log.exception("overview handler failed", extra={"event": event.type})

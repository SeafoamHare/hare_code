"""EventForwarder: one per connection, the only thing that writes to it.

    forwarder = EventForwarder(writer, peer=peer)
    forwarder.send_line(response)                              # a reply, from the server
    sub = runner.subscribe(forwarder.follow("s-1"), since_seq=0)
    forwarder.add_subscription("s-1", sub.unsubscribe)         # ended when the connection is
    ...
    await forwarder.aclose()

Replies and events share one queue and one writer task, so lines never interleave and
leave the socket in the order they were queued. Queuing never waits: the agent emits
from inside its turn and must not be held up by a slow client. A client that falls
MAX_PENDING_LINES behind is dropped instead; it can reconnect and catch up with
session.subscribe's since_seq.

The forwarder also keeps every subscription made for its connection, and ends them all
when the connection ends however it ends: the client leaving, a write failing, the queue
overflowing, hare-core shutting down. EventBus never drops a handler on its own, so
without this a closed connection would keep receiving events forever.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable

from hare_code.agent.events import Record
from hare_code.agent.runner import REPLAY_BUFFER_EVENTS
from hare_code.core.wire import event_line, to_wire
from hare_code.protocol.events import EventParams

log = logging.getLogger(__name__)

# A subscription with since_seq=0 queues the whole replay buffer at once, while the turn
# may go on emitting; four times the buffer leaves room for both.
MAX_PENDING_LINES = 4 * REPLAY_BUFFER_EVENTS
# How long aclose waits for queued lines to reach a client that is still reading.
FLUSH_TIMEOUT_S = 1.0


class EventForwarder:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        *,
        peer: object = None,
        max_pending: int = MAX_PENDING_LINES,
    ) -> None:
        self._writer = writer
        self._peer = peer
        # None is the last item: it tells the writer task to stop.
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=max_pending)
        self._subscriptions: dict[str, Callable[[], None]] = {}
        self._closed = False
        self._task = asyncio.get_running_loop().create_task(
            self._write_lines(), name=f"EventForwarder {peer}"
        )

    @property
    def closed(self) -> bool:
        """True once nothing more will be sent: closing, dropped, or the link broke."""
        return self._closed

    @property
    def subscriptions(self) -> frozenset[str]:
        return frozenset(self._subscriptions)

    def send_line(self, line: bytes) -> None:
        """Queue one message (without its newline). Ignored once closed."""
        if self._closed:
            return
        try:
            self._queue.put_nowait(line)
        except asyncio.QueueFull:
            self._drop("the client reads too slowly to keep up")

    def send_event(self, params: EventParams) -> None:
        """Queue one event, cut if it is too long for a line the client could read."""
        line = event_line(params)
        if line is None:
            log.error(
                "event too long to send; skipping it",
                extra={
                    "session_id": params.session_id,
                    "seq": params.seq,
                    "event": params.event.type,
                },
            )
            return
        self.send_line(line)

    def follow(self, session_id: str) -> Callable[[Record], None]:
        """An EventBus handler that sends each record of `session_id` to this connection."""

        def forward(record: Record) -> None:
            self.send_event(to_wire(record, session_id))

        return forward

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        """Keep `unsubscribe` until the connection ends. A key subscribed again replaces
        the old subscription; once closed, the new one ends at once."""
        if self._closed:
            unsubscribe()
            return
        if (old := self._subscriptions.pop(key, None)) is not None:
            old()
        self._subscriptions[key] = unsubscribe

    def drop_subscription(self, key: str) -> bool:
        """End one subscription; False when there was none under `key`."""
        unsubscribe = self._subscriptions.pop(key, None)
        if unsubscribe is None:
            return False
        unsubscribe()
        return True

    async def aclose(self, flush_timeout: float = FLUSH_TIMEOUT_S) -> None:
        """End every subscription, write what is queued (within flush_timeout), close.

        Idempotent. A connection that was dropped or broke has nothing left to flush.
        """
        if not self._closed:
            self._stop("closing")
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(None)
        if not self._task.done():
            if self._writer.is_closing():
                self._task.cancel()
            else:
                await asyncio.wait({self._task}, timeout=flush_timeout)
                self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()

    async def _write_lines(self) -> None:
        try:
            while (line := await self._queue.get()) is not None:
                self._writer.write(line + b"\n")
                await self._writer.drain()
        except OSError as exc:  # not only ConnectionError: a socket timeout is an OSError too
            log.info("connection to %s lost while writing: %s", self._peer, exc)
            self._stop("write failed")
            self._writer.transport.abort()

    def _drop(self, why: str) -> None:
        log.warning("dropping the connection to %s: %s", self._peer, why)
        self._stop(why)
        # Abort, not close: close would wait to flush to a client that is not reading. The
        # connection's reader then sees EOF, and the server calls aclose.
        self._writer.transport.abort()

    def _stop(self, why: str) -> None:
        """No more sending, and no more events: end every subscription now."""
        self._closed = True
        subscriptions, self._subscriptions = self._subscriptions, {}
        for key, unsubscribe in subscriptions.items():
            try:
                unsubscribe()
            except Exception:
                log.exception("unsubscribe failed", extra={"key": key, "why": why})

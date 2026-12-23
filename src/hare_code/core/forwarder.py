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

What a client asks for can wait, unlike what the agent emits. So the server calls
wait_for_room before it handles the next request: a client that sends many requests at
once, each with a long replay, gets them answered as it reads instead of being dropped.

Some requests are answered later (answer_later), each by a task of its own. The end of the
connection does not end them: what a client asked for before it left is still done.

The forwarder also keeps every subscription made for its connection, and ends them all
when the connection ends however it ends: the client leaving, a write failing, the queue
overflowing, hare-core shutting down. EventBus never drops a handler on its own, so
without this a closed connection would keep receiving events forever.

One hook lets something watch what leaves: on_written(line) runs after each line is
written and drained. The server passes its LineTap there (docs/design/trace.md); the
forwarder does not know what it is, and a hook that raises is logged, never fatal.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from hare_code.agent.events import Record
from hare_code.agent.runner import REPLAY_BUFFER_EVENTS
from hare_code.core.wire import event_line, to_wire
from hare_code.protocol.envelope import JsonRpcResponse
from hare_code.protocol.events import EventParams
from hare_code.protocol.transport import LineWriter, as_line_writer

log = logging.getLogger(__name__)

# A request is handled with up to half of this still queued (wait_for_room). A subscription
# with since_seq=0 then queues the whole replay buffer at once, while turns may go on
# emitting; four times the buffer leaves room for all three.
MAX_PENDING_LINES = 4 * REPLAY_BUFFER_EVENTS
# How long aclose waits for queued lines to reach a client that is still reading.
FLUSH_TIMEOUT_S = 1.0


class EventForwarder:
    def __init__(
        self,
        writer: LineWriter | asyncio.StreamWriter,
        *,
        peer: object = None,
        name: str = "?",
        remote: bool = False,
        owner: str | None = None,
        max_pending: int = MAX_PENDING_LINES,
        on_written: Callable[[bytes], None] | None = None,
    ) -> None:
        """writer is the connection's sending half; an asyncio StreamWriter is taken as TCP.


        on_written hears each line (without its newline) once it is written and drained:
        the order it hears them in is the order they left. It must be quick."""
        self._writer = as_line_writer(writer)
        self._peer = peer
        self._name = name
        self._remote = remote
        self._owner = owner
        self._on_written = on_written
        # None is the last item: it tells the writer task to stop.
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=max_pending)
        self._room_limit = max_pending // 2
        self._room = asyncio.Event()  # set while at most _room_limit lines are queued
        self._room.set()
        self._subscriptions: dict[str, Callable[[], None]] = {}
        self._answering: set[asyncio.Task[None]] = set()  # kept, or they could be collected
        self._closed = False
        self._task = asyncio.get_running_loop().create_task(
            self._write_lines(), name=f"EventForwarder {peer}"
        )

    @property
    def name(self) -> str:
        return self._name

    @property
    def remote(self) -> bool:
        return self._remote

    @property
    def owner(self) -> str | None:
        return self._owner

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
            return
        if self._queue.qsize() > self._room_limit:
            self._room.clear()

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        """Send the response `reply` returns, once it does. It runs up to its first wait
        before this returns, so what it does at once comes before the next request."""

        async def answer() -> None:
            response = await reply
            if response is not None:
                self.send_line(response.model_dump_json().encode())

        task = asyncio.Task(answer(), loop=asyncio.get_running_loop(), eager_start=True)
        if not task.done():
            self._answering.add(task)
            task.add_done_callback(self._answering.discard)

    async def wait_for_room(self) -> None:
        """Until at most half the queue is waiting to be written, or nothing more will be."""
        await self._room.wait()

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

        Idempotent. A connection that was dropped or broke has nothing left to flush. A
        client that has stopped reading loses what is left: close() alone would wait for it
        without end, and hare-core could not shut down.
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
                if not self._task.done():
                    self._task.cancel()
                    self._writer.abort()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._writer.close()
        # The writer task is done, but its last lines may still be in the transport's buffer.
        abort = asyncio.get_running_loop().call_later(flush_timeout, self._writer.abort)
        try:
            with contextlib.suppress(OSError):
                await self._writer.wait_closed()
        finally:
            abort.cancel()

    async def _write_lines(self) -> None:
        try:
            while (line := await self._queue.get()) is not None:
                if self._queue.qsize() <= self._room_limit:
                    self._room.set()
                await self._writer.write_line(line)
                self._written(line)
        except OSError as exc:  # not only ConnectionError: a socket timeout is an OSError too
            log.info("connection to %s lost while writing: %s", self._peer, exc)
            self._stop("write failed")
            self._writer.abort()

    def _written(self, line: bytes) -> None:
        if self._on_written is None:
            return
        try:
            self._on_written(line)
        except Exception:
            # Whoever watches must not stop the writer: the connection would hang.
            log.exception("on_written failed", extra={"peer": str(self._peer)})

    def _drop(self, why: str) -> None:
        log.warning("dropping the connection to %s: %s", self._peer, why)
        self._stop(why)
        # Abort, not close: close would wait to flush to a client that is not reading. The
        # connection's reader then sees EOF, and the server calls aclose.
        self._writer.abort()

    def _stop(self, why: str) -> None:
        """No more sending, and no more events: end every subscription now."""
        self._closed = True
        self._room.set()  # nothing to wait for anymore
        subscriptions, self._subscriptions = self._subscriptions, {}
        for key, unsubscribe in subscriptions.items():
            try:
                unsubscribe()
            except Exception:
                log.exception("unsubscribe failed", extra={"key": key, "why": why})

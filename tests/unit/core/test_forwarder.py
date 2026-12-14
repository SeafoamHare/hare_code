"""EventForwarder: the one writer of a connection, and the owner of its subscriptions.

Each test talks to it over a real socket pair: the forwarder writes to one end, the test
reads the other end like a client would.
"""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from hare_code.agent.events import Record, ToolStarted, TurnStarted
from hare_code.agent.messages import ToolUseBlock
from hare_code.agent.runner import REPLAY_BUFFER_EVENTS
from hare_code.core.forwarder import MAX_PENDING_LINES, EventForwarder
from hare_code.core.wire import to_wire
from hare_code.protocol.events import EventNotification, TurnStartedEvent, parse_server_line
from hare_code.protocol.transport import MAX_LINE_BYTES

AT = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)


def record(seq: int) -> Record:
    return Record(seq=seq, at=AT, event=TurnStarted(turn=1, text=f"line {seq}"))


@dataclass
class Pair:
    forwarder: EventForwarder
    client: asyncio.StreamReader
    client_writer: asyncio.StreamWriter

    async def read_line(self) -> bytes:
        line = await asyncio.wait_for(self.client.readline(), timeout=2)
        assert line, "the connection was closed"
        return line

    async def read(self) -> dict[str, Any]:
        message: dict[str, Any] = json.loads(await self.read_line())
        return message

    async def at_eof(self) -> bool:
        return await asyncio.wait_for(self.client.read(), timeout=2) == b""


@dataclass
class Unsubscribed:
    calls: list[str] = field(default_factory=list)

    def __call__(self, key: str) -> Callable[[], None]:
        return lambda: self.calls.append(key)


async def make_pair(max_pending: int = MAX_PENDING_LINES) -> Pair:
    ours, theirs = socket.socketpair()
    _, writer = await asyncio.open_connection(sock=ours)
    client, client_writer = await asyncio.open_connection(sock=theirs, limit=MAX_LINE_BYTES)
    return Pair(EventForwarder(writer, peer="test", max_pending=max_pending), client, client_writer)


@pytest.fixture
async def pair() -> AsyncIterator[Pair]:
    p = await make_pair()
    yield p
    await p.forwarder.aclose()
    p.client_writer.close()


# ---- writing ----


async def test_responses_and_events_go_out_whole_and_in_order(pair: Pair) -> None:
    pair.forwarder.send_line(b'{"jsonrpc":"2.0","id":1,"result":{}}')
    pair.forwarder.follow("s-1")(record(1))
    pair.forwarder.send_line(b'{"jsonrpc":"2.0","id":2,"result":{}}')

    first, event, second = [await pair.read() for _ in range(3)]

    assert (first["id"], second["id"]) == (1, 2)
    assert event["method"] == "event"


async def test_follow_sends_what_to_wire_makes(pair: Pair) -> None:
    pair.forwarder.follow("s-1")(record(7))

    sent = parse_server_line(await pair.read_line())

    assert isinstance(sent, EventNotification)
    assert sent.params == to_wire(record(7), "s-1")
    assert sent.params.event == TurnStartedEvent(turn=1, text="line 7")


async def test_an_event_too_long_for_a_line_is_cut(pair: Pair) -> None:
    text = "x" * MAX_LINE_BYTES
    pair.forwarder.follow("s-1")(Record(seq=1, at=AT, event=TurnStarted(turn=1, text=text)))

    sent = parse_server_line(await pair.read_line())

    assert isinstance(sent, EventNotification)
    assert isinstance(sent.params.event, TurnStartedEvent)
    assert sent.params.event.truncated


async def test_an_event_that_cannot_be_cut_is_skipped_and_logged(
    pair: Pair, caplog: pytest.LogCaptureFixture
) -> None:
    call = ToolUseBlock(id="t" * MAX_LINE_BYTES, name="read_file", input={})
    follow = pair.forwarder.follow("s-1")

    follow(Record(seq=1, at=AT, event=ToolStarted(turn=1, call=call)))
    follow(record(2))

    assert (await pair.read())["params"]["seq"] == 2  # the gap in seq tells the client
    assert "too long to send" in caplog.text
    assert not pair.forwarder.closed


async def test_aclose_writes_what_is_queued_then_closes(pair: Pair) -> None:
    for seq in (1, 2, 3):
        pair.forwarder.follow("s-1")(record(seq))

    await pair.forwarder.aclose()

    assert [(await pair.read())["params"]["seq"] for _ in range(3)] == [1, 2, 3]
    assert await pair.at_eof()


async def test_nothing_is_sent_after_aclose(pair: Pair) -> None:
    await pair.forwarder.aclose()
    pair.forwarder.send_line(b"{}")  # an event emitted just after the client left: ignored
    pair.forwarder.follow("s-1")(record(1))
    await pair.forwarder.aclose()  # twice is harmless
    assert await pair.at_eof()


async def test_a_client_that_went_away_does_not_raise(pair: Pair) -> None:
    pair.client_writer.close()
    await asyncio.sleep(0.01)
    for seq in range(1, 200):  # enough to hit the broken pipe
        pair.forwarder.follow("s-1")(record(seq))
        await asyncio.sleep(0)
    await pair.forwarder.aclose()  # no OSError escapes


# ---- a client too slow to keep up ----


async def test_a_full_queue_drops_the_connection_and_its_subscriptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pair = await make_pair(max_pending=3)
    unsubscribed = Unsubscribed()
    pair.forwarder.add_subscription("s-1", unsubscribed("s-1"))
    pair.forwarder.add_subscription("core", unsubscribed("core"))
    follow = pair.forwarder.follow("s-1")

    with caplog.at_level(logging.WARNING):
        for seq in range(1, 6):  # no await: the writer task gets no chance to drain
            follow(record(seq))

    assert sorted(unsubscribed.calls) == ["core", "s-1"]  # the agent stops sending at once
    assert pair.forwarder.closed
    assert "too slow" in caplog.text
    await asyncio.wait_for(pair.forwarder.aclose(), timeout=0.5)  # no flush to wait for
    pair.client_writer.close()


def test_a_full_replay_fits_on_top_of_a_backlog_that_has_room() -> None:
    # The server handles a request with up to half the queue waiting, and a
    # session.subscribe with since_seq=0 then queues the whole replay buffer and a reply.
    assert MAX_PENDING_LINES // 2 + REPLAY_BUFFER_EVENTS + 1 < MAX_PENDING_LINES


async def test_there_is_room_until_the_queue_is_over_half_full() -> None:
    pair = await make_pair(max_pending=4)
    big = b"x" * 4_000_000  # more than the socket buffers hold: the writer stops on it
    pair.forwarder.send_line(big)
    await asyncio.sleep(0.01)  # the writer has taken it off the queue

    for _ in range(2):
        pair.forwarder.send_line(b"{}")
    await asyncio.wait_for(pair.forwarder.wait_for_room(), timeout=0.5)

    pair.forwarder.send_line(b"{}")
    waiting = asyncio.create_task(pair.forwarder.wait_for_room())
    await asyncio.sleep(0.05)
    assert not waiting.done()

    await pair.client.readexactly(len(big))  # the client reads again
    await asyncio.wait_for(waiting, timeout=2)
    await pair.forwarder.aclose()
    pair.client_writer.close()


async def test_waiting_for_room_ends_when_the_connection_is_dropped() -> None:
    pair = await make_pair(max_pending=2)
    pair.forwarder.send_line(b"x" * 4_000_000)
    await asyncio.sleep(0.01)
    for _ in range(2):
        pair.forwarder.send_line(b"{}")
    waiting = asyncio.create_task(pair.forwarder.wait_for_room())
    await asyncio.sleep(0.01)
    assert not waiting.done()

    pair.forwarder.send_line(b"{}")  # one too many: dropped

    await asyncio.wait_for(waiting, timeout=0.5)
    assert pair.forwarder.closed
    await pair.forwarder.aclose()
    pair.client_writer.close()


@pytest.mark.parametrize("size", [100_000, 4_000_000], ids=["last-bytes", "writer-stuck"])
async def test_aclose_does_not_wait_for_a_client_that_stopped_reading(size: int) -> None:
    """Otherwise one such client would keep hare-core from shutting down."""
    pair = await make_pair()
    pair.client_writer.transport.pause_reading()  # type: ignore[attr-defined]
    pair.forwarder.send_line(b"x" * size)
    pair.forwarder.send_line(b"{}")

    await asyncio.wait_for(pair.forwarder.aclose(flush_timeout=0.1), timeout=2)

    pair.client_writer.close()


# ---- subscriptions ----


async def test_aclose_ends_every_subscription(pair: Pair) -> None:
    unsubscribed = Unsubscribed()
    pair.forwarder.add_subscription("s-1", unsubscribed("s-1"))
    pair.forwarder.add_subscription("s-2", unsubscribed("s-2"))

    await pair.forwarder.aclose()

    assert sorted(unsubscribed.calls) == ["s-1", "s-2"]
    assert pair.forwarder.subscriptions == frozenset()


async def test_subscribing_again_replaces_the_old_subscription(pair: Pair) -> None:
    unsubscribed = Unsubscribed()
    pair.forwarder.add_subscription("s-1", unsubscribed("old"))
    pair.forwarder.add_subscription("s-1", unsubscribed("new"))

    assert unsubscribed.calls == ["old"]
    assert pair.forwarder.subscriptions == frozenset({"s-1"})


async def test_drop_subscription(pair: Pair) -> None:
    unsubscribed = Unsubscribed()
    pair.forwarder.add_subscription("s-1", unsubscribed("s-1"))

    assert pair.forwarder.drop_subscription("s-1")
    assert not pair.forwarder.drop_subscription("s-1")
    assert unsubscribed.calls == ["s-1"]


async def test_a_subscription_added_after_close_ends_at_once(pair: Pair) -> None:
    # A subscribe handler still running when the client left must not leave a subscription.
    await pair.forwarder.aclose()
    unsubscribed = Unsubscribed()

    pair.forwarder.add_subscription("s-1", unsubscribed("s-1"))

    assert unsubscribed.calls == ["s-1"]
    assert pair.forwarder.subscriptions == frozenset()


# ---- on_written ----


async def test_on_written_hears_every_line_in_the_order_it_left() -> None:
    heard: list[bytes] = []
    ours, theirs = socket.socketpair()
    _, writer = await asyncio.open_connection(sock=ours)
    client, client_writer = await asyncio.open_connection(sock=theirs, limit=MAX_LINE_BYTES)
    forwarder = EventForwarder(writer, peer="test", on_written=heard.append)

    forwarder.send_line(b'{"jsonrpc":"2.0","id":1,"result":{}}')
    forwarder.follow("s-1")(record(1))
    forwarder.send_line(b'{"jsonrpc":"2.0","id":2,"result":{}}')
    received = [await asyncio.wait_for(client.readline(), timeout=2) for _ in range(3)]
    await forwarder.aclose()
    client_writer.close()

    assert heard == [line.rstrip(b"\n") for line in received]


async def test_an_on_written_that_raises_does_not_stop_the_writer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(line: bytes) -> None:
        raise RuntimeError("watcher bug")

    ours, theirs = socket.socketpair()
    _, writer = await asyncio.open_connection(sock=ours)
    client, client_writer = await asyncio.open_connection(sock=theirs, limit=MAX_LINE_BYTES)
    forwarder = EventForwarder(writer, peer="test", on_written=broken)

    forwarder.send_line(b'{"jsonrpc":"2.0","id":1,"result":{}}')
    forwarder.send_line(b'{"jsonrpc":"2.0","id":2,"result":{}}')
    lines = [await asyncio.wait_for(client.readline(), timeout=2) for _ in range(2)]
    await forwarder.aclose()
    client_writer.close()

    assert [json.loads(line)["id"] for line in lines] == [1, 2]
    assert "on_written failed" in caplog.text

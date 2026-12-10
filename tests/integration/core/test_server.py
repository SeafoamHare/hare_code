"""SocketServer over a real TCP connection on an ephemeral port."""

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from hare_code.agent.events import Record, TurnStarted
from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.envelope import PARSE_ERROR
from hare_code.protocol.transport import MAX_LINE_BYTES

_PING_HEAD = b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"'


async def read_message(reader: asyncio.StreamReader) -> dict[str, Any]:
    line = await asyncio.wait_for(reader.readline(), timeout=2)
    message: dict[str, Any] = json.loads(line)
    return message


def padded_ping(total_bytes: int) -> bytes:
    """A valid core.ping request padded with spaces to exactly `total_bytes`, newline included."""
    return _PING_HEAD + b" " * (total_bytes - len(_PING_HEAD) - 2) + b"}\n"


async def test_one_line_per_message_in_order(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    try:
        writer.write(
            b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}\n'
            b"\n"  # blank lines are ignored
            b"{not json\n"  # a bad line answers with an error, the connection stays open
            b'{"jsonrpc": "2.0", "id": 2, "method": "core.ping"}\n'
        )
        await writer.drain()

        first, second, third = [await read_message(reader) for _ in range(3)]
    finally:
        writer.close()
        await writer.wait_closed()

    assert first["id"] == 1
    assert set(first["result"]) == {"server_version", "uptime_ms"}
    assert second == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": PARSE_ERROR, "message": "Parse error", "data": None},
    }
    assert third["id"] == 2
    assert "result" in third


async def test_notification_writes_no_line(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    try:
        writer.write(
            b'{"jsonrpc": "2.0", "method": "core.ping"}\n'  # notification: no reply at all
            b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}\n'
        )
        await writer.drain()

        first = await read_message(reader)
    finally:
        writer.close()
        await writer.wait_closed()

    # Had the notification been answered, its reply would have come first.
    assert first["id"] == 1
    assert "result" in first


async def test_line_at_the_limit_is_answered(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    try:
        writer.write(padded_ping(MAX_LINE_BYTES))
        await writer.drain()

        reply = await read_message(reader)
    finally:
        writer.close()
        await writer.wait_closed()

    assert reply["id"] == 1
    assert "result" in reply


async def test_oversized_line_drops_only_that_connection(
    agent_server: SocketServer, caplog: pytest.LogCaptureFixture
) -> None:
    # Past the limit the server cannot find where the message ends, so it cannot answer
    # it or trust anything after it on this connection: it hangs up without a reply.
    caplog.set_level(logging.WARNING, logger="hare_code.core.server")
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    try:
        with contextlib.suppress(ConnectionError):  # it may hang up before we finish sending
            writer.write(padded_ping(MAX_LINE_BYTES * 2))
            await writer.drain()
        try:
            received = await asyncio.wait_for(reader.read(), timeout=2)
        except ConnectionError:
            received = b""  # closed with our bytes still unread: the peer sees a reset, not EOF
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()

    assert received == b""
    # Hung up on purpose (server.py catches the overrun), not by an exception escaping the
    # connection task, which would drop the link just the same but leave no explanation.
    assert any("exceeds the read limit" in r.getMessage() for r in caplog.records)

    # The server itself is unaffected: a new connection is answered as usual.
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    try:
        writer.write(b'{"jsonrpc": "2.0", "id": 2, "method": "core.ping"}\n')
        await writer.drain()
        after = await read_message(reader)
    finally:
        writer.close()
        await writer.wait_closed()

    assert after["id"] == 2
    assert "result" in after


async def test_client_disconnect_closes_cleanly(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), timeout=2) == b""
    writer.close()
    await writer.wait_closed()


async def test_events_from_a_handler_reach_the_client_and_end_with_the_connection() -> None:
    unsubscribed = asyncio.Event()

    async def watch(_: PingCommand, connection: Connection) -> PongResult:
        # What session.subscribe will do: follow a session, and keep the subscription.
        connection.add_subscription("s-1", unsubscribed.set)
        at = datetime(2026, 12, 10, tzinfo=UTC)
        connection.follow("s-1")(Record(seq=1, at=at, event=TurnStarted(turn=1, text="hi")))
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register("test.watch", PingCommand, watch)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b'{"jsonrpc": "2.0", "id": 1, "method": "test.watch"}\n')

        event, response = await read_message(reader), await read_message(reader)
        assert event["method"] == "event"
        assert event["params"]["session_id"] == "s-1"
        assert response["id"] == 1

        writer.close()  # the client leaves: its subscription must end with it
        await asyncio.wait_for(unsubscribed.wait(), timeout=2)
    finally:
        await server.close()

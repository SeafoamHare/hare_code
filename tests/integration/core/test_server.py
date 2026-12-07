"""SocketServer over a real TCP connection on an ephemeral port."""

import asyncio
import contextlib
import json
import logging
from typing import Any

import pytest

from hare_code.core.server import SocketServer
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

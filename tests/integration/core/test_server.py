"""SocketServer over a real TCP connection on an ephemeral port."""

import asyncio
import json
from typing import Any

from hare_code.core.server import SocketServer
from hare_code.protocol.envelope import PARSE_ERROR


async def read_message(reader: asyncio.StreamReader) -> dict[str, Any]:
    line = await asyncio.wait_for(reader.readline(), timeout=2)
    message: dict[str, Any] = json.loads(line)
    return message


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


async def test_client_disconnect_closes_cleanly(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), timeout=2) == b""
    writer.close()
    await writer.wait_closed()

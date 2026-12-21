"""JSON-RPC over WebSocket: the limits and endings test_server.py checks for TCP lines.

A turn, its events and a replay over WebSocket are in test_session_methods.py.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.frames import CloseCode

from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.rpc_client import AgentUnavailable, RpcClient

PING = b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}'


def padded_ping(total_bytes: int) -> bytes:
    """A valid core.ping request padded with spaces to exactly `total_bytes`."""
    return PING[:-1] + b" " * (total_bytes - len(PING)) + b"}"


@pytest.fixture
async def ws(agent_server: SocketServer) -> AsyncIterator[ClientConnection]:
    """A bare WebSocket client of agent_server: no RpcClient, and no size limit of its own."""
    url = f"ws://127.0.0.1:{agent_server.ws_port}"
    async with ws_connect(url, max_size=None, proxy=None) as connection:
        yield connection


async def receive(ws: ClientConnection) -> dict[str, Any]:
    message: dict[str, Any] = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
    return message


async def test_one_text_message_per_message(ws: ClientConnection) -> None:
    await ws.send(PING.decode())

    reply = await receive(ws)

    assert reply["id"] == 1
    assert reply["result"]["server_version"]


async def test_a_message_as_long_as_the_limit_is_read(ws: ClientConnection) -> None:
    await ws.send(padded_ping(MAX_LINE_BYTES).decode())

    assert (await receive(ws))["id"] == 1


async def test_a_message_past_the_limit_closes_the_connection(ws: ClientConnection) -> None:
    await ws.send(padded_ping(MAX_LINE_BYTES + 1).decode())

    with pytest.raises(ConnectionClosed) as caught:
        await asyncio.wait_for(ws.recv(), timeout=2)
    assert caught.value.rcvd is not None
    assert caught.value.rcvd.code == CloseCode.MESSAGE_TOO_BIG


async def test_the_client_drops_a_reply_past_the_limit() -> None:
    """The other direction: an agent that sends too much loses the connection."""
    seen: list[int | None] = []

    async def oversized_agent(connection: ServerConnection) -> None:
        await connection.recv()
        await connection.send("{" + " " * MAX_LINE_BYTES + "}")
        await connection.wait_closed()
        seen.append(connection.close_code)

    async with serve(oversized_agent, "127.0.0.1", 0) as agent:
        port = next(iter(agent.sockets)).getsockname()[1]
        async with await RpcClient.connect("", 0, url=f"ws://127.0.0.1:{port}") as client:
            with pytest.raises(AgentUnavailable, match="connection lost"):
                await client.call(PingCommand.METHOD, PingCommand(), PongResult, timeout=2)

    assert seen == [CloseCode.MESSAGE_TOO_BIG]


async def test_a_connection_that_does_not_open_with_an_object_is_closed(
    ws: ClientConnection,
) -> None:
    await ws.send("hello")

    assert (await receive(ws))["error"]["code"] == -32700  # parse error, as on TCP
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), timeout=2)


async def test_closing_the_server_closes_an_idle_websocket_connection() -> None:
    table = DispatchTable()

    async def ping(_: PingCommand, __: Connection) -> PongResult:
        return PongResult(server_version="x", uptime_ms=0)

    table.register("core.ping", PingCommand, ping)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    await server.start_websocket("127.0.0.1", 0)
    client = await RpcClient.connect("", 0, url=f"ws://127.0.0.1:{server.ws_port}")
    try:
        await client.call(PingCommand.METHOD, PingCommand(), PongResult)

        await asyncio.wait_for(server.close(grace=1.0), timeout=5)

        assert await asyncio.wait_for(client.wait_closed(), timeout=2) == "was closed by the agent"
    finally:
        await client.close()


async def test_websocket_needs_the_tcp_listener_first() -> None:
    server = SocketServer(Dispatcher(DispatchTable()), port=0)

    with pytest.raises(RuntimeError, match="start"):
        await server.start_websocket("127.0.0.1", 0)

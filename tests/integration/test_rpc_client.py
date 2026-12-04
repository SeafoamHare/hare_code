"""RpcClient: one ClientError subclass for each way a call can fail."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

import pytest

from hare_code.core.server import SocketServer
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.envelope import METHOD_NOT_FOUND
from hare_code.rpc_client import (
    AgentTimeout,
    AgentUnavailable,
    ProtocolError,
    RpcCallError,
    RpcClient,
)


@contextlib.asynccontextmanager
async def fake_agent(reply: bytes | None, *, hang: bool = False) -> AsyncIterator[int]:
    """An agent that reads one request, then sends `reply`, hangs, or (reply=None) hangs up."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        if hang:
            await reader.read()  # until the client gives up and disconnects
        elif reply is not None:
            writer.write(reply)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield int(server.sockets[0].getsockname()[1])


async def ping(port: int, timeout: float = 2.0) -> PongResult:
    async with await RpcClient.connect("127.0.0.1", port) as client:
        return await client.call(PingCommand.METHOD, PingCommand(), PongResult, timeout)


# ---- against the real agent


async def test_ping(agent_server: SocketServer) -> None:
    pong = await ping(agent_server.port)
    assert pong.uptime_ms >= 0


async def test_several_calls_on_one_connection(agent_server: SocketServer) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        for _ in range(3):
            await client.call(PingCommand.METHOD, PingCommand(), PongResult)


async def test_agent_error_becomes_rpc_call_error(agent_server: SocketServer) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        with pytest.raises(RpcCallError) as exc_info:
            await client.call("core.nope", PingCommand(), PongResult)
    assert exc_info.value.error.code == METHOD_NOT_FOUND


# ---- transport failures


async def test_no_agent_listening(free_port: Callable[[], int]) -> None:
    with pytest.raises(AgentUnavailable, match="is hare-core running"):
        await RpcClient.connect("127.0.0.1", free_port())


async def test_agent_hangs_up_without_reply() -> None:
    async with fake_agent(None) as port:
        with pytest.raises(AgentUnavailable, match="closed the connection"):
            await ping(port)


async def test_agent_never_replies() -> None:
    async with fake_agent(None, hang=True) as port:
        with pytest.raises(AgentTimeout):
            await ping(port, timeout=0.1)


# ---- replies that break the protocol


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(b"not json\n", id="not-json"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 99, "result": {}}\n', id="wrong-id"),
        pytest.param(
            b'{"jsonrpc": "2.0", "id": 1, "result": {"version": "0.0.1"}}\n',
            id="result-shape-mismatch",
        ),
    ],
)
async def test_bad_reply_is_protocol_error(reply: bytes) -> None:
    async with fake_agent(reply) as port:
        with pytest.raises(ProtocolError):
            await ping(port)

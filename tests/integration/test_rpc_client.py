"""RpcClient: one ClientError subclass for each way a call can fail."""

import asyncio
import contextlib
import errno
from collections.abc import AsyncIterator, Callable

import pytest

from hare_code.core.dispatch import Dispatcher, DispatchTable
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


SLOW = "test.slow"


@contextlib.asynccontextmanager
async def slow_agent(delay: float) -> AsyncIterator[int]:
    """The real agent server with one method, test.slow, that answers after `delay` seconds."""

    async def slow(_: PingCommand) -> PongResult:
        await asyncio.sleep(delay)
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register(SLOW, PingCommand, slow)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    try:
        yield server.port
    finally:
        await server.close()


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


async def test_agent_error_keeps_the_connection_usable(agent_server: SocketServer) -> None:
    # An error reply still answers the call it belongs to: nothing is out of sync.
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        with pytest.raises(RpcCallError):
            await client.call("core.nope", PingCommand(), PongResult)
        await client.call(PingCommand.METHOD, PingCommand(), PongResult)


# ---- a failed call leaves no stale reply behind for the next one


async def test_call_after_timeout_fails_fast_instead_of_reading_the_stale_reply() -> None:
    async with slow_agent(0.2) as port, await RpcClient.connect("127.0.0.1", port) as client:
        with pytest.raises(AgentTimeout):
            await client.call(SLOW, PingCommand(), PongResult, timeout=0.05)
        # The first call's reply arrives later; it must not be read as this call's reply.
        with pytest.raises(AgentUnavailable, match="reconnect"):
            await client.call(SLOW, PingCommand(), PongResult, timeout=1.0)


async def test_call_after_cancel_fails_fast() -> None:
    async with slow_agent(0.2) as port, await RpcClient.connect("127.0.0.1", port) as client:
        task = asyncio.create_task(client.call(SLOW, PingCommand(), PongResult))
        await asyncio.sleep(0.05)  # the request is out, its reply is not
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(AgentUnavailable, match="reconnect"):
            await client.call(SLOW, PingCommand(), PongResult, timeout=1.0)


async def test_call_after_out_of_sync_reply_fails_fast() -> None:
    wrong_id = b'{"jsonrpc": "2.0", "id": 99, "result": {}}\n'
    async with fake_agent(wrong_id) as port, await RpcClient.connect("127.0.0.1", port) as client:
        with pytest.raises(ProtocolError):
            await client.call(PingCommand.METHOD, PingCommand(), PongResult)
        with pytest.raises(AgentUnavailable, match="reconnect"):
            await client.call(PingCommand.METHOD, PingCommand(), PongResult)


# ---- transport failures


async def test_no_agent_listening(free_port: Callable[[], int]) -> None:
    with pytest.raises(AgentUnavailable, match="is hare-core running"):
        await RpcClient.connect("127.0.0.1", free_port())


async def test_agent_hangs_up_without_reply() -> None:
    async with fake_agent(None) as port:
        with pytest.raises(AgentUnavailable, match="closed the connection"):
            await ping(port)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError(errno.EHOSTUNREACH, "No route to host"), id="ehostunreach"),
        # A TimeoutError subclass: must not be mistaken for the call's own timeout.
        pytest.param(TimeoutError(errno.ETIMEDOUT, "Operation timed out"), id="etimedout"),
    ],
)
async def test_socket_error_mid_call_is_agent_unavailable(error: OSError) -> None:
    async with fake_agent(None, hang=True) as port:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        reader = asyncio.StreamReader()
        reader.set_exception(error)
        async with RpcClient(reader, writer) as client:
            with pytest.raises(AgentUnavailable, match="connection lost"):
                await client.call(PingCommand.METHOD, PingCommand(), PongResult)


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

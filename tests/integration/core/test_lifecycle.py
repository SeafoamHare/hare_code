"""hare-core's lifecycle over real TCP: graceful shutdown and a clear duplicate-start error."""

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator, Callable

import pytest

from hare_code.config import Config
from hare_code.core.app import AlreadyRunning, build_dispatcher, serve
from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import PingCommand, PongResult

SLOW = b'{"jsonrpc": "2.0", "id": 1, "method": "test.slow"}\n'


@pytest.fixture
async def slow_server() -> AsyncIterator[tuple[SocketServer, asyncio.Event]]:
    """A server whose `test.slow` method answers only once the yielded event is set."""
    release = asyncio.Event()

    async def slow(_: PingCommand, __: Connection) -> PongResult:
        await release.wait()
        return PongResult(server_version="test", uptime_ms=0)

    table = DispatchTable()
    table.register("test.slow", PingCommand, slow)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    yield server, release
    await server.close()


async def wait_until_busy(server: SocketServer) -> None:
    async with asyncio.timeout(2):
        while not server._busy:
            await asyncio.sleep(0.01)


async def test_close_drops_idle_connections_at_once(agent_server: SocketServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)

    async with asyncio.timeout(1):
        await agent_server.close(grace=30)
        assert await reader.read() == b""  # EOF, not a hang
    writer.close()


@pytest.mark.parametrize("yields", range(5))
async def test_close_ends_a_connection_accepted_at_shutdown_time(yields: int) -> None:
    """A client connecting just as close() runs gets EOF or a reset, never silence.

    asyncio accepts a socket in one callback and attaches its transport in a task that
    runs a loop iteration later; closing the server in between used to orphan the socket.
    A blocking connect puts the connection in the kernel's backlog, then each `yields`
    lets the loop advance one step before close(), so the sweep hits every stage: still
    in the backlog (reset), accepted but not attached (the old hang), and fully handled.
    """
    loop = asyncio.get_running_loop()
    for _ in range(10):
        sessions = SessionRegistry(Config(session_dir=None, log_dir=None))
        server = SocketServer(build_dispatcher(sessions), port=0)
        await server.start()
        with socket.create_connection(("127.0.0.1", server.port)) as client:
            client.setblocking(False)
            for _ in range(yields):
                await asyncio.sleep(0)

            async with asyncio.timeout(1):
                await server.close(grace=30)
                with contextlib.suppress(ConnectionResetError):
                    assert await loop.sock_recv(client, 1) == b""


async def test_close_lets_an_in_flight_request_finish(
    slow_server: tuple[SocketServer, asyncio.Event],
) -> None:
    server, release = slow_server
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(SLOW)
    await writer.drain()
    await wait_until_busy(server)

    closing = asyncio.create_task(server.close(grace=5))
    await asyncio.sleep(0.05)
    assert not closing.done()  # waiting for the request
    release.set()

    reply = json.loads(await asyncio.wait_for(reader.readline(), timeout=2))
    assert reply["id"] == 1
    assert "result" in reply
    await asyncio.wait_for(closing, timeout=2)
    assert await reader.read() == b""
    writer.close()


async def test_close_gives_up_after_the_grace_period(
    slow_server: tuple[SocketServer, asyncio.Event],
) -> None:
    server, _ = slow_server
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(SLOW)
    await writer.drain()
    await wait_until_busy(server)

    await asyncio.wait_for(server.close(grace=0.1), timeout=2)

    assert await reader.read() == b""  # closed without a reply
    writer.close()


async def test_closed_server_refuses_new_connections(agent_server: SocketServer) -> None:
    port = agent_server.port
    await agent_server.close()

    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_serve_returns_once_stopped(free_port: Callable[[], int]) -> None:
    port = free_port()
    stop = asyncio.Event()
    serving = asyncio.create_task(serve(Config(port=port, log_dir=None), stop, grace=1))
    async with asyncio.timeout(2):
        while True:
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            await asyncio.sleep(0.01)

    stop.set()

    await asyncio.wait_for(serving, timeout=2)


async def test_second_hare_core_says_one_is_already_running(agent_server: SocketServer) -> None:
    config = Config(port=agent_server.port, log_dir=None)

    with pytest.raises(AlreadyRunning, match=r"hare-core .* is already running on .*--port"):
        await serve(config, asyncio.Event())


async def test_port_held_by_something_else_is_named_as_such() -> None:
    async def hang_up(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    other = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = other.sockets[0].getsockname()[1]
    try:
        with pytest.raises(AlreadyRunning, match=r"another program.*lsof"):
            await serve(Config(port=port, log_dir=None), asyncio.Event())
    finally:
        other.close()
        await other.wait_closed()

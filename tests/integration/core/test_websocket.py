"""JSON-RPC over WebSocket: the limits and endings test_server.py checks for TCP lines,
and the handshake's checks (core.auth: the token and Origin).

A turn, its events and a replay over WebSocket are in test_session_methods.py.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any, Literal

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.frames import CloseCode

from hare_code.core.auth import TokenSet, WsGate, hash_token, new_token
from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable
from hare_code.core.server import Peer, SocketServer
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.transport import MAX_LINE_BYTES, WsEndpoint
from hare_code.rpc_client import AccessDenied, AgentUnavailable, RpcClient

PING = b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}'


def padded_ping(total_bytes: int) -> bytes:
    """A valid core.ping request padded with spaces to exactly `total_bytes`."""
    return PING[:-1] + b" " * (total_bytes - len(PING)) + b"}"


@pytest.fixture
async def ws(ws_endpoint: WsEndpoint) -> AsyncIterator[ClientConnection]:
    """A bare WebSocket client of agent_server: no RpcClient, and no size limit of its own."""
    async with ws_connect(
        ws_endpoint.url,
        max_size=None,
        proxy=None,
        additional_headers={"Authorization": f"Bearer {ws_endpoint.token}"},
    ) as connection:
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
        url = f"ws://127.0.0.1:{port}"
        async with await RpcClient.connect("", 0, ws=WsEndpoint(url)) as client:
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
    client = await RpcClient.connect("", 0, ws=WsEndpoint(f"ws://127.0.0.1:{server.ws_port}"))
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


# ---- the handshake: token and Origin ----

TOKEN = new_token()
WRONG = new_token()


class Spy:
    """A Dispatcher that remembers every line that reached it, and, through SpyTap, every
    connection the tap heard open."""

    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self.opened: list[Peer] = []
        self.connections: list[Connection] = []
        table = DispatchTable()

        async def ping(_: PingCommand, __: Connection) -> PongResult:
            return PongResult(server_version="x", uptime_ms=0)

        table.register("core.ping", PingCommand, ping)
        self._dispatcher = Dispatcher(table)

    async def handle_line(self, line: bytes, connection: Connection) -> bytes | None:
        self.lines.append(line)
        self.connections.append(connection)
        return await self._dispatcher.handle_line(line, connection)


class SpyTap:
    def __init__(self, spy: Spy) -> None:
        self._spy = spy

    def opened(self, conn: str, peer: Peer) -> None:
        self._spy.opened.append(peer)

    def line(self, conn: str, direction: Literal["in", "out"], line: bytes) -> None:
        self._spy.lines.append(line)

    def closed(self, conn: str) -> None:
        pass


@pytest.fixture
def spy() -> Spy:
    return Spy()


@pytest.fixture
async def guarded(spy: Spy) -> AsyncIterator[SocketServer]:
    """A server whose WebSocket wants TOKEN and allows one Origin; spy sees what gets in."""
    server = SocketServer(spy, port=0, tap=SpyTap(spy))  # type: ignore[arg-type]
    await server.start()
    gate = WsGate(TokenSet([hash_token(TOKEN)]), ["https://hare.example"])
    await server.start_websocket("127.0.0.1", 0, gate)
    yield server
    await server.close()


def url_of(server: SocketServer) -> str:
    return f"ws://127.0.0.1:{server.ws_port}"


async def handshake_status(server: SocketServer, headers: dict[str, str]) -> int:
    """The HTTP status the server answers a handshake with these headers."""
    with pytest.raises(InvalidStatus) as caught:
        async with ws_connect(url_of(server), proxy=None, additional_headers=headers):
            pass
    return caught.value.response.status_code


@pytest.fixture
def all_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Every log record at DEBUG, websockets' included (its loggers stay at INFO)."""
    caplog.set_level(logging.DEBUG)
    yield caplog


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-token"),
        pytest.param({"Authorization": f"Bearer {WRONG}"}, id="wrong-token"),
        pytest.param({"Authorization": f"Basic {TOKEN}"}, id="not-bearer"),
    ],
)
async def test_a_handshake_without_the_token_gets_401_and_reaches_nothing(
    guarded: SocketServer, spy: Spy, headers: dict[str, str], all_logs: pytest.LogCaptureFixture
) -> None:
    assert await handshake_status(guarded, headers) == 401

    assert spy.lines == []
    assert spy.opened == []
    assert "refused a WebSocket handshake" in all_logs.text
    assert TOKEN not in all_logs.text
    assert WRONG not in all_logs.text


async def test_an_empty_token_set_refuses_every_handshake(spy: Spy) -> None:
    server = SocketServer(spy, port=0, tap=SpyTap(spy))  # type: ignore[arg-type]
    await server.start()
    await server.start_websocket("127.0.0.1", 0, WsGate(TokenSet([])))
    try:
        status = await handshake_status(server, {"Authorization": f"Bearer {TOKEN}"})
    finally:
        await server.close()

    assert status == 401
    assert spy.lines == []


async def test_an_origin_not_allowed_gets_403_even_with_the_token(
    guarded: SocketServer, spy: Spy
) -> None:
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"}

    assert await handshake_status(guarded, headers) == 403
    assert spy.lines == []


async def test_without_tokens_a_browser_is_still_refused(spy: Spy) -> None:
    server = SocketServer(spy, port=0, tap=SpyTap(spy))  # type: ignore[arg-type]
    await server.start()
    await server.start_websocket("127.0.0.1", 0)  # no gate: no token, no Origin allowed
    try:
        status = await handshake_status(server, {"Origin": "http://localhost:3000"})
    finally:
        await server.close()

    assert status == 403
    assert spy.lines == []


async def test_the_token_lets_the_connection_in_as_its_principal(
    guarded: SocketServer, spy: Spy, all_logs: pytest.LogCaptureFixture
) -> None:
    ws = WsEndpoint(url_of(guarded), token=TOKEN)
    async with await RpcClient.connect("", 0, ws=ws) as client:
        await client.call(PingCommand.METHOD, PingCommand(), PongResult)

    principal = hash_token(TOKEN)[:8]
    assert [(peer.transport, peer.principal) for peer in spy.opened] == [("ws", principal)]
    assert f"as {principal}" in all_logs.text
    # websockets logs the handshake's headers at DEBUG: neither end may let it.
    assert TOKEN not in all_logs.text
    assert "Authorization" not in all_logs.text


async def test_a_named_token_s_connection_has_its_owner(
    spy: Spy, all_logs: pytest.LogCaptureFixture
) -> None:
    server = SocketServer(spy, port=0, tap=SpyTap(spy))  # type: ignore[arg-type]
    await server.start()
    gate = WsGate(TokenSet({hash_token(TOKEN): "amy"}))
    await server.start_websocket("127.0.0.1", 0, gate)
    try:
        ws = WsEndpoint(url_of(server), token=TOKEN)
        async with await RpcClient.connect("", 0, ws=ws) as client:
            await client.call(PingCommand.METHOD, PingCommand(), PongResult)
    finally:
        await server.close()

    assert [peer.owner for peer in spy.opened] == ["amy"]
    assert [c.owner for c in spy.connections] == ["amy"]
    assert f"as amy ({hash_token(TOKEN)[:8]})" in all_logs.text


async def test_without_tokens_or_over_tcp_a_connection_has_no_owner(spy: Spy) -> None:
    server = SocketServer(spy, port=0, tap=SpyTap(spy))  # type: ignore[arg-type]
    await server.start()
    await server.start_websocket("127.0.0.1", 0)
    try:
        for ws in (WsEndpoint(url_of(server)), None):
            async with await RpcClient.connect("127.0.0.1", server.port, ws=ws) as client:
                await client.call(PingCommand.METHOD, PingCommand(), PongResult)
    finally:
        await server.close()

    assert [(c.remote, c.owner) for c in spy.connections] == [(True, None), (False, None)]


async def test_an_allowed_origin_with_the_token_gets_in(guarded: SocketServer) -> None:
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": "https://hare.example"}

    async with ws_connect(url_of(guarded), proxy=None, additional_headers=headers) as ws:
        await ws.send(PING.decode())
        assert (await receive(ws))["id"] == 1


@pytest.mark.parametrize(
    ("token", "says"),
    [
        pytest.param(None, "set HARE_TOKEN or give --token-file", id="no-token"),
        pytest.param(WRONG, "does not know this token", id="wrong-token"),
    ],
)
async def test_the_client_says_why_it_was_refused(
    guarded: SocketServer, token: str | None, says: str
) -> None:
    ws = WsEndpoint(url_of(guarded), token=token)

    with pytest.raises(AccessDenied, match="HTTP 401") as caught:
        await RpcClient.connect("", 0, ws=ws)

    assert says in str(caught.value)
    assert WRONG not in str(caught.value)

"""RpcClient: replies reach their calls, events reach the handler, and each failure has its own
ClientError subclass."""

import asyncio
import contextlib
import errno
import json
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import (
    PingCommand,
    PongResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import METHOD_NOT_FOUND
from hare_code.protocol.events import EventNotification, EventParams, TurnStartedEvent
from hare_code.protocol.transport import MAX_LINE_BYTES, WsEndpoint
from hare_code.rpc_client import (
    AccessDenied,
    AgentTimeout,
    AgentUnavailable,
    ProtocolError,
    RequestTooLarge,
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

    async def slow(_: PingCommand, __: Connection) -> PongResult:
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


type Handle = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def scripted_agent(handle: Handle) -> AsyncIterator[int]:
    """An agent whose whole side of the conversation is `handle`."""

    async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            await handle(reader, writer)
        writer.close()

    server = await asyncio.start_server(run, "127.0.0.1", 0)
    async with server:
        yield int(server.sockets[0].getsockname()[1])


async def read_id(reader: asyncio.StreamReader) -> int:
    request = json.loads(await reader.readline())
    return int(request["id"])


def pong_line(request_id: int, version: str = "x") -> bytes:
    reply = {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"server_version": version, "uptime_ms": 0},
    }
    return json.dumps(reply).encode() + b"\n"


def event_params(turn: int = 1) -> EventParams:
    return EventParams(
        session_id="s-1",
        seq=turn,
        at=datetime.now(UTC),
        event=TurnStartedEvent(turn=turn, text="hi"),
    )


def event_line(params: EventParams) -> bytes:
    return EventNotification(jsonrpc="2.0", params=params).model_dump_json().encode() + b"\n"


async def call_ping(client: RpcClient, timeout: float = 2.0) -> PongResult:
    return await client.call(PingCommand.METHOD, PingCommand(), PongResult, timeout)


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


# ---- a failed call leaves the connection usable; its late reply is dropped


async def test_call_after_timeout_gets_its_own_reply_not_the_stale_one() -> None:
    async with slow_agent(0.2) as port, await RpcClient.connect("127.0.0.1", port) as client:
        with pytest.raises(AgentTimeout):
            await client.call(SLOW, PingCommand(), PongResult, timeout=0.05)
        # The first call's reply arrives later and is dropped by its id; this call gets its own.
        await client.call(SLOW, PingCommand(), PongResult, timeout=1.0)


async def test_call_after_cancel_still_works() -> None:
    async with slow_agent(0.2) as port, await RpcClient.connect("127.0.0.1", port) as client:
        task = asyncio.create_task(client.call(SLOW, PingCommand(), PongResult))
        await asyncio.sleep(0.05)  # the request is out, its reply is not
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await client.call(SLOW, PingCommand(), PongResult, timeout=1.0)


async def test_reply_to_a_never_issued_id_breaks_the_connection() -> None:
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


# ---- replies and events interleaved on one connection


async def test_event_before_the_reply_goes_to_the_handler() -> None:
    sent = event_params()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = await read_id(reader)
        writer.write(event_line(sent) + pong_line(request_id))
        await reader.read()

    received: list[EventParams] = []
    async with (
        scripted_agent(handle) as port,
        await RpcClient.connect("127.0.0.1", port, on_event=received.append) as client,
    ):
        await call_ping(client)
    assert received == [sent]


async def test_event_with_no_call_waiting_still_reaches_the_handler() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = await read_id(reader)
        writer.write(pong_line(request_id) + event_line(event_params()))
        await reader.read()

    arrived = asyncio.Event()
    async with scripted_agent(handle) as port:
        client = await RpcClient.connect("127.0.0.1", port, on_event=lambda _: arrived.set())
        async with client:
            await call_ping(client)
            await asyncio.wait_for(arrived.wait(), 1.0)


async def test_replies_in_reverse_order_reach_their_own_calls() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        first, second = await read_id(reader), await read_id(reader)
        writer.write(pong_line(second, str(second)) + pong_line(first, str(first)))
        await reader.read()

    async with scripted_agent(handle) as port, await RpcClient.connect("127.0.0.1", port) as client:
        one, two = await asyncio.gather(call_ping(client), call_ping(client))
    assert (one.server_version, two.server_version) == ("1", "2")


async def test_failing_event_handler_does_not_stop_the_reader() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = await read_id(reader)
        writer.write(event_line(event_params()) + pong_line(request_id))
        await reader.read()

    def explode(_: EventParams) -> None:
        raise RuntimeError("display broke")

    async with (
        scripted_agent(handle) as port,
        await RpcClient.connect("127.0.0.1", port, on_event=explode) as client,
    ):
        await call_ping(client)


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(event_line(event_params()), id="event-without-handler"),
        pytest.param(b'{"jsonrpc": "2.0", "method": "future.thing", "params": {}}\n', id="unknown"),
        pytest.param(
            b'{"jsonrpc": "2.0", "method": "event", "params": {"event": {"type": "new"}}}\n',
            id="event-this-client-cannot-read",
        ),
    ],
)
async def test_notifications_the_client_cannot_use_are_skipped(line: bytes) -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = await read_id(reader)
        writer.write(line + pong_line(request_id))
        await reader.read()

    async with scripted_agent(handle) as port, await RpcClient.connect("127.0.0.1", port) as client:
        await call_ping(client)


async def test_lost_connection_fails_every_waiting_call() -> None:
    async def handle(reader: asyncio.StreamReader, _: asyncio.StreamWriter) -> None:
        await read_id(reader)
        await read_id(reader)  # both requests are in; hang up without answering

    async with scripted_agent(handle) as port, await RpcClient.connect("127.0.0.1", port) as client:
        results = await asyncio.gather(call_ping(client), call_ping(client), return_exceptions=True)
        with pytest.raises(AgentUnavailable, match="reconnect"):
            await call_ping(client)
    assert all(isinstance(r, AgentUnavailable) for r in results), results


async def test_close_fails_a_waiting_call() -> None:
    async with fake_agent(None, hang=True) as port:
        client = await RpcClient.connect("127.0.0.1", port)
        task = asyncio.create_task(call_ping(client, timeout=5.0))
        await asyncio.sleep(0.05)
        await client.close()
        with pytest.raises(AgentUnavailable):
            await task


async def test_close_leaves_no_task_behind(agent_server: SocketServer) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        await call_ping(client)
    # The in-process server may still be closing its side; only the client's tasks count.
    leftover = [t for t in asyncio.all_tasks() if "RpcClient" in repr(t.get_coro())]
    assert leftover == []


async def test_close_twice_is_harmless(agent_server: SocketServer) -> None:
    client = await RpcClient.connect("127.0.0.1", agent_server.port)
    await client.close()
    await client.close()


# ---- waiting for the connection to end ----


async def test_wait_closed_returns_when_the_agent_hangs_up() -> None:
    async with fake_agent(None) as port, await RpcClient.connect("127.0.0.1", port) as client:
        with pytest.raises(AgentUnavailable):
            await call_ping(client)  # the agent reads it, then hangs up
        async with asyncio.timeout(1):
            why = await client.wait_closed()
    assert why == "was closed by the agent"


async def test_wait_closed_returns_when_this_client_closes(agent_server: SocketServer) -> None:
    client = await RpcClient.connect("127.0.0.1", agent_server.port)
    waiting = asyncio.create_task(client.wait_closed())
    await asyncio.sleep(0)

    await client.close()

    async with asyncio.timeout(1):
        assert await waiting == "was closed by this client"


async def test_giving_up_on_wait_closed_leaves_the_connection_open(
    agent_server: SocketServer,
) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await client.wait_closed()

        await call_ping(client)


# ---- a request too long for a line


async def test_a_request_too_long_for_a_line_fails_only_that_call(
    agent_server: SocketServer,
) -> None:
    command = TurnStartCommand(session_id="s-1", text="x" * MAX_LINE_BYTES)
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        with pytest.raises(RequestTooLarge, match="too long to send"):
            await client.call(TurnStartCommand.METHOD, command, TurnStartResult)

        assert (await call_ping(client)).uptime_ms >= 0


async def test_the_longest_line_the_agent_reads_is_still_sent(agent_server: SocketServer) -> None:
    def length(text: str) -> int:
        params = {"session_id": "s-1", "text": text}
        request = {"jsonrpc": "2.0", "id": 1, "method": TurnStartCommand.METHOD, "params": params}
        return len(json.dumps(request, separators=(",", ":"))) + 1  # + 1: the newline

    text = "x" * (MAX_LINE_BYTES - length(""))
    command = TurnStartCommand(session_id="s-1", text=text)
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        with pytest.raises(RpcCallError, match="Session not found"):  # it was read and answered
            await client.call(TurnStartCommand.METHOD, command, TurnStartResult)

        longer = TurnStartCommand(session_id="s-1", text=text + "x")
        with pytest.raises(RequestTooLarge):
            await client.call(TurnStartCommand.METHOD, longer, TurnStartResult)


# ---- wss:// and the CA it trusts


@contextlib.asynccontextmanager
async def tls_agent(cert: Path) -> AsyncIterator[int]:
    """A wss:// agent on 127.0.0.1 with git_host's self-signed certificate; answers pings."""
    from websockets.asyncio.server import ServerConnection, serve

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, cert.with_name("key.pem"))

    async def answer(connection: ServerConnection) -> None:
        async for message in connection:
            await connection.send(pong_line(json.loads(message)["id"]).decode().rstrip("\n"))

    async with serve(answer, "127.0.0.1", 0, ssl=context) as server:
        yield server.sockets[0].getsockname()[1]


async def test_wss_trusts_the_ca_file(git_host: Any) -> None:
    async with tls_agent(git_host.ca_file) as port:
        ws = WsEndpoint(f"wss://127.0.0.1:{port}", ca_file=git_host.ca_file)
        async with await RpcClient.connect("", 0, ws=ws) as client:
            assert (await call_ping(client)).server_version == "x"


async def test_wss_without_a_ca_file_checks_the_system_cas(git_host: Any) -> None:
    async with tls_agent(git_host.ca_file) as port:
        ws = WsEndpoint(f"wss://127.0.0.1:{port}")
        with pytest.raises(AgentUnavailable, match="--ca-file"):
            await RpcClient.connect("", 0, ws=ws)


async def test_wss_also_trusts_certifis_cas(git_host: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some Pythons come with no CAs at all (python.org's on macOS, slim containers)."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr("certifi.where", lambda: str(git_host.ca_file))
    async with tls_agent(git_host.ca_file) as port:
        ws = WsEndpoint(f"wss://127.0.0.1:{port}")
        async with await RpcClient.connect("", 0, ws=ws) as client:
            assert (await call_ping(client)).server_version == "x"


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
async def test_cas_chosen_in_the_environment_are_the_only_ones(
    git_host: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setattr("certifi.where", lambda: str(git_host.ca_file))
    async with tls_agent(git_host.ca_file) as port:
        ws = WsEndpoint(f"wss://127.0.0.1:{port}")
        with pytest.raises(AgentUnavailable, match="cannot trust"):
            await RpcClient.connect("", 0, ws=ws)


async def test_a_403_points_at_the_ip_allow_list() -> None:
    """This client sends no Origin, so a 403 is the Gateway's (ADR 0012), not hare-core's."""
    from websockets.asyncio.server import ServerConnection, serve
    from websockets.http11 import Request, Response

    async def never(connection: ServerConnection) -> None:
        raise AssertionError("the handshake should have been refused")

    def refuse(connection: ServerConnection, request: Request) -> Response:
        return connection.respond(403, "RBAC: access denied")

    async with serve(never, "127.0.0.1", 0, process_request=refuse) as server:
        ws = WsEndpoint(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", token="t")
        with pytest.raises(AccessDenied, match=r"HTTP 403.*IP address"):
            await RpcClient.connect("", 0, ws=ws)

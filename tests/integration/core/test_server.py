"""SocketServer over a real TCP connection on an ephemeral port."""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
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


@pytest.mark.parametrize(
    "opening",
    [
        pytest.param(
            b"POST / HTTP/1.1\r\nHost: 127.0.0.1:7437\r\nContent-Type: text/plain\r\n\r\n",
            id="http-post",
        ),
        pytest.param(b"\x16\x03\x01\x02\x00\x01\n", id="tls"),
        pytest.param(b"hello\n", id="text"),
    ],
)
async def test_a_connection_that_does_not_open_with_an_object_runs_nothing(
    opening: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """Any web page can make the browser POST a text body to a local port without asking.
    The HTTP headers are only bad lines, so a request in the body would run after them."""
    caplog.set_level(logging.WARNING, logger="hare_code.core.server")
    calls: list[PingCommand] = []

    async def ping(params: PingCommand, _: Connection) -> PongResult:
        calls.append(params)
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register("core.ping", PingCommand, ping)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        # One write: the request is already waiting when the server reads the first line.
        writer.write(opening + b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}\n')
        with contextlib.suppress(ConnectionError):  # closed with our bytes unread: a reset
            await asyncio.wait_for(reader.read(), timeout=2)  # it hangs up without our EOF
        writer.close()
    finally:
        await server.close()

    assert calls == []
    assert any("does not speak JSON-RPC" in r.getMessage() for r in caplog.records)


async def test_a_wrong_opening_line_is_told_why(agent_server: SocketServer) -> None:
    # For whoever is typing into nc: an error line, then the connection closes.
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    writer.write(b"hello\n")

    received = await asyncio.wait_for(reader.read(), timeout=2)

    assert json.loads(received)["error"]["code"] == PARSE_ERROR
    writer.close()


async def test_a_bad_line_after_a_good_start_keeps_the_connection(
    agent_server: SocketServer,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
    writer.write(
        b'\n  {"jsonrpc": "2.0", "id": 1, "method": "core.ping"}\n'  # blanks do not count
        b"hello\n"
        b'{"jsonrpc": "2.0", "id": 2, "method": "core.ping"}\n'
    )

    replies = [await read_message(reader) for _ in range(3)]

    assert [r["id"] for r in replies] == [1, None, 2]
    writer.close()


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


async def test_what_must_come_first_is_done_before_anyone_can_connect(
    free_port: Callable[[], int],
) -> None:
    port = free_port()
    server = SocketServer(Dispatcher(DispatchTable()), port=port)

    async def prepare() -> None:
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

    await server.start(prepare)
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.close()

    async def must_not_run() -> None:
        raise AssertionError("another hare-core has the address")

    with pytest.raises(OSError):
        await SocketServer(Dispatcher(DispatchTable()), port=port).start(must_not_run)
    await server.close()


async def test_a_failed_preparation_leaves_the_address_free(free_port: Callable[[], int]) -> None:
    port = free_port()

    async def prepare() -> None:
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        await SocketServer(Dispatcher(DispatchTable()), port=port).start(prepare)
    again = SocketServer(Dispatcher(DispatchTable()), port=port)
    await again.start()
    await again.close()


async def test_a_handler_that_waits_does_not_hold_up_the_next_request() -> None:
    go = asyncio.Event()

    async def wait(_: PingCommand, connection: Connection) -> PongResult:
        await go.wait()
        return PongResult(server_version="waited", uptime_ms=0)

    async def ping(_: PingCommand, connection: Connection) -> PongResult:
        go.set()
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register("test.wait", PingCommand, wait, waits=True)
    table.register("core.ping", PingCommand, ping)
    server = SocketServer(Dispatcher(table), port=0)
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    try:
        writer.write(b'{"jsonrpc": "2.0", "id": 1, "method": "test.wait"}\n')
        writer.write(b'{"jsonrpc": "2.0", "id": 2, "method": "core.ping"}\n')
        assert [(await read_message(reader))["id"] for _ in range(2)] == [2, 1]
        # Nothing to wait for any more: answered in turn, like any other.
        writer.write(b'{"jsonrpc": "2.0", "id": 3, "method": "test.wait"}\n')
        writer.write(b'{"jsonrpc": "2.0", "id": 4, "method": "core.ping"}\n')
        assert [(await read_message(reader))["id"] for _ in range(2)] == [3, 4]
    finally:
        writer.close()
        await server.close()

"""Dispatcher: one raw line in, one JSON-RPC response out, with the right error code per layer."""

import json
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from pydantic import BaseModel

from hare_code.agent.events import Record
from hare_code.core.dispatch import Connection, Dispatcher, DispatchTable, RpcError
from hare_code.core.handlers import make_ping_handler
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcResponse,
)
from hare_code.protocol.events import EventParams


class FakeConnection:
    """Stands in for the connection a line came in on; these handlers never use it."""

    name = "c1"
    remote = False
    owner: str | None = None

    def follow(self, session_id: str) -> Callable[[Record], None]:
        return lambda record: None

    def send_event(self, params: EventParams) -> None:
        pass

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        pass

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        raise NotImplementedError

    def drop_subscription(self, key: str) -> bool:
        return False


CONNECTION = FakeConnection()


async def _crash(_: PingCommand, __: Connection) -> PongResult:
    raise RuntimeError("secret detail")


async def _refuse(_: PingCommand, __: Connection) -> PongResult:
    raise RpcError(-32001, "Busy", {"retry_after_ms": 100})


async def _bad_result(_: PingCommand, __: Connection) -> PongResult:
    return PongResult(server_version="x", uptime_ms=-1)


class _BinaryResult(BaseModel):
    content: bytes


async def _unserializable_result(_: PingCommand, __: Connection) -> _BinaryResult:
    # A valid model whose non-UTF-8 bytes cannot become JSON: it fails only when serialized.
    return _BinaryResult(content=b"\xff\xfe")


@pytest.fixture
def dispatcher() -> Dispatcher:
    table = DispatchTable()
    table.register("core.ping", PingCommand, make_ping_handler("9.9.9", clock=lambda: 0.0))
    table.register("test.crash", PingCommand, _crash)
    table.register("test.refuse", PingCommand, _refuse)
    table.register("test.bad_result", PingCommand, _bad_result)
    table.register("test.unserializable", PingCommand, _unserializable_result)
    return Dispatcher(table)


async def call(dispatcher: Dispatcher, line: str | bytes) -> dict[str, Any]:
    raw = line.encode() if isinstance(line, str) else line
    reply = await dispatcher.handle_line(raw, CONNECTION)
    assert reply is not None, "expected a response, got none (handled as a notification?)"
    response: dict[str, Any] = json.loads(reply)
    return response


# ---- success


async def test_ping_returns_pong(dispatcher: Dispatcher) -> None:
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}')
    assert resp == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"server_version": "9.9.9", "uptime_ms": 0},
    }


async def test_ping_echoes_string_id(dispatcher: Dispatcher) -> None:
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": "abc", "method": "core.ping"}')
    assert resp["id"] == "abc"


# ---- one error code per layer


@pytest.mark.parametrize(
    ("line", "code", "expected_id"),
    [
        # Layer 1: not JSON
        pytest.param("{not json", PARSE_ERROR, None, id="parse-error"),
        pytest.param(b"\xff\xfe", PARSE_ERROR, None, id="parse-error-bad-utf8"),
        # Layer 2: JSON, but not a valid request
        pytest.param(
            '{"jsonrpc": "2.0", "method": 1}', INVALID_REQUEST, None, id="no-id-and-bad-method"
        ),
        pytest.param(
            '{"jsonrpc": "1.0", "id": 5, "method": "core.ping"}',
            INVALID_REQUEST,
            5,
            id="bad-version",
        ),
        pytest.param(
            '{"jsonrpc": "2.0", "id": true, "method": "core.ping"}',
            INVALID_REQUEST,
            None,
            id="bool-id",
        ),
        pytest.param('{"id": 8, "method": "core.ping"}', INVALID_REQUEST, 8, id="missing-version"),
        # Without "jsonrpc" a message lacking `id` is not a well-formed notification, so it
        # gets INVALID_REQUEST instead of the silence a notification would get.
        pytest.param('{"method": "core.ping"}', INVALID_REQUEST, None, id="missing-version-and-id"),
        pytest.param('{"jsonrpc": "2.0", "id": 7}', INVALID_REQUEST, 7, id="missing-method"),
        pytest.param(
            '[{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}]',
            INVALID_REQUEST,
            None,
            id="batch",
        ),
        pytest.param("42", INVALID_REQUEST, None, id="not-an-object"),
        # Layer 3: unknown method
        pytest.param(
            '{"jsonrpc": "2.0", "id": 2, "method": "core.nope"}',
            METHOD_NOT_FOUND,
            2,
            id="unknown-method",
        ),
        # Layer 4: params do not fit the method
        pytest.param(
            '{"jsonrpc": "2.0", "id": 3, "method": "core.ping", "params": {"force": true}}',
            INVALID_PARAMS,
            3,
            id="unknown-param",
        ),
        pytest.param(
            '{"jsonrpc": "2.0", "id": 4, "method": "core.ping", "params": []}',
            INVALID_PARAMS,
            4,
            id="positional-params",
        ),
        # Layer 5: the handler itself fails
        pytest.param(
            '{"jsonrpc": "2.0", "id": 6, "method": "test.crash"}', INTERNAL_ERROR, 6, id="crash"
        ),
    ],
)
async def test_error_codes(
    dispatcher: Dispatcher, line: str | bytes, code: int, expected_id: int | None
) -> None:
    resp = await call(dispatcher, line)
    assert "result" not in resp
    assert resp["error"]["code"] == code
    assert resp["id"] == expected_id


async def test_method_not_found_names_the_method(dispatcher: Dispatcher) -> None:
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "core.nope"}')
    assert resp["error"]["data"] == {"method": "core.nope"}


async def test_invalid_params_points_at_the_field(dispatcher: Dispatcher) -> None:
    resp = await call(
        dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "core.ping", "params": {"force": true}}'
    )
    assert [d["loc"] for d in resp["error"]["data"]] == [["force"]]


async def test_internal_error_hides_details(
    dispatcher: Dispatcher, caplog: pytest.LogCaptureFixture
) -> None:
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "test.crash"}')
    assert "secret detail" not in json.dumps(resp)
    assert "secret detail" in caplog.text


async def test_handler_validation_error_is_internal_not_invalid_params(
    dispatcher: Dispatcher,
) -> None:
    # The handler built a bad result: the agent's bug, not the caller's bad params.
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "test.bad_result"}')
    assert resp["error"]["code"] == INTERNAL_ERROR


async def test_unserializable_result_is_internal_error(
    dispatcher: Dispatcher, caplog: pytest.LogCaptureFixture
) -> None:
    # Serializing the result is part of the handler's job: a failure there must still be
    # answered (with the caller's id), not escape and drop the connection.
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 7, "method": "test.unserializable"}')
    assert resp["id"] == 7
    assert resp["error"]["code"] == INTERNAL_ERROR
    assert "handler for test.unserializable failed" in caplog.text


async def test_rpc_error_passes_through(dispatcher: Dispatcher) -> None:
    resp = await call(dispatcher, '{"jsonrpc": "2.0", "id": 1, "method": "test.refuse"}')
    assert resp["error"] == {"code": -32001, "message": "Busy", "data": {"retry_after_ms": 100}}


# ---- notifications: no id, so the handler runs and nothing is ever sent back


async def test_notification_runs_its_handler_and_gets_no_reply() -> None:
    seen: list[PingCommand] = []

    async def record(params: PingCommand, _: Connection) -> PongResult:
        seen.append(params)
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register("test.record", PingCommand, record)

    reply = await Dispatcher(table).handle_line(
        b'{"jsonrpc": "2.0", "method": "test.record"}', CONNECTION
    )

    assert reply is None
    assert len(seen) == 1


@pytest.mark.parametrize(
    "notification",
    [
        pytest.param({"method": "core.nope"}, id="unknown-method"),
        pytest.param({"method": "core.ping", "params": {"force": True}}, id="bad-params"),
        pytest.param({"method": "test.crash"}, id="crash"),
        pytest.param({"method": "test.refuse"}, id="rpc-error"),
    ],
)
async def test_failed_notification_is_logged_not_answered(
    dispatcher: Dispatcher, caplog: pytest.LogCaptureFixture, notification: dict[str, Any]
) -> None:
    line = json.dumps({"jsonrpc": "2.0", **notification}).encode()

    assert await dispatcher.handle_line(line, CONNECTION) is None
    assert f"notification {notification['method']} failed" in caplog.text


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'{"jsonrpc": "2.0", "id": 1, "method": "test.who"}', id="request"),
        pytest.param(b'{"jsonrpc": "2.0", "method": "test.who"}', id="notification"),
    ],
)
async def test_the_handler_gets_the_connection_the_line_came_in_on(line: bytes) -> None:
    seen: list[Connection] = []

    async def who(_: PingCommand, connection: Connection) -> PongResult:
        seen.append(connection)
        return PongResult(server_version="x", uptime_ms=0)

    table = DispatchTable()
    table.register("test.who", PingCommand, who)
    mine = FakeConnection()

    await Dispatcher(table).handle_line(line, mine)

    assert seen == [mine]


def test_register_rejects_duplicate_method() -> None:
    table = DispatchTable()
    table.register("core.ping", PingCommand, make_ping_handler("9.9.9"))
    with pytest.raises(ValueError, match=r"core\.ping"):
        table.register("core.ping", PingCommand, make_ping_handler("9.9.9"))

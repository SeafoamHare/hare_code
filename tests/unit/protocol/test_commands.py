"""Per-method params and results, and how they fit inside the JSON-RPC envelope."""

import pytest
from pydantic import ValidationError

from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.envelope import JsonRpcRequest, JsonRpcSuccess, parse_response

# ---------------------------------------------------------------- PingCommand


def test_ping_method_name() -> None:
    assert PingCommand.METHOD == "core.ping"


def test_ping_method_is_not_serialized() -> None:
    # The method name travels once, in the envelope's `method`, never inside params.
    assert PingCommand().model_dump(mode="json") == {}


def test_ping_accepts_omitted_params() -> None:
    req = JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}')
    assert PingCommand.model_validate(req.params) == PingCommand()


def test_ping_rejects_unknown_params() -> None:
    # The envelope is valid; only the params are wrong -> the agent answers INVALID_PARAMS.
    req = JsonRpcRequest.model_validate_json(
        '{"jsonrpc": "2.0", "id": 1, "method": "core.ping", "params": {"force": true}}'
    )
    with pytest.raises(ValidationError):
        PingCommand.model_validate(req.params)


def test_ping_rejects_positional_params() -> None:
    req = JsonRpcRequest.model_validate_json(
        '{"jsonrpc": "2.0", "id": 1, "method": "core.ping", "params": []}'
    )
    with pytest.raises(ValidationError):
        PingCommand.model_validate(req.params)


# ---------------------------------------------------------------- PongResult


def test_pong_wire_format() -> None:
    pong = PongResult(server_version="0.0.1", uptime_ms=1500)
    assert pong.model_dump(mode="json") == {"server_version": "0.0.1", "uptime_ms": 1500}


def test_pong_round_trip_through_envelope() -> None:
    sent = PongResult(server_version="0.0.1", uptime_ms=1500)
    line = JsonRpcSuccess(id=1, result=sent.model_dump(mode="json")).model_dump_json()

    resp = parse_response(line)

    assert isinstance(resp, JsonRpcSuccess)
    assert PongResult.model_validate(resp.result) == sent


def test_pong_accepts_zero_uptime() -> None:
    # A freshly started agent.
    assert PongResult(server_version="0.0.1", uptime_ms=0).uptime_ms == 0


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"server_version": "0.0.1", "uptime_ms": -1}, id="negative-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": True}, id="bool-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": "1500"}, id="string-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": 1500.0}, id="float-uptime"),
        pytest.param({"uptime_ms": 1500}, id="missing-version"),
        pytest.param(
            {"server_version": "0.0.1", "uptime_ms": 1500, "received_at": "2026-12-03T00:00:00Z"},
            id="unknown-field",
        ),
    ],
)
def test_pong_rejects_invalid_result(result: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PongResult.model_validate(result)


def test_pong_is_immutable() -> None:
    pong = PongResult(server_version="0.0.1", uptime_ms=1500)
    with pytest.raises(ValidationError):
        pong.uptime_ms = 0

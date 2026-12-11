"""Edge cases of the JSON-RPC envelope: what actually crosses the wire, and what must be rejected."""

import json

import pytest
from pydantic import ValidationError

from hare_code.protocol import envelope
from hare_code.protocol.envelope import (
    PARSE_ERROR,
    JsonRpcError,
    JsonRpcRequest,
    JsonRpcSuccess,
    make_error,
    parse_response,
)


def test_request_wire_format() -> None:
    req = JsonRpcRequest(jsonrpc="2.0", id=1, method="core.ping")
    assert json.loads(req.model_dump_json()) == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "core.ping",
        "params": {},
    }


def test_request_id_keeps_its_type() -> None:
    # "1" and 1 are different ids; the response must echo back exactly what was sent.
    assert (
        JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": "1", "method": "x"}').id == "1"
    )
    assert JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": 1, "method": "x"}').id == 1


def test_request_requires_jsonrpc() -> None:
    # The spec says every message MUST carry "jsonrpc": "2.0"; leaving it out is not a
    # shorthand for it.
    with pytest.raises(ValidationError) as missing:
        JsonRpcRequest.model_validate_json('{"id": 1, "method": "x"}')
    assert missing.value.errors()[0]["loc"] == ("jsonrpc",)


def test_response_requires_jsonrpc() -> None:
    with pytest.raises(ValidationError):
        parse_response('{"id": 1, "result": "pong"}')


def test_request_rejects_bool_id() -> None:
    with pytest.raises(ValidationError):
        JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": true, "method": "x"}')


def test_request_rejects_scalar_params() -> None:
    with pytest.raises(ValidationError):
        JsonRpcRequest.model_validate_json(
            '{"jsonrpc": "2.0", "id": 1, "method": "x", "params": 3}'
        )


def test_invalid_json_is_distinguishable_from_invalid_request() -> None:
    # The agent needs this to choose between PARSE_ERROR and INVALID_REQUEST.
    with pytest.raises(ValidationError) as bad_json:
        JsonRpcRequest.model_validate_json("{not json")
    assert bad_json.value.errors()[0]["type"] == "json_invalid"

    with pytest.raises(ValidationError) as bad_shape:
        JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": 1}')
    assert bad_shape.value.errors()[0]["type"] != "json_invalid"


def test_parse_response_returns_success() -> None:
    resp = parse_response('{"jsonrpc": "2.0", "id": 7, "result": "pong"}')
    assert resp == JsonRpcSuccess(jsonrpc="2.0", id=7, result="pong")


def test_parse_response_returns_error() -> None:
    resp = parse_response(make_error(7, -32601, "Method not found").model_dump_json())
    assert isinstance(resp, JsonRpcError)
    assert resp.error.code == -32601


def test_parse_response_accepts_null_result() -> None:
    resp = parse_response('{"jsonrpc": "2.0", "id": 1, "result": null}')
    assert isinstance(resp, JsonRpcSuccess)
    assert resp.result is None


def test_parse_response_rejects_missing_result_and_error() -> None:
    with pytest.raises(ValidationError):
        parse_response('{"jsonrpc": "2.0", "id": 1}')


def test_parse_response_rejects_both_result_and_error() -> None:
    raw = '{"jsonrpc": "2.0", "id": 1, "result": 1, "error": {"code": 1, "message": "x"}}'
    with pytest.raises(ValidationError):
        parse_response(raw)


def test_error_response_may_have_null_id() -> None:
    resp = parse_response(make_error(None, PARSE_ERROR, "Parse error").model_dump_json())
    assert isinstance(resp, JsonRpcError)
    assert resp.id is None


def test_success_response_may_not_have_null_id() -> None:
    with pytest.raises(ValidationError):
        parse_response('{"jsonrpc": "2.0", "id": null, "result": "pong"}')


def test_messages_are_immutable() -> None:
    req = JsonRpcRequest(jsonrpc="2.0", id=1, method="x")
    with pytest.raises(ValidationError):
        req.method = "y"


# ---- hare-core's own error codes ----


def test_hare_error_codes_stay_out_of_the_reserved_range_and_are_distinct() -> None:
    # ADR 0001: -32768..-32000 belongs to the JSON-RPC spec; our own errors live outside it.
    codes = [envelope.SESSION_NOT_FOUND, envelope.TURN_IN_PROGRESS, envelope.LLM_UNAVAILABLE]
    assert not any(-32768 <= code <= -32000 for code in codes)
    assert len(set(codes)) == len(codes)

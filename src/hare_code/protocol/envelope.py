"""JSON-RPC 2.0 message envelope shared by clients and the agent.

Why JSON-RPC: docs/adr/0001-use-json-rpc-2.md
Spec: https://www.jsonrpc.org/specification

Encoding and decoding are plain pydantic calls:

    line = request.model_dump_json()
    request = JsonRpcRequest.model_validate_json(line)   # agent side
    response = parse_response(line)                       # client side

Framing (how one message is separated from the next on the wire) is the
transport's job, not this module's: nothing here adds or strips newlines.
"""

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, StrictStr, TypeAdapter

type RequestId = StrictStr | StrictInt
type JsonRpcResponse = JsonRpcSuccess | JsonRpcError

PARSE_ERROR: Final = -32700
INVALID_REQUEST: Final = -32600
METHOD_NOT_FOUND: Final = -32601
INVALID_PARAMS: Final = -32602
INTERNAL_ERROR: Final = -32603

# hare-core's own errors, in the range JSON-RPC 2.0 reserves for the implementation
# (-32000 to -32099). docs/design/s2-protocol.md says when each one is sent.
SESSION_NOT_FOUND: Final = -32001
TURN_IN_PROGRESS: Final = -32002
LLM_UNAVAILABLE: Final = -32003


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Required, no default: the spec says every message MUST carry it. A default would let
    # a message that omits it through, and mark it optional in WIRE_PROTOCOL.md.
    jsonrpc: Literal["2.0"]


class JsonRpcRequest(_Message):
    """A call that expects exactly one response carrying the same `id`."""

    id: RequestId
    method: str
    params: dict[str, JsonValue] | list[JsonValue] = Field(default_factory=dict)


class JsonRpcNotification(_Message):
    """A call without `id`. The agent runs it but never replies, not even with an error.

    Only a well-formed notification counts: a message that has no `id` and is otherwise
    invalid (say, `method` is not a string) is still answered with INVALID_REQUEST.
    """

    method: str
    params: dict[str, JsonValue] | list[JsonValue] = Field(default_factory=dict)


class ErrorObject(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: StrictInt
    message: str
    data: JsonValue = None


class JsonRpcSuccess(_Message):
    id: RequestId
    result: JsonValue  # required, but may be null


class JsonRpcError(_Message):
    # null only when the request's id could not be read, e.g. on a parse error.
    id: RequestId | None
    error: ErrorObject


_response_adapter: TypeAdapter[JsonRpcResponse] = TypeAdapter(JsonRpcResponse)


def make_error(
    request_id: RequestId | None,
    code: int,
    message: str,
    data: JsonValue = None,
) -> JsonRpcError:
    return JsonRpcError(
        jsonrpc="2.0",
        id=request_id,
        error=ErrorObject(code=code, message=message, data=data),
    )


def parse_response(raw: str | bytes) -> JsonRpcResponse:
    return _response_adapter.validate_json(raw)

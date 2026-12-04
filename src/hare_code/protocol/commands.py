"""Typed params and results for each JSON-RPC method.

envelope.py defines the outer shape shared by every message; this module defines
what goes inside `params` and `result` for each method.

    # client (rpc_client.RpcClient builds the envelope and checks the reply)
    pong = await client.call(PingCommand.METHOD, PingCommand(), PongResult)

    # agent (core.dispatch does this for every registered method)
    command = PingCommand.model_validate(request.params)  # ValidationError -> INVALID_PARAMS
"""

from typing import ClassVar, Final

from pydantic import BaseModel, ConfigDict, NonNegativeInt


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class PingCommand(_Payload):
    METHOD: ClassVar[str] = "core.ping"


class PongResult(_Payload):
    server_version: str
    uptime_ms: NonNegativeInt


# method -> (params model, result model). WIRE_PROTOCOL.md is generated from this, and a
# unit test fails if hare-core registers a method that is missing here.
METHODS: Final[dict[str, tuple[type[BaseModel], type[BaseModel]]]] = {
    PingCommand.METHOD: (PingCommand, PongResult),
}

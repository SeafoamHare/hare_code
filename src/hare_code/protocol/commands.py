"""Typed params and results for each JSON-RPC method.

envelope.py defines the outer shape shared by every message; this module defines
what goes inside `params` and `result` for each method.

    # client
    params = PingCommand().model_dump(mode="json")
    request = JsonRpcRequest(id=1, method=PingCommand.METHOD, params=params)

    # agent
    command = PingCommand.model_validate(request.params)  # ValidationError -> INVALID_PARAMS
"""

from typing import ClassVar

from pydantic import BaseModel, ConfigDict, NonNegativeInt


class _Payload(BaseModel):

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class PingCommand(_Payload):
    
    METHOD: ClassVar[str] = "core.ping"


class PongResult(_Payload):
    server_version: str
    uptime_ms: NonNegativeInt 

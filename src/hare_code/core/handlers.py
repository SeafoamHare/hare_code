"""Method handlers: params model in, result model out."""

import time
from collections.abc import Callable

from hare_code.core.dispatch import Connection, Handler
from hare_code.protocol.commands import PingCommand, PongResult

type Clock = Callable[[], float]
"""Returns seconds from an arbitrary but fixed point, like time.monotonic."""


def make_ping_handler(
    server_version: str, clock: Clock = time.monotonic
) -> Handler[PingCommand, PongResult]:
    started = clock()

    async def ping(_: PingCommand, __: Connection) -> PongResult:
        uptime_ms = int((clock() - started) * 1000)
        return PongResult(server_version=server_version, uptime_ms=uptime_ms)

    return ping

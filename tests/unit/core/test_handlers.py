from hare_code.core.handlers import make_ping_handler
from hare_code.protocol.commands import PingCommand, PongResult


async def test_ping_reports_version_and_uptime() -> None:
    ticks = iter([10.0, 11.5])  # started at 10.0 s, pinged at 11.5 s
    ping = make_ping_handler("1.2.3", clock=lambda: next(ticks))

    assert await ping(PingCommand()) == PongResult(server_version="1.2.3", uptime_ms=1500)

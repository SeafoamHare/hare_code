from collections.abc import Callable

from hare_code.agent.events import Record
from hare_code.core.handlers import make_ping_handler
from hare_code.protocol.commands import PingCommand, PongResult


class FakeConnection:
    """Stands in for the connection a line came in on; these handlers never use it."""

    def follow(self, session_id: str) -> Callable[[Record], None]:
        return lambda record: None

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        pass

    def drop_subscription(self, key: str) -> bool:
        return False


CONNECTION = FakeConnection()


async def test_ping_reports_version_and_uptime() -> None:
    ticks = iter([10.0, 11.5])  # started at 10.0 s, pinged at 11.5 s
    ping = make_ping_handler("1.2.3", clock=lambda: next(ticks))

    assert await ping(PingCommand(), CONNECTION) == PongResult(
        server_version="1.2.3", uptime_ms=1500
    )

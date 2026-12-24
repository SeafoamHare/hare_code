from collections.abc import Callable, Coroutine
from typing import Any

from hare_code.agent.events import Record
from hare_code.core.handlers import make_ping_handler
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.envelope import JsonRpcResponse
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


async def test_ping_reports_version_and_uptime() -> None:
    ticks = iter([10.0, 11.5])  # started at 10.0 s, pinged at 11.5 s
    ping = make_ping_handler("1.2.3", clock=lambda: next(ticks))

    assert await ping(PingCommand(), CONNECTION) == PongResult(
        server_version="1.2.3", uptime_ms=1500
    )

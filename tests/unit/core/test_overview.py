"""OverviewBus: hare-core's stream of session summaries."""

from hare_code.core.overview import OverviewBus
from hare_code.protocol.events import EventParams, SessionClosedEvent


def test_unsubscribe_twice_keeps_another_subscription_of_the_same_handler() -> None:
    bus = OverviewBus()
    got: list[int] = []

    def handler(params: EventParams) -> None:
        got.append(params.seq)

    first = bus.subscribe(handler)
    second = bus.subscribe(handler)
    first()
    first()
    bus.emit("s-1", SessionClosedEvent())
    second()
    bus.emit("s-1", SessionClosedEvent())

    assert got == [1]
    assert bus.last_seq == 2

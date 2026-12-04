"""Server-pushed events and the `Event` discriminated union."""

import pytest
from pydantic import ValidationError

from hare_code.protocol.events import CoreStartedEvent, parse_event


def test_core_started_wire_format() -> None:
    event = CoreStartedEvent(server_version="0.0.1", host="127.0.0.1", port=7437)
    assert event.model_dump(mode="json") == {
        "type": "core.started",
        "server_version": "0.0.1",
        "host": "127.0.0.1",
        "port": 7437,
    }


def test_parse_event_round_trip() -> None:
    sent = CoreStartedEvent(server_version="0.0.1", host="127.0.0.1", port=7437)
    assert parse_event(sent.model_dump_json()) == sent


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param('{"server_version": "0.0.1", "host": "h", "port": 1}', id="missing-type"),
        pytest.param(
            '{"type": "core.stopped", "server_version": "0.0.1", "host": "h", "port": 1}',
            id="unknown-type",
        ),
        pytest.param(
            '{"type": "core.started", "server_version": "0.0.1", "host": "h", "port": 65536}',
            id="port-out-of-range",
        ),
        pytest.param(
            '{"type": "core.started", "server_version": "0.0.1", "host": "h", "port": "1"}',
            id="string-port",
        ),
        pytest.param(
            '{"type": "core.started", "server_version": "0.0.1", "host": "h", "port": 1, "x": 0}',
            id="unknown-field",
        ),
    ],
)
def test_parse_event_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_event(raw)

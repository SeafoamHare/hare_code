"""Fixtures shared by every layer, and the layer markers.

Tests are grouped by how much real I/O they touch:

- unit/         pure logic: no sockets, no subprocesses
- integration/  real TCP inside this process
- e2e/          real `hare-core` and `hare` subprocesses

Each test gets its layer's marker from its folder, so `pytest -m "not e2e"` works
without marking anything by hand.

Tests marked `live_api` call the real Anthropic API. They are skipped unless the `-m`
expression names them (`pytest -m live_api`), so no other selection can run them by accident.
"""

import socket
from collections.abc import Callable
from pathlib import Path

import pytest

LAYERS = ("unit", "integration", "e2e")
TESTS_ROOT = Path(__file__).parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    live_api_selected = "live_api" in config.getoption("markexpr", "")
    skip_live_api = pytest.mark.skip(reason="calls the real Anthropic API: run with -m live_api")
    for item in items:
        layer = item.path.relative_to(TESTS_ROOT).parts[0]
        if layer not in LAYERS:
            raise pytest.UsageError(f"{item.nodeid}: put tests under one of {LAYERS}")
        item.add_marker(layer)
        if "live_api" in item.keywords and not live_api_selected:
            item.add_marker(skip_live_api)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def free_port() -> Callable[[], int]:
    """Returns a function that gives a local port nothing is listening on (call it once per port)."""
    return _free_port

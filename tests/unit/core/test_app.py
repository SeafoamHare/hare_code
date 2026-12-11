"""hare-core's dispatch table against the protocol's method registry."""

import pytest

from hare_code.config import Config
from hare_code.core.app import build_dispatch_table, format_uptime
from hare_code.core.dispatch import DispatchTable
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import METHODS


def table() -> DispatchTable:
    return build_dispatch_table(SessionRegistry(Config(session_dir=None, log_dir=None)))


def test_every_served_method_is_in_the_registry() -> None:
    # WIRE_PROTOCOL.md is generated from METHODS; a method served but not listed there
    # would be missing from the documented contract.
    assert table().methods() == METHODS.keys()


def test_served_params_model_matches_the_registry() -> None:
    served = table()
    for method, (params_model, _) in METHODS.items():
        route = served.lookup(method)
        assert route is not None
        assert route.params_model is params_model


@pytest.mark.parametrize(
    ("ms", "text"),
    [(0, "0s"), (59_999, "59s"), (61_000, "1m 1s"), (3_600_000, "1h 0m"), (7_265_000, "2h 1m")],
)
def test_format_uptime(ms: int, text: str) -> None:
    assert format_uptime(ms) == text

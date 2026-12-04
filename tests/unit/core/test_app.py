"""hare-core's dispatch table against the protocol's method registry."""

from hare_code.core.app import build_dispatch_table
from hare_code.protocol.commands import METHODS


def test_every_served_method_is_in_the_registry() -> None:
    # WIRE_PROTOCOL.md is generated from METHODS; a method served but not listed there
    # would be missing from the documented contract.
    assert build_dispatch_table().methods() == METHODS.keys()


def test_served_params_model_matches_the_registry() -> None:
    table = build_dispatch_table()
    for method, (params_model, _) in METHODS.items():
        route = table.lookup(method)
        assert route is not None
        assert route.params_model is params_model

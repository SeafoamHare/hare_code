"""hare-core's dispatch table, startup helpers, and non-loopback exposure warning."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from tests.sandboxes import TEMPLATE

from hare_code.config import Config, ConfigError
from hare_code.core.app import (
    _serve,
    build_dispatch_table,
    format_uptime,
    load_ws_gate,
    make_sandboxes,
    warn_if_non_loopback,
)
from hare_code.core.auth import Identity, TokenFileError, hash_token
from hare_code.core.dispatch import DispatchTable
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import METHODS
from hare_code.protocol.transport import is_loopback_host


class _FakeServer(SocketServer):
    """In-memory stub for SocketServer so unit tests never open a real socket."""

    def __init__(self, port: int = 7437) -> None:
        self._fake_port = port

    async def start(self, prepare: Callable[[], Awaitable[None]] | None = None) -> None:
        pass

    @property
    def port(self) -> int:
        return self._fake_port

    @property
    def ws_port(self) -> int | None:
        return None

    async def close(self, grace: float = 0.0) -> None:
        pass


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


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.0.0.2", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("localhost.", True),
        ("0.0.0.0", False),
        ("::", False),
        ("::ffff:0.0.0.0", False),
        ("192.168.1.10", False),
        ("10.0.0.1", False),
        ("example.com", False),
    ],
)
def test_is_loopback_host(host: str, expected: bool) -> None:
    assert is_loopback_host(host) is expected


def test_warn_if_non_loopback_warns_for_all_interfaces(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="hare_code.core.app"):
        warn_if_non_loopback("0.0.0.0", 7437)

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    assert "without authentication" in record.message
    assert "run commands" in record.message
    assert getattr(record, "host", None) == "0.0.0.0"
    assert getattr(record, "port", None) == 7437


def test_warn_if_non_loopback_is_silent_for_loopback(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="hare_code.core.app"):
        warn_if_non_loopback("127.0.0.1", 7437)

    assert caplog.records == []


@pytest.mark.parametrize(("host", "should_warn"), [("0.0.0.0", True), ("127.0.0.1", False)])
async def test_serve_warns_only_for_non_loopback_host(
    host: str, should_warn: bool, caplog: pytest.LogCaptureFixture
) -> None:
    config = Config(host=host, port=7437, session_dir=None, log_dir=None)
    sessions = SessionRegistry(config)
    stop = asyncio.Event()
    stop.set()

    with caplog.at_level(logging.WARNING, logger="hare_code.core.app"):
        await _serve(config, stop, grace=0.0, sessions=sessions, server=_FakeServer(port=7437))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    if should_warn:
        assert len(warnings) == 1
        assert "without authentication" in warnings[0].message
        assert getattr(warnings[0], "host", None) == host
        assert getattr(warnings[0], "port", None) == 7437
    else:
        assert warnings == []


# ---- load_ws_gate: HARE_TOKENS_FILE at startup ----


def test_no_websocket_no_gate() -> None:
    assert load_ws_gate(Config()) is None


def test_websocket_on_loopback_without_tokens_asks_for_none() -> None:
    gate = load_ws_gate(Config(ws_host="127.0.0.1"))

    assert gate is not None
    assert not gate.needs_token


def test_a_tokens_file_makes_the_gate_ask_for_a_token(tmp_path: Path) -> None:
    tokens = tmp_path / "tokens"
    tokens.write_text(hash_token("t") + "\n")

    gate = load_ws_gate(Config(ws_host="0.0.0.0", tokens_file=tokens))

    assert gate is not None
    assert gate.needs_token
    assert gate.check(None, "Bearer t").identity == Identity(
        hash_token("t")[:8], hash_token("t")[:8]
    )


def test_a_tokens_file_that_cannot_be_read_stops_the_start(tmp_path: Path) -> None:
    with pytest.raises(TokenFileError, match="cannot read"):
        load_ws_gate(Config(ws_host="127.0.0.1", tokens_file=tmp_path / "missing"))


def test_no_token_beyond_loopback_stops_the_start(tmp_path: Path) -> None:
    tokens = tmp_path / "tokens"
    tokens.write_text("")

    with pytest.raises(TokenFileError, match="holds no token hash"):
        load_ws_gate(Config(ws_host="0.0.0.0", tokens_file=tokens))


def test_no_token_on_loopback_only_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tokens = tmp_path / "tokens"
    tokens.write_text("")

    gate = load_ws_gate(Config(ws_host="127.0.0.1", tokens_file=tokens))

    assert gate is not None
    assert gate.needs_token
    assert "every WebSocket handshake is refused" in caplog.text


# ---- sandboxes ----


def sandboxed(template: Path) -> Config:
    return Config(
        session_dir=None,
        log_dir=None,
        clone_dir=template.parent,
        sandbox_template=template,
        sandbox_network_probe="10.96.0.1:443",
        sandbox="k8s",
    )


def test_no_sandboxes_unless_asked_for() -> None:
    assert make_sandboxes(Config()) is None


def test_sandboxes_that_cannot_be_had_stop_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    template = tmp_path / "pod.json"
    with pytest.raises(ConfigError, match=r"HARE_SANDBOX_TEMPLATE=.*cannot read it"):
        make_sandboxes(sandboxed(template))
    template.write_text(json.dumps(TEMPLATE))
    with pytest.raises(ConfigError, match=r"HARE_SANDBOX=k8s: .*KUBERNETES_SERVICE_HOST"):
        make_sandboxes(sandboxed(template))


def test_no_session_runs_its_tools_here_when_sandboxes_are_asked_for(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no sandboxes"):
        SessionRegistry(sandboxed(tmp_path / "pod.json"))

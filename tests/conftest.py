"""Fixtures shared by every layer, and the layer markers.

Tests are grouped by how much real I/O they touch:

- unit/         pure logic: no sockets, no subprocesses
- integration/  real TCP inside this process
- e2e/          real `hare-core` and `hare` subprocesses

Each test gets its layer's marker from its folder, so `pytest -m "not e2e"` works
without marking anything by hand.

Tests marked `live_api` call a real LLM API and cost tokens. They are skipped unless the `-m`
expression names them (`pytest -m live_api`), so no other selection can run them by accident.
"""

import logging
import socket
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hare_code.config import ENV_VARS, find_env_file, get_config

LAYERS = ("unit", "integration", "e2e")
TESTS_ROOT = Path(__file__).parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    live_api_selected = "live_api" in config.getoption("markexpr", "")
    skip_live_api = pytest.mark.skip(reason="calls a real LLM API: run with -m live_api")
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


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """No HARE_* variables, cwd in an empty dir, and a fresh get_config cache.

    delenv records the variables as absent, so whatever load_dotenv writes into
    os.environ is removed again on teardown.
    """
    for variable in ENV_VARS.values():
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.chdir(tmp_path)
    get_config.cache_clear()
    find_env_file.cache_clear()
    yield tmp_path
    get_config.cache_clear()
    find_env_file.cache_clear()


@pytest.fixture
def home(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """cwd is a workspace with a README; logs, sessions and tasks go under it, never to ~/.hare,
    only the built-in rules apply (HARE_RULES is empty), and no one's own HARE.md or memory
    is read (HARE_INSTRUCTIONS, HARE_MEMORY_DIR and HARE_SKILLS_DIR are empty), and no
    one's MCP server is started (HARE_MCP_CONFIG is empty).

    No bash and no write_file (HARE_BASH=off, HARE_WRITE=off): a test that wants them
    says so.

    chat configures the root logger, so its handlers and level are restored afterwards.
    """
    (clean_env / "README.md").write_text("a\nb\nc\n")
    monkeypatch.setenv("HARE_LOG_DIR", str(clean_env / "logs"))
    monkeypatch.setenv("HARE_SESSION_DIR", str(clean_env / "sessions"))
    monkeypatch.setenv("HARE_TASK_DIR", str(clean_env / "tasks"))
    monkeypatch.setenv("HARE_RULES", "")  # only the built-in rules, never ~/.hare/rules.toml
    monkeypatch.setenv("HARE_INSTRUCTIONS", "")  # never ~/.hare/HARE.md
    monkeypatch.setenv("HARE_MEMORY_DIR", "")  # nor ~/.hare/memory
    monkeypatch.setenv("HARE_SKILLS_DIR", "")  # nor ~/.hare/skills
    monkeypatch.setenv("HARE_MCP_CONFIG", "")  # nor the servers of ~/.hare/mcp.toml
    monkeypatch.setenv("HARE_BASH", "off")
    monkeypatch.setenv("HARE_WRITE", "off")
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield clean_env
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)

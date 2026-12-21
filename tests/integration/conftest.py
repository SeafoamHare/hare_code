from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    return tmp_path / "tasks"


@pytest.fixture
async def agent_server(session_dir: Path, task_dir: Path) -> AsyncIterator[SocketServer]:
    """The real agent server, in this process, listening on an ephemeral port, and for
    WebSocket on another (ws_url).

    Its session files go to the session_dir fixture, its task lists to task_dir.
    """
    sessions = SessionRegistry(
        Config(session_dir=session_dir, log_dir=None, task_dir=task_dir, bash="off", write="off")
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    await server.start_websocket("127.0.0.1", 0)
    yield server
    await server.close()
    await sessions.aclose()

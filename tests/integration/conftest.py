from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.auth import TokenSet, WsGate, hash_token, new_token
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.transport import WsEndpoint

# What agent_server's WebSocket listener asks for; ws_endpoint shows it.
WS_TOKEN = new_token()


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    return tmp_path / "tasks"


@pytest.fixture
async def agent_server(session_dir: Path, task_dir: Path) -> AsyncIterator[SocketServer]:
    """The real agent server, in this process, listening on an ephemeral port, and for
    WebSocket on another, with a token (ws_endpoint).

    Its session files go to the session_dir fixture, its task lists to task_dir.
    """
    sessions = SessionRegistry(
        Config(session_dir=session_dir, log_dir=None, task_dir=task_dir, bash="off", write="off")
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    await server.start_websocket("127.0.0.1", 0, WsGate(TokenSet([hash_token(WS_TOKEN)])))
    yield server
    await server.close()
    await sessions.aclose()


@pytest.fixture
def ws_endpoint(agent_server: SocketServer) -> WsEndpoint:
    """How a client reaches agent_server over WebSocket, token included."""
    return WsEndpoint(f"ws://127.0.0.1:{agent_server.ws_port}", token=WS_TOKEN)

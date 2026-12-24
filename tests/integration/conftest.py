import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.auth import TokenSet, WsGate, hash_token, new_token
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.core.workspaces import GitCloner
from hare_code.protocol.transport import WsEndpoint
from hare_code.sandbox.client import Endpoint

# What agent_server's WebSocket listener asks for; ws_endpoint shows it.
WS_TOKEN = new_token()


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    return tmp_path / "tasks"


@pytest.fixture
async def agent_server(
    session_dir: Path, task_dir: Path, tmp_path: Path, git_host: Any
) -> AsyncIterator[SocketServer]:
    """The real agent server, in this process, listening on an ephemeral port, and for
    WebSocket on another, with a token (ws_endpoint).

    Its session files go to the session_dir fixture, its task lists to task_dir; it
    clones from git_host into tmp_path/clones.
    """
    config = Config(
        session_dir=session_dir,
        log_dir=None,
        task_dir=task_dir,
        bash="off",
        write="off",
        clone_dir=tmp_path / "clones",
    )
    environ = {**os.environ, "GIT_SSL_CAINFO": str(git_host.ca_file)}
    cloner = GitCloner(tmp_path / "clones", 20.0, ("GIT_SSL_CAINFO",), environ)
    sessions = SessionRegistry(config, cloner=cloner)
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


# ---- a session's sandbox: hare-sandbox as a subprocess ----

# Never answers: TEST-NET-1 is for documentation (RFC 5737). What the runner takes for
# "the network rules are in force".
UNREACHABLE = "192.0.2.1:9"

# hare-sandbox, but quicker to call an address unreachable: its half seconds add up.
_RUNNER = (
    "import sys; from hare_code.sandbox import probe, runner; "
    "probe.ATTEMPT_TIMEOUT_S = 0.05; sys.exit(runner.main())"
)


class Sandboxes:
    """Starts runners, and keeps their processes by port."""

    def __init__(self, free_port: Callable[[], int]) -> None:
        self._free_port = free_port
        self.processes: dict[int, subprocess.Popen[bytes]] = {}

    def spawn(self, **variables: str) -> tuple[subprocess.Popen[bytes], int]:
        """A runner with these variables and no others but PATH; it may not get to listen."""
        port = self._free_port()
        environ = {
            "PATH": os.environ["PATH"],
            "HARE_SANDBOX_HOST": "127.0.0.1",
            "HARE_SANDBOX_PORT": str(port),
            **variables,
        }
        process = subprocess.Popen([sys.executable, "-c", _RUNNER], env=environ)
        self.processes[port] = process
        return process, port

    def __call__(
        self, workspace: Path, *, session: str = "s-test", environ: Mapping[str, str] | None = None
    ) -> Endpoint:
        """A runner for workspace that takes calls. environ: more of its environment."""
        token = new_token()
        process, port = self.spawn(
            **(environ or {}),
            HARE_SANDBOX_TOKEN=token,
            HARE_SANDBOX_WORKSPACE=str(workspace),
            HARE_SANDBOX_NETWORK_PROBE=UNREACHABLE,
            HARE_SANDBOX_SESSION=session,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            assert process.poll() is None, f"hare-sandbox exited: {process.returncode}"
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    return Endpoint("127.0.0.1", port, token)
            time.sleep(0.02)
        raise AssertionError("hare-sandbox never listened")

    def stop(self) -> None:
        for process in self.processes.values():
            process.terminate()
        for process in self.processes.values():
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.fixture
def start_sandbox(free_port: Callable[[], int]) -> Iterator[Sandboxes]:
    sandboxes = Sandboxes(free_port)
    yield sandboxes
    sandboxes.stop()

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest


def _wait_until_listening(agent: subprocess.Popen[str], port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if agent.poll() is not None:
            _, stderr = agent.communicate()
            raise RuntimeError(f"agent exited early:\n{stderr}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"agent did not listen on port {port} within {timeout}s")


@pytest.fixture
def start_agent(tmp_path: Path) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """Returns `start(*args, env=None, port=None)`, which spawns a real `hare-core`.

    With `port`, it passes `--port` and returns once the agent listens there.
    Logs go to tmp_path/logs, never to the real ~/.hare. Every agent is reaped afterwards.
    """
    agents: list[subprocess.Popen[str]] = []

    def start(
        *args: str, env: dict[str, str] | None = None, port: int | None = None
    ) -> subprocess.Popen[str]:
        port_args = ["--port", str(port)] if port is not None else []
        agent = subprocess.Popen(
            [sys.executable, "-m", "hare_code.core", *port_args, *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "HARE_LOG_DIR": str(tmp_path / "logs"), **(env or {})},
        )
        agents.append(agent)
        if port is not None:
            _wait_until_listening(agent, port)
        return agent

    yield start
    for agent in agents:
        if agent.poll() is None:
            agent.kill()
        agent.communicate(timeout=5)


@pytest.fixture
def agent_process(
    start_agent: Callable[..., subprocess.Popen[str]], free_port: Callable[[], int]
) -> int:
    """A real `hare-core` subprocess; returns the port it listens on."""
    port = free_port()
    start_agent(port=port)
    return port

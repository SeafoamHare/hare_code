import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

type RunHare = Callable[..., subprocess.CompletedProcess[str]]


def isolated_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a hare / hare-core subprocess: this one's, minus every HARE_*.

    Without this, a developer's own HARE_LOG_LEVEL, HARE_LOG_FORMAT or HARE_HOST leaks
    into the agent and the tests fail on their machine only. Subprocesses also run with
    cwd=tmp_path, so the repo's .env (found by searching upward from cwd) is not read.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARE_")}
    return {**env, **(overrides or {})}


class AgentProcess(subprocess.Popen[str]):
    """A `hare-core` whose stderr goes to a file instead of a pipe.

    Nothing reads a pipe while the agent runs, so a chatty agent would block on its next
    log line once the ~64 KiB pipe buffer filled. A file never fills. communicate() still
    returns (stdout, stderr) like a piped Popen, so tests read stderr the same way.
    """

    def __init__(self, args: list[str], stderr_path: Path, **kwargs: Any) -> None:
        self.stderr_path = stderr_path
        # The child gets its own copy of the descriptor, so ours can close right away.
        with stderr_path.open("w", encoding="utf-8") as stderr:
            super().__init__(args, stdout=subprocess.DEVNULL, stderr=stderr, text=True, **kwargs)

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        self.wait(timeout)
        return "", self.stderr_path.read_text(encoding="utf-8")  # stdout went to DEVNULL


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
    Logs go to tmp_path/logs and session files to tmp_path/core-sessions, never to the
    real ~/.hare. Every agent is reaped afterwards.
    """
    agents: list[subprocess.Popen[str]] = []

    def start(
        *args: str, env: dict[str, str] | None = None, port: int | None = None
    ) -> subprocess.Popen[str]:
        port_args = ["--port", str(port)] if port is not None else []
        agent = AgentProcess(
            [sys.executable, "-m", "hare_code.core", *port_args, *args],
            tmp_path / f"hare-core-{len(agents)}.stderr",
            cwd=tmp_path,
            env=isolated_env(
                {
                    "HARE_LOG_DIR": str(tmp_path / "logs"),
                    "HARE_SESSION_DIR": str(tmp_path / "core-sessions"),
                    "HARE_TASK_DIR": str(tmp_path / "core-tasks"),
                    "HARE_RULES": "",
                    "HARE_INSTRUCTIONS": "",
                    "HARE_MEMORY_DIR": "",
                    "HARE_SKILLS_DIR": "",
                    "HARE_MCP_CONFIG": "",
                    "HARE_BASH": "off",
                    "HARE_WRITE": "off",
                    **(env or {}),
                }
            ),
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
def hare_env(tmp_path: Path) -> dict[str, str]:
    """The environment for a `hare` subprocess.

    Logs and chat sessions go to tmp_path/logs and tmp_path/sessions, never to ~/.hare.
    """
    return isolated_env(
        {
            "HARE_LOG_DIR": str(tmp_path / "logs"),
            "HARE_SESSION_DIR": str(tmp_path / "sessions"),
            "HARE_TASK_DIR": str(tmp_path / "tasks"),
            "HARE_RULES": "",
            "HARE_INSTRUCTIONS": "",
            "HARE_MEMORY_DIR": "",
            "HARE_SKILLS_DIR": "",
            "HARE_MCP_CONFIG": "",
            "HARE_BASH": "off",
            "HARE_WRITE": "off",
        }
    )


@pytest.fixture
def run_hare(tmp_path: Path, hare_env: dict[str, str]) -> RunHare:
    """Returns `hare(*args, env=None, stdin="")`, which runs the real `hare` CLI and waits."""

    def hare(
        *args: str, env: dict[str, str] | None = None, stdin: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "hare_code.cli", *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            cwd=tmp_path,
            env={**hare_env, **(env or {})},
        )

    return hare


@pytest.fixture
def agent_process(
    start_agent: Callable[..., subprocess.Popen[str]], free_port: Callable[[], int]
) -> int:
    """A real `hare-core` subprocess; returns the port it listens on."""
    port = free_port()
    start_agent(port=port)
    return port

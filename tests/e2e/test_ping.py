"""Walking skeleton end-to-end test.

`hare ping` must travel through every layer and come back as `pong`: a real agent
process, a real TCP connection, the real CLI process.

Only what a user sees is checked (stdout, stderr, exit code). Nothing here knows the
message format, so the test stays valid while the layers inside are redesigned.
"""

import os
import subprocess
import sys
from collections.abc import Callable


def hare(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hare_code.cli", *args],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={**os.environ, **(env or {})},
    )


def test_ping_returns_pong(agent_process: int) -> None:
    result = hare("ping", "--port", str(agent_process))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"
    assert result.stderr == ""  # same codebase on both ends: no version warning


def test_ping_finds_agent_through_environment(agent_process: int) -> None:
    result = hare("ping", env={"HARE_PORT": str(agent_process)})

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"


def test_bad_config_fails_before_connecting() -> None:
    result = hare("ping", env={"HARE_PORT": "not-a-port"})

    assert result.returncode == 2
    assert "HARE_PORT" in result.stderr


def test_ping_without_agent_fails_clearly(free_port: Callable[[], int]) -> None:
    result = hare("ping", "--port", str(free_port()))

    assert result.returncode == 1
    assert result.stdout == ""
    assert "cannot reach the agent" in result.stderr

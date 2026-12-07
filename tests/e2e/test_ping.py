"""Walking skeleton end-to-end test.

`hare ping` must travel through every layer and come back as `pong`: a real agent
process, a real TCP connection, the real CLI process.

Only what a user sees is checked (stdout, stderr, exit code). Nothing here knows the
message format, so the test stays valid while the layers inside are redesigned.
"""

import subprocess
from collections.abc import Callable

import pytest

type RunHare = Callable[..., subprocess.CompletedProcess[str]]


def test_ping_returns_pong(agent_process: int, run_hare: RunHare) -> None:
    result = run_hare("ping", "--port", str(agent_process))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"
    assert result.stderr == ""  # same codebase on both ends: no version warning


def test_ping_finds_agent_through_environment(agent_process: int, run_hare: RunHare) -> None:
    result = run_hare("ping", env={"HARE_PORT": str(agent_process)})

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"


def test_bad_config_fails_before_connecting(run_hare: RunHare) -> None:
    result = run_hare("ping", env={"HARE_PORT": "not-a-port"})

    assert result.returncode == 2
    assert "HARE_PORT" in result.stderr


def test_bad_port_flag_fails_before_connecting(run_hare: RunHare) -> None:
    result = run_hare("ping", "--port", "99999")

    assert result.returncode == 2
    assert "--port 99999" in result.stderr
    assert "Traceback" not in result.stderr


def test_ping_without_agent_fails_clearly(free_port: Callable[[], int], run_hare: RunHare) -> None:
    result = run_hare("ping", "--port", str(free_port()))

    assert result.returncode == 1
    assert result.stdout == ""
    assert "cannot reach the agent" in result.stderr


def test_developer_environment_does_not_leak_into_hare(
    agent_process: int, run_hare: RunHare, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A broken HARE_PORT in the developer's shell must not reach the subprocess.
    monkeypatch.setenv("HARE_PORT", "not-a-port")

    result = run_hare("ping", "--port", str(agent_process))

    assert result.returncode == 0, result.stderr

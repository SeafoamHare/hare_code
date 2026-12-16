"""hare-core as a user runs it: duplicate start, Ctrl+C / kill, and what ends up in the log.

Only what a user sees is checked: exit code, stderr, the log file.
"""

import json
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

import hare_code

type StartAgent = Callable[..., subprocess.Popen[str]]


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "kill"])
def test_signal_shuts_down_cleanly(
    start_agent: StartAgent, free_port: Callable[[], int], sig: signal.Signals
) -> None:
    agent = start_agent(port=free_port())

    agent.send_signal(sig)
    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 0, stderr
    assert f"received {sig.name}" in stderr
    assert stderr.splitlines()[-1].endswith("stopped")
    assert "Traceback" not in stderr


def test_second_instance_explains_and_exits(start_agent: StartAgent, agent_process: int) -> None:
    second = start_agent("--port", str(agent_process))
    _, stderr = second.communicate(timeout=10)

    assert second.returncode == 1
    expected = f"hare-core {hare_code.__version__} is already running on 127.0.0.1:{agent_process}"
    assert expected in stderr
    assert "Traceback" not in stderr


def test_json_log_file_starts_with_the_full_config(
    start_agent: StartAgent, free_port: Callable[[], int], tmp_path: Path
) -> None:
    port = free_port()
    agent = start_agent("--log-format", "json", port=port)
    agent.terminate()
    _, stderr = agent.communicate(timeout=10)

    log_file = tmp_path / "logs" / "hare-core.log"
    entries = [json.loads(line) for line in log_file.read_text().splitlines()]
    stderr_entries = [json.loads(line) for line in stderr.splitlines()]
    assert [e["msg"] for e in entries] == [e["msg"] for e in stderr_entries]

    config = next(e["config"] for e in entries if e["msg"] == "effective config")
    assert config["port"] == port  # the flag, not the default
    assert config["log_format"] == "json"
    assert config["log_dir"] == str(tmp_path / "logs")
    assert entries[-1]["msg"] == "stopped"


def test_developer_environment_does_not_leak_into_the_agent(
    start_agent: StartAgent, free_port: Callable[[], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each of these used to fail other tests in this file when set in the developer's shell.
    monkeypatch.setenv("HARE_LOG_LEVEL", "ERROR")
    monkeypatch.setenv("HARE_LOG_FORMAT", "json")
    monkeypatch.setenv("HARE_HOST", "localhost")
    agent = start_agent(port=free_port())

    agent.terminate()
    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 0, stderr
    last = stderr.splitlines()[-1]
    assert " INFO " in last  # text format at INFO: the defaults, not the shell's values
    assert last.endswith("stopped")


def test_bad_log_level_fails_before_starting(start_agent: StartAgent) -> None:
    agent = start_agent(env={"HARE_LOG_LEVEL": "LOUD"})
    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 2
    assert "HARE_LOG_LEVEL" in stderr


def test_a_wrong_rules_file_fails_before_starting(start_agent: StartAgent, tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text('deny = ["bash()"]\n')
    agent = start_agent(env={"HARE_RULES": str(rules)})
    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 2
    assert f"hare-core: invalid config: HARE_RULES={rules}: deny[0]:" in stderr

"""hare-sandbox as a process: who it lets in, when it starts, and that no command outlives
the call, the connection, or the runner (docs/design/cloud-native-phase5.md 5.3)."""

import asyncio
import os
import signal
import socket
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.sandboxes import at

from hare_code.agent.approval import allow_all
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.tools import BASH, READ_FILE, ToolContext, ToolRegistry
from hare_code.agent.tools.shell import TERM_GRACE_S, BashGuard, Shell
from hare_code.sandbox.client import Endpoint, SandboxExecutor, sandboxed

SLEEPS = "echo $$ > pgid; sleep 100"
IGNORES_TERM = "trap '' TERM; echo $$ > pgid; while true; do sleep 1; done"


def registry(workspace: Path, endpoint: Endpoint, *, bash_timeout_s: float = 60) -> ToolRegistry:
    context = ToolContext(workspace, shell=Shell(BashGuard(), "s-1"), approver=allow_all)
    return ToolRegistry(
        [READ_FILE, replace(BASH, timeout_s=bash_timeout_s)],
        sandboxed(context, SandboxExecutor(at(endpoint))),
    )


async def sh(tools: ToolRegistry, command: str) -> ToolResultBlock:
    given: dict[str, Any] = {"command": command, "description": "test"}
    return await tools.run(ToolUseBlock(id="t1", name="bash", input=given))


async def read(tools: ToolRegistry, path: str) -> ToolResultBlock:
    return await tools.run(ToolUseBlock(id="t1", name="read_file", input={"path": path}))


async def group_of(workspace: Path) -> int:
    for _ in range(250):
        if (path := workspace / "pgid").exists() and (text := path.read_text().strip()):
            return int(text)
        await asyncio.sleep(0.02)
    raise AssertionError("the command never started")


async def gone(pgid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies
            return True
        await asyncio.sleep(0.02)
    return False


# ---- nothing outlives the call ----


@pytest.mark.parametrize("command", [SLEEPS, IGNORES_TERM])
async def test_cancelling_the_call_stops_the_command(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint], command: str
) -> None:
    tools = registry(tmp_path, start_sandbox(tmp_path))
    task = asyncio.create_task(sh(tools, command))
    pgid = await group_of(tmp_path)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 0.5  # it does not wait for the sandbox
    assert await gone(pgid, within=TERM_GRACE_S + 1)
    assert not (await sh(tools, "echo still here")).is_error


async def test_a_call_that_is_not_answered_in_time_is_stopped(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner has its own, longer limit here; hare-core does not count on it."""
    monkeypatch.setattr("hare_code.sandbox.client.RUN_GRACE_S", 0)
    tools = registry(tmp_path, start_sandbox(tmp_path), bash_timeout_s=1)
    result = await sh(tools, SLEEPS)
    assert result.is_error
    assert result.content.startswith("the sandbox did not answer within 1s.")
    assert await gone(await group_of(tmp_path), within=TERM_GRACE_S + 1)


async def test_a_runner_told_to_stop_stops_its_commands(tmp_path: Path, start_sandbox: Any) -> None:
    endpoint = start_sandbox(tmp_path)
    task = asyncio.create_task(sh(registry(tmp_path, endpoint), SLEEPS))
    pgid = await group_of(tmp_path)
    process = start_sandbox.processes[endpoint.port]
    process.send_signal(signal.SIGTERM)
    result = await task
    assert result.is_error
    assert result.content.startswith("the sandbox stopped during the call. It may have partly")
    assert await asyncio.to_thread(process.wait, 5) == 0
    assert await gone(pgid, within=0.5)


async def test_a_killed_runners_commands_are_killed_too(tmp_path: Path, start_sandbox: Any) -> None:
    endpoint = start_sandbox(tmp_path)
    tools = registry(tmp_path, endpoint)
    task = asyncio.create_task(sh(tools, SLEEPS))
    pgid = await group_of(tmp_path)
    start_sandbox.processes[endpoint.port].kill()
    assert (await task).content.startswith("the sandbox stopped during the call.")
    assert await gone(pgid, within=3)  # its bash_guard did it
    # And nothing falls back to this process.
    result = await sh(tools, "touch ran")
    assert result.content == "cannot reach this session's sandbox; the call was not run"
    assert not (tmp_path / "ran").exists()


async def test_calls_run_side_by_side(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint]
) -> None:
    tools = registry(tmp_path, start_sandbox(tmp_path))
    # Each waits for the other's file: one after the other, both would time out.
    wait = "touch {0}; for i in $(seq 100); do [ -e {1} ] && exit 0; sleep 0.05; done; exit 1"
    results = await asyncio.gather(
        sh(tools, wait.format("a", "b")), sh(tools, wait.format("b", "a"))
    )
    assert [result.is_error for result in results] == [False, False]


# ---- who it lets in ----


@pytest.mark.parametrize("token", ["", "wrong"])
async def test_without_its_token_nothing_runs(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint], token: str
) -> None:
    endpoint = replace(start_sandbox(tmp_path), token=token)
    result = await sh(registry(tmp_path, endpoint), "touch ran")
    assert result.is_error
    assert result.content == "the sandbox refused the connection (HTTP 401)"
    assert not (tmp_path / "ran").exists()


async def test_a_command_sees_neither_the_token_nor_the_runners_settings(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint]
) -> None:
    environ = {
        "PIP_INDEX_URL": "https://pypi.example",
        "OTHER": "x",
        "HARE_BASH_ENV": "PIP_INDEX_URL",
    }
    endpoint = start_sandbox(tmp_path, environ=environ)
    content = (await sh(registry(tmp_path, endpoint), "env")).content
    assert endpoint.token not in content
    assert "HARE_SANDBOX" not in content and "OTHER" not in content
    assert "PIP_INDEX_URL=https://pypi.example" in content


# ---- it takes no calls until the network rules are in force ----


def listens(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def test_while_the_probe_can_be_reached_it_never_listens(
    tmp_path: Path, start_sandbox: Any
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as reachable:
        process, port = start_sandbox.spawn(
            HARE_SANDBOX_TOKEN="t",
            HARE_SANDBOX_WORKSPACE=str(tmp_path),
            HARE_SANDBOX_NETWORK_PROBE=f"127.0.0.1:{reachable.getsockname()[1]}",
            HARE_SANDBOX_START_TIMEOUT="1",
        )
        seen = False
        while process.poll() is None:
            seen = seen or listens(port)
            time.sleep(0.02)
    assert not seen
    assert process.returncode == 1


def test_without_a_probe_it_does_not_start(tmp_path: Path, start_sandbox: Any) -> None:
    process, port = start_sandbox.spawn(
        HARE_SANDBOX_TOKEN="t", HARE_SANDBOX_WORKSPACE=str(tmp_path)
    )
    assert process.wait(timeout=10) == 2
    assert not listens(port)

"""bash with real processes: its output, its environment, and that nothing outlives it.

Every way a command can end is here (docs/design/bash.md 3.2): it exits, it leaves
background processes, it times out, it ignores SIGTERM, the turn is cancelled (once, or
again during the grace period), or something it started holds the output pipe.

The tests that take `ctx` run twice: in this process, and in a sandbox (`hare-sandbox` as a
subprocess, docs/design/cloud-native-phase5.md 5.3). Those about the inside of the local
run, or about what a sandbox has no part in, take `local`.
"""

import asyncio
import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hare_code.agent.tools import BASH, ToolContext, ToolError
from hare_code.agent.tools.bash import BashInput
from hare_code.agent.tools.executor import LocalExecutor
from hare_code.agent.tools.shell import TERM_GRACE_S, BashGuard, Shell
from hare_code.sandbox.client import Endpoint, SandboxExecutor, sandboxed


@pytest.fixture
def guard(tmp_path: Path) -> Iterator[BashGuard]:
    guard = BashGuard(tmp_path / "bash-guard.log")
    yield guard
    guard.close()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


ENVIRON = {
    "PATH": os.environ["PATH"],
    "HOME": "/home/someone",
    "LC_ALL": "C",
    "NVIDIA_API_KEY": "nvapi-secret",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "PROJECT_TOKEN": "wanted",
}


@pytest.fixture
def local(workspace: Path, guard: BashGuard) -> ToolContext:
    return ToolContext(workspace, shell=Shell(guard, "s-test", environ=ENVIRON))


@pytest.fixture(params=["here", "sandbox"])
def ctx(
    request: pytest.FixtureRequest,
    local: ToolContext,
    start_sandbox: Callable[..., Endpoint],
) -> ToolContext:
    if request.param == "here":
        return local
    endpoint = start_sandbox(local.workspace, session="s-test", environ=ENVIRON)

    async def locate() -> Endpoint:
        return endpoint

    return sandboxed(local, SandboxExecutor(locate))


async def sh(ctx: ToolContext, command: str, timeout_s: int = 10) -> tuple[bool, str]:
    """(succeeded, content) as the model would get them."""
    args = BashInput(command=command, description="test", timeout_s=timeout_s)
    try:
        executor = ctx.executor or LocalExecutor()
        return True, await executor.run(BASH, args, ctx, call_id="-", turn=1, shown=None)
    except ToolError as exc:
        return False, str(exc)


def gone(pid: int, within: float = 3.0) -> bool:
    """Whether the process has ended (it may need a moment to be reaped)."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def group_gone(pgid: int, within: float = 3.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies
            return True
        time.sleep(0.02)
    return False


async def wait_for_file(path: Path) -> str:
    for _ in range(250):
        if path.exists() and (text := path.read_text().strip()):
            return text
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


# ---- what the model gets ----


async def test_success(ctx: ToolContext) -> None:
    assert await sh(ctx, "echo hi") == (True, "exit code 0\nhi\n")


async def test_failure_keeps_stdout_and_stderr_in_order(ctx: ToolContext) -> None:
    got = await sh(ctx, "echo one; echo two >&2; echo three; exit 3")
    assert got == (False, "exit code 3\none\ntwo\nthree\n")


async def test_no_output(ctx: ToolContext) -> None:
    assert await sh(ctx, "true") == (True, "exit code 0\n(no output)")


async def test_the_same_failure_reads_the_same(ctx: ToolContext) -> None:
    # Repeat detection (agent/loop.py) keys on the content: no clock may be in it.
    first = await sh(ctx, "echo broken; exit 1")
    assert await sh(ctx, "echo broken; exit 1") == first


async def test_long_output_keeps_start_and_end(ctx: ToolContext) -> None:
    ok, content = await sh(
        ctx, "head -c 10000 /dev/zero | tr '\\0' a; head -c 90000 /dev/zero | tr '\\0' b"
    )
    assert ok
    assert content == (
        "exit code 0\n" + "a" * 10_000 + "\n[... 70000 characters cut ...]\n" + "b" * 20_000
    )


async def test_bytes_that_are_not_utf8_are_replaced(ctx: ToolContext) -> None:
    assert await sh(ctx, r"printf 'ok \377\n'") == (True, "exit code 0\nok �\n")


async def test_killed_by_a_signal(ctx: ToolContext) -> None:
    assert await sh(ctx, "kill -KILL $$") == (False, "killed by SIGKILL\n(no output)")


# ---- where and with what it runs ----


async def test_runs_in_the_workspace(ctx: ToolContext, workspace: Path) -> None:
    assert await sh(ctx, "pwd -P") == (True, f"exit code 0\n{workspace.resolve()}\n")


async def test_each_call_is_a_new_shell(ctx: ToolContext, workspace: Path) -> None:
    await sh(ctx, "cd /; export STAYS=1")
    assert await sh(ctx, "pwd -P; echo ${STAYS:-unset}") == (
        True,
        f"exit code 0\n{workspace.resolve()}\nunset\n",
    )


async def test_only_allowed_variables_reach_the_command(ctx: ToolContext) -> None:
    _, content = await sh(ctx, "env")
    names = {line.partition("=")[0] for line in content.splitlines()[1:]}
    assert "NVIDIA_API_KEY" not in names
    assert "AWS_SECRET_ACCESS_KEY" not in names
    assert "PROJECT_TOKEN" not in names
    lines = set(content.splitlines())
    assert {"HOME=/home/someone", "LC_ALL=C", "NO_COLOR=1", "PAGER=cat"} <= lines
    assert "HARE_BASH_RUN=s-test/-" in lines


async def test_extra_variables_are_passed_by_name(workspace: Path, guard: BashGuard) -> None:
    shell = Shell(guard, "s-test", extra_env=("PROJECT_TOKEN",), environ=ENVIRON)
    _, content = await sh(ToolContext(workspace, shell=shell), "env")
    assert "PROJECT_TOKEN=wanted" in content.splitlines()


async def test_stdin_is_empty(ctx: ToolContext) -> None:
    started = time.monotonic()
    assert await sh(ctx, "cat; read -r line; echo $?") == (True, "exit code 0\n1\n")
    assert time.monotonic() - started < 2


async def test_no_shell_no_bash(workspace: Path) -> None:
    assert await sh(ToolContext(workspace), "echo hi") == (
        False,
        "bash is not available in this session",
    )


# ---- nothing outlives it ----


async def test_background_processes_end_with_the_command(ctx: ToolContext) -> None:
    started = time.monotonic()
    ok, content = await sh(ctx, "sleep 100 & echo $!")
    assert ok
    assert time.monotonic() - started < TERM_GRACE_S + 1  # did not wait for the sleep
    assert gone(int(content.splitlines()[1]))


async def test_timeout_ends_the_whole_group(ctx: ToolContext, workspace: Path) -> None:
    started = time.monotonic()
    got = await sh(ctx, "echo started; sleep 100 & echo $! > child; sleep 100", timeout_s=1)
    assert got == (False, "timed out after 1s\nstarted\n")
    assert time.monotonic() - started < 1 + TERM_GRACE_S
    assert gone(int((workspace / "child").read_text()))


async def test_a_command_that_ignores_sigterm_is_killed(ctx: ToolContext) -> None:
    started = time.monotonic()
    ok, content = await sh(ctx, "trap '' TERM; sleep 100", timeout_s=1)
    assert (ok, content.splitlines()[0]) == (False, "timed out after 1s")
    assert time.monotonic() - started < 1 + TERM_GRACE_S + 1.5


async def test_cancel_ends_the_group(ctx: ToolContext, workspace: Path) -> None:
    task = asyncio.create_task(sh(ctx, "echo $$ > pgid; sleep 100"))
    pgid = int(await wait_for_file(workspace / "pgid"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert group_gone(pgid, within=0.5)


async def test_cancel_while_connecting_the_pipe_ends_the_group(
    local: ToolContext, workspace: Path, guard: BashGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The command has started and is watched, but its output pipe is not connected yet:
    # a cancel landing on that await must stop the group, and close the pipe, too.
    loop = asyncio.get_running_loop()
    connecting = asyncio.Event()

    async def never_connects(*_: object) -> None:
        connecting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "connect_read_pipe", never_connects)
    guard.start()  # its pipe is not the one to count
    fds = len(os.listdir("/dev/fd"))
    task = asyncio.create_task(sh(local, "echo $$ > pgid; sleep 100"))
    await connecting.wait()
    pgid = int(await wait_for_file(workspace / "pgid"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert group_gone(pgid, within=0.5)
    assert len(os.listdir("/dev/fd")) == fds


async def test_a_second_cancel_during_the_grace_period_still_kills(
    local: ToolContext, workspace: Path
) -> None:
    task = asyncio.create_task(sh(local, "trap '' TERM; echo $$ > pgid; sleep 100"))
    pgid = int(await wait_for_file(workspace / "pgid"))
    task.cancel()
    await asyncio.sleep(0.2)  # inside the grace period: SIGTERM was ignored
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert group_gone(pgid, within=0.5)


async def test_a_process_that_left_the_group_cannot_hold_the_result(ctx: ToolContext) -> None:
    # It holds stdout open, so EOF never comes; the tool still returns.
    escape = (
        f"{sys.executable} -c 'import os, time; os.setsid(); "
        "print(os.getpid(), flush=True); time.sleep(30)'"
    )
    started = time.monotonic()
    ok, content = await sh(ctx, f"{escape} & sleep 0.5")
    try:
        assert ok
        assert time.monotonic() - started < 0.5 + TERM_GRACE_S + 1.5
    finally:
        os.kill(int(content.splitlines()[1]), 9)  # it really escaped: hare could not stop it


async def test_no_guard_no_command(workspace: Path, tmp_path: Path) -> None:
    shell = Shell(BashGuard(python=str(tmp_path / "no-python")), "s-test", environ=ENVIRON)
    ok, content = await sh(ToolContext(workspace, shell=shell), "touch ran")
    assert not ok
    assert content.startswith("cannot start the process guard: ")
    assert not (workspace / "ran").exists()

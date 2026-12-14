"""bash as a user meets it: real `hare chat` and `hare-core` processes.

The last test is the one only a real process can show: hare-core killed with SIGKILL
while a command runs, and the process guard (agent/tools/bash_guard.py) killing the
command it left behind (docs/design/bash.md 3.3).
"""

import asyncio
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from hare_code.protocol.commands import (
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SubscribedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.events import EventParams, ToolStartedEvent
from hare_code.rpc_client import RpcClient

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]


def untimed(text: str) -> str:
    return re.sub(r"\d+ms", "Nms", text)


def test_a_piped_chat_runs_commands_with_bash_allow(run_hare: RunHare, tmp_path: Path) -> None:
    chat = run_hare("chat", "--local", "--bash", "allow", stdin="$ echo hi from bash\n")
    assert chat.returncode == 0, chat.stderr
    assert untimed(chat.stdout) == (
        "> $ echo hi from bash\n"
        "  -> bash command=echo hi from bash description=Run the command the user typed\n"
        "  ? bash wants to: Run the command the user typed\n"
        "    $ echo hi from bash\n"
        "  approved (--bash allow)\n"
        "  ok bash  Nms  exit code 0\n"
        "    hi from bash\n"
        "(fake LLM) exit code 0\n"
        "hi from bash\n"
        "\n"
    )
    (session,) = (tmp_path / "sessions").glob("*.jsonl")
    replay = run_hare("replay", str(session))
    assert untimed(replay.stdout) == untimed(chat.stdout)


def test_without_bash_allow_a_piped_chat_denies(run_hare: RunHare, tmp_path: Path) -> None:
    chat = run_hare("chat", "--local", "--bash", "ask", stdin="$ touch made\n")
    assert chat.returncode == 0, chat.stderr
    assert "  denied (terminal): no one can approve commands" in chat.stdout
    assert not (tmp_path / "made").exists()


def _running(marker: str) -> list[int]:
    found = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True, check=False)
    return [int(pid) for pid in found.stdout.split()]


def test_killing_hare_core_does_not_leave_the_command_running(
    start_agent: StartAgent, free_port: Callable[[], int], tmp_path: Path
) -> None:
    # A number nothing else sleeps for, to find this command and no other.
    marker = f"sleep {30000 + os.getpid() % 9000}"
    port = free_port()
    agent = start_agent(port=port, env={"HARE_BASH": "allow"})

    async def start_command() -> None:
        started = asyncio.Event()

        def on_event(params: EventParams) -> None:
            if isinstance(params.event, ToolStartedEvent):
                started.set()

        async with await RpcClient.connect("127.0.0.1", port, on_event=on_event) as client:
            create = SessionCreateCommand(workspace=str(tmp_path), record=False)
            created = await client.call(SessionCreateCommand.METHOD, create, SessionCreatedResult)
            subscribe = SessionSubscribeCommand(session_id=created.session_id)
            await client.call(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)
            turn = TurnStartCommand(session_id=created.session_id, text=f"$ {marker}")
            await client.call(TurnStartCommand.METHOD, turn, TurnStartResult)
            async with asyncio.timeout(5):
                await started.wait()
                while not _running(marker):
                    await asyncio.sleep(0.05)

    asyncio.run(start_command())

    agent.send_signal(signal.SIGKILL)
    agent.wait(timeout=5)

    deadline = time.monotonic() + 5
    while _running(marker) and time.monotonic() < deadline:
        time.sleep(0.05)
    left = _running(marker)
    for pid in left:  # never leave it behind, even when the test fails
        os.kill(pid, signal.SIGKILL)
    assert left == []
    assert "killed process groups" in (tmp_path / "logs" / "bash-guard.log").read_text()

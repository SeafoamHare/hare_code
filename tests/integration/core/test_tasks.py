"""Task lists over real TCP: a scripted model plans, is refused once, and finishes its plan.

Two sessions run the same script at once; each gets its own directory under task_dir, and
a client watching the session sees every task tool call, the refused one as an error.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from hare_code.agent.llm import ScriptedLLM
from hare_code.agent.messages import Message, ToolUseBlock, assistant
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SubscribedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.events import EventParams, ToolFinishedEvent
from hare_code.rpc_client import RpcClient


def call(call_id: str, name: str, **tool_input: JsonValue) -> Message:
    return assistant(ToolUseBlock(id=call_id, name=name, input=tool_input))


def plan() -> list[Message]:
    return [
        call("c1", "task_create", subject="Read README"),
        call("c2", "task_create", subject="Summarise it", blocked_by=[1]),
        call("c3", "task_update", id=2, status="in_progress"),  # refused: #1 is pending
        call("c4", "task_update", id=1, status="completed"),
        call("c5", "task_update", id=2, status="completed"),
        call("c6", "task_list"),
        assistant("done"),
    ]


async def chat_one_turn(port: int, workspace: Path) -> tuple[str, list[ToolFinishedEvent]]:
    finished = asyncio.Event()
    tools: list[ToolFinishedEvent] = []

    def on_event(params: EventParams) -> None:
        if isinstance(params.event, ToolFinishedEvent):
            tools.append(params.event)
        if params.event.type == "turn.finished":
            finished.set()

    async with await RpcClient.connect("127.0.0.1", port, on_event=on_event) as client:
        created = await client.call(
            SessionCreateCommand.METHOD,
            SessionCreateCommand(workspace=str(workspace)),
            SessionCreatedResult,
        )
        session_id = created.session_id
        await client.call(
            SessionSubscribeCommand.METHOD,
            SessionSubscribeCommand(session_id=session_id),
            SubscribedResult,
        )
        await client.call(
            TurnStartCommand.METHOD,
            TurnStartCommand(session_id=session_id, text="summarise README"),
            TurnStartResult,
        )
        async with asyncio.timeout(5):
            await finished.wait()
    return session_id, tools


async def test_each_session_plans_in_its_own_task_list(tmp_path: Path) -> None:
    def make_llm(choice: str, model: str | None, observe: Any) -> tuple[ScriptedLLM, str]:
        return ScriptedLLM(plan()), "scripted LLM"

    task_dir, session_dir = tmp_path / "tasks", tmp_path / "sessions"
    sessions = SessionRegistry(
        Config(session_dir=session_dir, log_dir=None, task_dir=task_dir), make_llm=make_llm
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    try:
        runs = await asyncio.gather(*(chat_one_turn(server.port, tmp_path) for _ in range(2)))
    finally:
        await server.close()
        await sessions.aclose()

    assert len(list(task_dir.iterdir())) == 2
    # One name for both, taken once: a session's task list is found from its file.
    assert {path.name for path in task_dir.iterdir()} == {
        path.stem for path in session_dir.glob("*.jsonl")
    }
    for session_id, tools in runs:
        (directory,) = task_dir.glob(f"*-{session_id}")
        statuses = {
            path.name: json.loads(path.read_text())["status"] for path in directory.iterdir()
        }
        assert statuses == {"1.json": "completed", "2.json": "completed"}

        assert [(t.name, t.is_error) for t in tools] == [
            ("task_create", False),
            ("task_create", False),
            ("task_update", True),
            ("task_update", False),
            ("task_update", False),
            ("task_list", False),
        ]
        assert tools[2].preview == (
            "#2 cannot be started: it is blocked by #1 (pending)\nReady to start: #1 Read README"
        )
        assert tools[4].preview == "Updated task #2: [completed] Summarise it"
        assert tools[5].preview == ("#1 [completed]   Read README\n#2 [completed]   Summarise it")

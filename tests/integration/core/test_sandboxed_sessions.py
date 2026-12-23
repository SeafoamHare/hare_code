"""Sessions of hare-core whose workspace belongs to a sandbox (SessionRegistry's `sandbox`),
with hare-sandbox as a subprocess in place of a Pod."""

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLMReply
from hare_code.agent.memory import read_head
from hare_code.agent.messages import Message
from hare_code.agent.tools import ToolSpec
from hare_code.agent.tools.executor import Executor
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SubscribedResult,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import INVALID_PARAMS, SESSION_NOT_FOUND, TURN_IN_PROGRESS
from hare_code.protocol.events import (
    EventParams,
    ToolFinishedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.sandbox.client import Endpoint, SandboxExecutor


def add_skill(directory: Path, name: str, body: str) -> None:
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: d\n---\n\n{body}\n")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    add_skill(path / ".hare" / "skills", "theirs", "From the repo.")
    add_skill(tmp_path / "skills", "mine", "From home.")
    return path


class Gate:
    """Holds back whoever needs the sandbox, as a Pod that takes a while to start would."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.open = asyncio.Event()
        self.open.set()


@pytest.fixture
def gate() -> Gate:
    return Gate()


class Recorded(EchoLLM):
    """What was sent to the model."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        self.sent.append(repr(messages[-1]))
        return await super().complete(system=system, messages=messages, tools=tools)


@pytest.fixture
def llm() -> Recorded:
    return Recorded()


@pytest.fixture
async def server(
    tmp_path: Path,
    workspace: Path,
    start_sandbox: Callable[..., Endpoint],
    gate: Gate,
    llm: Recorded,
) -> AsyncIterator[SocketServer]:
    def sandbox(session_id: str) -> Executor:
        started: list[Endpoint] = []

        async def locate() -> Endpoint:  # the first call that needs it starts it
            gate.asked.set()
            await gate.open.wait()
            if not started:
                started.append(
                    await asyncio.to_thread(start_sandbox, workspace, session=session_id)
                )
            return started[0]

        return SandboxExecutor(locate)

    config = Config(session_dir=None, log_dir=None, task_dir=None, bash="allow", write="off")
    sessions = SessionRegistry(
        config,
        make_llm=lambda *_: (llm, "fake LLM"),
        skills_dir=tmp_path / "skills",
        sandbox=sandbox,
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    yield server
    await server.close()
    await sessions.aclose()


class Chat:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.changed = asyncio.Event()
        self.rpc: RpcClient
        self.session_id = ""

    def receive(self, params: EventParams) -> None:
        self.events.append(params.event)
        self.changed.set()

    async def turn(self, text: str, skill: str | None = None) -> list[Any]:
        """The events of one turn, start to end."""
        self.events.clear()
        given = {} if skill is None else {"skill": skill}
        command = TurnStartCommand(session_id=self.session_id, text=text, **given)
        await self.rpc.call(TurnStartCommand.METHOD, command, TurnStartResult, timeout=10)
        async with asyncio.timeout(10):
            while not any(isinstance(event, TurnFinishedEvent) for event in self.events):
                self.changed.clear()
                await self.changed.wait()
        return self.events


@pytest.fixture
async def chat(server: SocketServer, workspace: Path) -> AsyncIterator[Chat]:
    chat = Chat()
    chat.rpc = await RpcClient.connect("127.0.0.1", server.port, on_event=chat.receive)
    create = SessionCreateCommand(workspace=str(workspace))
    created = await chat.rpc.call(SessionCreateCommand.METHOD, create, SessionCreatedResult)
    chat.session_id = created.session_id
    follow = SessionSubscribeCommand(session_id=chat.session_id)
    await chat.rpc.call(SessionSubscribeCommand.METHOD, follow, SubscribedResult)
    yield chat
    await chat.rpc.close()


async def test_a_chat_alone_starts_no_sandbox(chat: Chat, start_sandbox: Any) -> None:
    await chat.turn("hello")
    assert start_sandbox.processes == {}


async def test_the_sessions_commands_run_in_its_sandbox(
    chat: Chat, workspace: Path, start_sandbox: Any
) -> None:
    events = await chat.turn("$ echo $PPID $HARE_BASH_RUN > ran")
    (finished,) = [event for event in events if isinstance(event, ToolFinishedEvent)]
    assert not finished.is_error
    (process,) = start_sandbox.processes.values()
    parent, run = (workspace / "ran").read_text().split()
    assert int(parent) == process.pid
    assert run.startswith(f"{chat.session_id}/")


async def test_a_skill_the_user_asks_for_is_read_by_the_sandbox_if_the_projects(
    chat: Chat, llm: Recorded, start_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[Path] = []

    def watched(path: Path, max_bytes: int) -> tuple[bytes, int, str]:
        read.append(path)
        return read_head(path, max_bytes)

    monkeypatch.setattr("hare_code.agent.skills.read_head", watched)  # in this process only

    await chat.turn("now", skill="mine")
    assert "From home." in llm.sent[0]
    assert start_sandbox.processes == {}
    assert len(read) == 1

    llm.sent.clear()
    await chat.turn("now", skill="theirs")
    assert "From the repo." in llm.sent[0]
    assert len(start_sandbox.processes) == 1
    assert len(read) == 1  # not one file of the workspace


async def test_a_project_skill_that_is_gone_starts_no_turn(chat: Chat, workspace: Path) -> None:
    (workspace / ".hare" / "skills" / "theirs" / "SKILL.md").unlink()
    with pytest.raises(RpcCallError) as refused:
        await chat.turn("now", skill="theirs")
    assert "skill 'theirs' cannot be read now" in str(refused.value.error.data)
    assert not [event for event in chat.events if isinstance(event, TurnStartedEvent)]
    await chat.turn("hello")


# ---- while the sandbox takes its time to read a skill. From a second connection: hare-core
# reads a connection's next request only once it has answered the one before.


@pytest.fixture
async def second(server: SocketServer) -> AsyncIterator[RpcClient]:
    client = await RpcClient.connect("127.0.0.1", server.port)
    yield client
    await client.close()


@pytest.fixture
async def reading(chat: Chat, gate: Gate) -> asyncio.Task[list[Any]]:
    gate.open.clear()
    turn = asyncio.create_task(chat.turn("now", skill="theirs"))
    async with asyncio.timeout(5):
        await gate.asked.wait()
    return turn


async def test_a_second_turn_is_refused_while_a_skill_is_read(
    chat: Chat, second: RpcClient, gate: Gate, reading: asyncio.Task[list[Any]]
) -> None:
    command = TurnStartCommand(session_id=chat.session_id, text="me first")
    with pytest.raises(RpcCallError) as refused:
        await second.call(TurnStartCommand.METHOD, command, TurnStartResult)
    assert refused.value.error.code == TURN_IN_PROGRESS
    gate.open.set()
    (started,) = [event for event in await reading if isinstance(event, TurnStartedEvent)]
    assert (started.turn, started.skill) == (1, "theirs")


async def test_a_cancel_while_a_skill_is_read_starts_no_turn(
    chat: Chat, second: RpcClient, gate: Gate, reading: asyncio.Task[list[Any]]
) -> None:
    command = TurnCancelCommand(session_id=chat.session_id)
    result = await second.call(TurnCancelCommand.METHOD, command, TurnCancelResult)
    assert result.cancelled
    with pytest.raises(RpcCallError) as refused:
        await reading
    assert refused.value.error.code == INVALID_PARAMS
    assert chat.events == []
    gate.open.set()
    await chat.turn("hello")  # and the session goes on


async def test_closing_the_session_while_a_skill_is_read_starts_no_turn(
    chat: Chat, second: RpcClient, reading: asyncio.Task[list[Any]]
) -> None:
    command = SessionCloseCommand(session_id=chat.session_id)
    await second.call(SessionCloseCommand.METHOD, command, EmptyResult)
    with pytest.raises(RpcCallError) as refused:
        await reading
    assert refused.value.error.code == SESSION_NOT_FOUND
    assert not [event for event in chat.events if isinstance(event, TurnStartedEvent)]

"""Sessions of hare-core with a sandbox each (docs/design/cloud-native-phase5.md 5.4): the
real SandboxManager, a Kubernetes API in memory, and for each Pod a hare-sandbox process."""

import asyncio
import os
import subprocess
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from tests.integration.conftest import UNREACHABLE, Sandboxes
from tests.sandboxes import CORE_POD, TEMPLATE, FakeKubernetes, environ_of

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.events import SandboxChanged, SessionStarted
from hare_code.agent.llm import LLMReply
from hare_code.agent.memory import read_head
from hare_code.agent.messages import Message
from hare_code.agent.recorder import read_records
from hare_code.agent.tools import ToolSpec
from hare_code.cli.remote import RemoteSession
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.core.workspaces import GitCloner
from hare_code.protocol.commands import (
    EmptyResult,
    RepoSource,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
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
    SandboxChangedEvent,
    ToolFinishedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.sandbox.manager import SandboxManager, Settings
from hare_code.sandbox.template import PodTemplate

SKILL = "---\nname: {0}\ndescription: d\n---\n\n{1}\n"


class Cluster(FakeKubernetes):
    """Runs hare-sandbox for each Pod, all at the same address, so one at a time.

    open: cleared, a new Pod does not get to run, as while its image is pulled.
    """

    def __init__(self, runners: Sandboxes) -> None:
        super().__init__(on_create=self._run, on_delete=self._stop, before_request=self._update)
        self.add(CORE_POD)
        self.asked = asyncio.Event()
        self.open = asyncio.Event()
        self.open.set()
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self._runners = runners

    def _run(self, pod: dict[str, Any]) -> None:
        self.asked.set()
        pod["status"] = {"phase": "Pending"}
        self._update()

    def _update(self) -> None:
        for name, pod in self.pods.items():
            if name == CORE_POD:
                continue
            if name not in self.processes and self.open.is_set():
                process, _ = self._runners.spawn(**environ_of(pod))
                self.processes[name] = process
                pod["status"] = {"phase": "Running", "podIP": "127.0.0.1"}
            process_ = self.processes.get(name)
            if process_ is not None and process_.poll() is not None:
                state = {"terminated": {"reason": "OOMKilled", "exitCode": 137}}
                pod["status"] = {"phase": "Failed", "containerStatuses": [{"state": state}]}

    def _stop(self, pod: dict[str, Any]) -> None:
        if (process := self.processes.get(pod["metadata"]["name"])) is not None:
            process.terminate()
            process.wait(timeout=10)


@pytest.fixture
def cluster(start_sandbox: Sandboxes) -> Iterator[Cluster]:
    yield Cluster(start_sandbox)


class Recorded(EchoLLM):
    """What was sent to the model."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.system = ""

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        self.system = system
        self.sent.append(repr(messages[-1]))
        return await super().complete(system=system, messages=messages, tools=tools)


@pytest.fixture
def llm() -> Recorded:
    return Recorded()


@pytest.fixture
async def server(
    tmp_path: Path, cluster: Cluster, llm: Recorded, git_host: Any, free_port: Callable[[], int]
) -> AsyncIterator[SocketServer]:
    clones = tmp_path / "clones"
    mine = tmp_path / "skills" / "mine" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text(SKILL.format("mine", "From home."))
    (tmp_path / "token").write_text("t")
    settings = Settings(clones, UNREACHABLE, max_sandboxes=1, port=free_port())
    sandboxes = SandboxManager(
        cluster.pods_api(tmp_path / "token"),
        PodTemplate(TEMPLATE),
        settings,
        core_pod=CORE_POD,
    )
    config = Config(
        session_dir=tmp_path / "sessions",
        log_dir=None,
        task_dir=None,
        bash="allow",
        write="off",
        clone_dir=clones,
    )
    environ = {**os.environ, "GIT_SSL_CAINFO": str(git_host.ca_file)}
    sessions = SessionRegistry(
        config,
        make_llm=lambda *_: (llm, "fake LLM"),
        skills_dir=tmp_path / "skills",
        cloner=GitCloner(clones, 20.0, ("GIT_SSL_CAINFO",), environ),
        sandboxes=sandboxes,
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start(sandboxes.start)
    yield server
    cluster.open.set()
    await sessions.aclose()
    await sandboxes.aclose()
    await server.close()
    assert cluster.sandboxes == []


class Chat:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.changed = asyncio.Event()
        self.rpc: RpcClient
        self.created: SessionCreatedResult

    @property
    def session_id(self) -> str:
        return self.created.session_id

    @property
    def workspace(self) -> Path:
        return Path(self.created.workspace)

    def receive(self, params: EventParams) -> None:
        self.events.append(params.event)
        self.changed.set()

    async def open(self, command: SessionCreateCommand | SessionResumeCommand) -> None:
        self.created = await self.rpc.call(
            command.METHOD, command, SessionCreatedResult, timeout=20
        )
        follow = SessionSubscribeCommand(session_id=self.session_id)
        await self.rpc.call(SessionSubscribeCommand.METHOD, follow, SubscribedResult)

    async def close(self) -> None:
        command = SessionCloseCommand(session_id=self.session_id)
        await self.rpc.call(SessionCloseCommand.METHOD, command, EmptyResult)

    async def cancel(self) -> bool:
        command = TurnCancelCommand(session_id=self.session_id)
        result = await self.rpc.call(TurnCancelCommand.METHOD, command, TurnCancelResult)
        return result.cancelled

    async def turn(self, text: str, skill: str | None = None) -> list[Any]:
        """The events of one turn, start to end."""
        self.events.clear()
        given = {} if skill is None else {"skill": skill}
        command = TurnStartCommand(session_id=self.session_id, text=text, **given)
        await self.rpc.call(TurnStartCommand.METHOD, command, TurnStartResult, timeout=20)
        async with asyncio.timeout(20):
            while not any(isinstance(event, TurnFinishedEvent) for event in self.events):
                self.changed.clear()
                await self.changed.wait()
        return self.events

    async def sh(self, command: str) -> ToolFinishedEvent:
        events = await self.turn(f"$ {command}")
        (finished,) = [event for event in events if isinstance(event, ToolFinishedEvent)]
        return finished

    def sandbox(self) -> list[str]:
        return [event.state for event in self.events if isinstance(event, SandboxChangedEvent)]


@pytest.fixture
def repo(git_host: Any) -> RepoSource:
    path = ".hare/skills/theirs/SKILL.md"
    return RepoSource(url=git_host.publish({path: SKILL.format("theirs", "From the repo.")}))


@pytest.fixture
async def chat(server: SocketServer, repo: RepoSource) -> AsyncIterator[Chat]:
    chat = Chat()
    chat.rpc = await RpcClient.connect("127.0.0.1", server.port, on_event=chat.receive)
    await chat.open(SessionCreateCommand(repo=repo))
    yield chat
    await chat.rpc.close()


async def test_a_chat_alone_starts_no_sandbox(chat: Chat, cluster: Cluster, llm: Recorded) -> None:
    await chat.turn("hello")
    assert cluster.created == 0
    assert "only the workspace is kept" in llm.system


async def test_the_sessions_commands_run_in_its_sandbox(chat: Chat, cluster: Cluster) -> None:
    assert not (await chat.sh("echo $PPID $HARE_BASH_RUN > ran")).is_error
    assert chat.sandbox() == ["starting", "ready"]
    (process,) = cluster.processes.values()
    parent, run = (chat.workspace / "ran").read_text().split()
    assert int(parent) == process.pid
    assert run.startswith(f"{chat.session_id}/")

    await chat.sh("echo $PPID > again")
    assert int((chat.workspace / "again").read_text()) == process.pid
    assert (chat.sandbox(), cluster.created) == ([], 1)


async def test_without_the_kubernetes_api_nothing_runs(chat: Chat, cluster: Cluster) -> None:
    cluster.down = True
    finished = await chat.sh("touch ran")
    assert finished.is_error
    assert "the sandbox cannot be started: cannot reach the Kubernetes API" in finished.preview
    assert not (chat.workspace / "ran").exists()
    cluster.down = False
    assert not (await chat.sh("touch ran")).is_error


async def test_a_sandbox_that_dies_in_a_call_is_replaced(chat: Chat, cluster: Cluster) -> None:
    finished = await chat.sh("kill -9 $PPID; sleep 5")
    assert finished.is_error
    assert "the sandbox stopped during the call: it ran out of memory." in finished.preview
    assert "It may have partly completed" in finished.preview
    assert chat.sandbox() == ["starting", "ready", "stopped"]
    assert not (await chat.sh("true")).is_error
    assert cluster.created == 2


async def test_a_workspace_path_is_refused_over_tcp_too(chat: Chat, tmp_path: Path) -> None:
    command = SessionCreateCommand(workspace=str(tmp_path))
    with pytest.raises(RpcCallError) as refused:
        await chat.rpc.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
    assert refused.value.error.code == INVALID_PARAMS
    assert "HARE_SANDBOX" in str(refused.value.error.data)


async def test_a_resumed_session_gets_a_new_sandbox(chat: Chat, cluster: Cluster) -> None:
    await chat.sh("touch kept")
    await chat.close()
    await chat.open(SessionResumeCommand(session_id=chat.session_id))
    assert cluster.sandboxes == []  # before hare-core read the workspace
    assert "kept" in (await chat.sh("ls")).preview
    assert cluster.created == 2

    assert chat.created.session_file is not None
    records = list(read_records(Path(chat.created.session_file)))
    said = [r.event.state for r in records if isinstance(r.event, SandboxChanged)]
    assert said == ["starting", "ready"] * 2  # and it was resumed with those among its events


@pytest.mark.parametrize("elsewhere", ["clones", "clones/s-other/repo"])
async def test_a_session_of_another_workspace_is_not_resumed(
    chat: Chat, tmp_path: Path, elsewhere: str
) -> None:
    """All of clone_dir, or another session's repo: its sandbox would be given that."""
    (tmp_path / elsewhere).mkdir(parents=True, exist_ok=True)
    await chat.close()
    assert chat.created.session_file is not None
    path = Path(chat.created.session_file)
    first = next(iter(read_records(path)))
    assert isinstance(first.event, SessionStarted)
    text = path.read_text()
    path.write_text(text.replace(str(chat.workspace), str(tmp_path / elsewhere)))
    with pytest.raises(RpcCallError) as refused:
        await chat.open(SessionResumeCommand(session_id=chat.session_id))
    assert "whose workspace it cloned" in str(refused.value.error.data)


async def test_cancelling_a_call_that_waits_for_the_sandbox_leaves_none(
    chat: Chat, cluster: Cluster
) -> None:
    cluster.open.clear()
    command = TurnStartCommand(session_id=chat.session_id, text="$ touch ran")
    await chat.rpc.call(TurnStartCommand.METHOD, command, TurnStartResult)
    async with asyncio.timeout(5):
        await cluster.asked.wait()
    assert await chat.cancel()
    await no_sandbox(cluster)
    assert not (chat.workspace / "ran").exists()


async def no_sandbox(cluster: Cluster) -> None:
    async with asyncio.timeout(5):
        while cluster.sandboxes:
            await asyncio.sleep(0.01)


# ---- skills ----


async def test_a_skill_the_user_asks_for_is_read_by_the_sandbox_if_the_projects(
    chat: Chat, llm: Recorded, cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[Path] = []

    def watched(path: Path, max_bytes: int) -> tuple[bytes, int, str]:
        read.append(path)
        return read_head(path, max_bytes)

    monkeypatch.setattr("hare_code.agent.skills.read_head", watched)  # in this process only

    await chat.turn("now", skill="mine")
    assert "From home." in llm.sent[0]
    assert cluster.created == 0
    assert len(read) == 1

    llm.sent.clear()
    await chat.turn("now", skill="theirs")
    assert "From the repo." in llm.sent[0]
    assert cluster.created == 1
    assert len(read) == 1  # not one file of the workspace


async def test_a_project_skill_that_is_gone_starts_no_turn(chat: Chat) -> None:
    (chat.workspace / ".hare" / "skills" / "theirs" / "SKILL.md").unlink()
    with pytest.raises(RpcCallError) as refused:
        await chat.turn("now", skill="theirs")
    assert "skill 'theirs' cannot be read now" in str(refused.value.error.data)
    assert not [event for event in chat.events if isinstance(event, TurnStartedEvent)]
    await chat.turn("hello")


# ---- while the sandbox takes its time to start, and a skill waits for it ----


@pytest.fixture
async def reading(chat: Chat, cluster: Cluster) -> asyncio.Task[list[Any]]:
    cluster.open.clear()
    turn = asyncio.create_task(chat.turn("now", skill="theirs"))
    async with asyncio.timeout(5):
        await cluster.asked.wait()
    return turn


async def test_a_second_turn_is_refused_while_a_skill_is_read(
    chat: Chat, cluster: Cluster, reading: asyncio.Task[list[Any]]
) -> None:
    command = TurnStartCommand(session_id=chat.session_id, text="me first")
    with pytest.raises(RpcCallError) as refused:  # on the same connection, and at once
        await chat.rpc.call(TurnStartCommand.METHOD, command, TurnStartResult)
    assert refused.value.error.code == TURN_IN_PROGRESS
    cluster.open.set()
    (started,) = [event for event in await reading if isinstance(event, TurnStartedEvent)]
    assert (started.turn, started.skill) == (1, "theirs")


async def test_a_cancel_while_a_skill_is_read_starts_no_turn(
    chat: Chat, cluster: Cluster, reading: asyncio.Task[list[Any]]
) -> None:
    assert await chat.cancel()  # the sandbox is still not there
    with pytest.raises(RpcCallError) as refused:
        await reading
    assert refused.value.error.code == INVALID_PARAMS
    assert not [event for event in chat.events if isinstance(event, TurnStartedEvent)]
    await no_sandbox(cluster)
    cluster.open.set()
    await chat.turn("hello")  # and the session goes on


async def test_closing_the_session_while_a_skill_is_read_starts_no_turn(
    chat: Chat, cluster: Cluster, reading: asyncio.Task[list[Any]]
) -> None:
    await chat.close()
    with pytest.raises(RpcCallError) as refused:
        await reading
    assert refused.value.error.code == SESSION_NOT_FOUND
    assert not [event for event in chat.events if isinstance(event, TurnStartedEvent)]
    await no_sandbox(cluster)


async def test_a_client_that_leaves_does_not_stop_the_turn_it_asked_for(
    chat: Chat, cluster: Cluster, llm: Recorded
) -> None:
    cluster.open.clear()
    turn = asyncio.create_task(chat.turn("now", skill="theirs"))
    async with asyncio.timeout(5):
        await cluster.asked.wait()
    await chat.rpc.close()
    await asyncio.gather(turn, return_exceptions=True)
    cluster.open.set()
    async with asyncio.timeout(5):
        while not llm.sent:
            await asyncio.sleep(0.01)
    assert "From the repo." in llm.sent[0]


# ---- clients: a start that takes longer than they wait for other replies ----


async def test_hare_chat_waits_for_a_skill_as_long_as_it_takes(
    server: SocketServer, cluster: Cluster, repo: RepoSource, llm: Recorded
) -> None:
    events: list[Any] = []
    session = await RemoteSession.open(
        "127.0.0.1",
        server.port,
        SessionCreateCommand(repo=repo),
        on_event=lambda params: events.append(params.event),
        timeout=0.3,
        open_timeout=20,
    )
    try:
        cluster.open.clear()
        turn = asyncio.create_task(session.run_turn("/theirs now"))
        async with asyncio.timeout(5):
            await cluster.asked.wait()
        await asyncio.sleep(0.5)
        assert not turn.done()
        cluster.open.set()
        await turn
        assert "From the repo." in llm.sent[0]

        # Ctrl-C while the next one waits: nothing is left running.
        await session.run_turn("$ kill -9 $PPID")
        cluster.open.clear()
        cluster.asked.clear()
        turn = asyncio.create_task(session.run_turn("/theirs again"))
        async with asyncio.timeout(5):
            await cluster.asked.wait()
        turn.cancel()
        await asyncio.wait({turn}, timeout=5)
        assert turn.cancelled()
        await no_sandbox(cluster)
        started = [event for event in events if isinstance(event, TurnStartedEvent)]
        assert len(started) == 2
    finally:
        await session.aclose()

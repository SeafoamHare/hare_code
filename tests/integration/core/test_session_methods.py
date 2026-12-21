"""A whole turn: session.create, session.subscribe, turn.start, events, session.close.

The turn and the replay run over both transports, TCP and WebSocket: the same requests
must bring the same results (docs/design/cloud-native-phase3.md 5.3). Over WebSocket the
workspace is a clone of a repo holding the same README, since a remote client cannot name
a path (docs/adr/0010-remote-connections-have-a-permission-cap.md).
"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from hare_code.agent.events import TurnStarted
from hare_code.agent.recorder import read_records
from hare_code.agent.runner import REPLAY_BUFFER_EVENTS
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import (
    EmptyResult,
    RepoSource,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SubscribedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import LLM_UNAVAILABLE, SESSION_NOT_FOUND, JsonRpcRequest
from hare_code.protocol.events import (
    EventNotification,
    EventParams,
    TurnStartedEvent,
    parse_server_line,
)
from hare_code.protocol.transport import MAX_LINE_BYTES, WsEndpoint
from hare_code.rpc_client import EventHandler, RpcCallError, RpcClient

TRANSPORTS = pytest.mark.parametrize("transport", ["tcp", "ws"])


async def connect(
    server: SocketServer, transport: str, ws: WsEndpoint, on_event: EventHandler | None = None
) -> RpcClient:
    """A client of agent_server over "tcp" or "ws" (its WebSocket listener, at ws)."""
    endpoint = ws if transport == "ws" else None
    return await RpcClient.connect("127.0.0.1", server.port, on_event=on_event, ws=endpoint)


class Inbox:
    """The events a client receives, and a way to wait for one."""

    def __init__(self) -> None:
        self.events: list[EventParams] = []
        self._changed = asyncio.Event()

    def __call__(self, params: EventParams) -> None:
        self.events.append(params)
        self._changed.set()

    @property
    def kinds(self) -> list[str]:
        return [e.event.type for e in self.events]

    async def until(self, kind: str) -> None:
        async with asyncio.timeout(2):
            while kind not in self.kinds:
                self._changed.clear()
                await self._changed.wait()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


@pytest.fixture
def where(transport: str, workspace: Path, git_host: Any) -> Path | str:
    """The workspace for transport: the path over TCP, a repo with the same README over
    WebSocket."""
    if transport == "tcp":
        return workspace
    return str(git_host.publish({"README.md": (workspace / "README.md").read_text()}))


async def create(client: RpcClient, workspace: Path | str) -> SessionCreatedResult:
    """A session in workspace: a path, or a str that is a repo's URL."""
    if isinstance(workspace, Path):
        command = SessionCreateCommand(workspace=str(workspace))
    else:
        command = SessionCreateCommand(repo=RepoSource(url=workspace))
    return await client.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)


@TRANSPORTS
async def test_a_turn(
    agent_server: SocketServer,
    where: Path | str,
    session_dir: Path,
    transport: str,
    ws_endpoint: WsEndpoint,
) -> None:
    inbox = Inbox()
    async with await connect(agent_server, transport, ws_endpoint, inbox) as client:
        created = await create(client, where)
        session_id = created.session_id
        subscribe = SessionSubscribeCommand(session_id=session_id)
        await client.call(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)

        start = TurnStartCommand(session_id=session_id, text="How long is README.md?")
        started = await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
        await inbox.until("turn.finished")

        close = SessionCloseCommand(session_id=session_id)
        await client.call(SessionCloseCommand.METHOD, close, EmptyResult)
        with pytest.raises(RpcCallError) as caught:
            await client.call(TurnStartCommand.METHOD, start, TurnStartResult)

    assert started.turn == 1
    assert inbox.kinds == [
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "tool.finished",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    assert {e.session_id for e in inbox.events} == {session_id}
    assert [e.seq for e in inbox.events] == list(range(2, 10))  # 1: session.started
    assert caught.value.error.code == SESSION_NOT_FOUND
    # The session file has the same turn, and session.close closed it.
    assert created.session_file is not None
    assert Path(created.session_file).parent == session_dir
    recorded = [r.event.type for r in read_records(Path(created.session_file))]
    assert recorded == ["session.started", *inbox.kinds]


@TRANSPORTS
async def test_another_connection_can_watch_and_replay(
    agent_server: SocketServer, where: Path | str, transport: str, ws_endpoint: WsEndpoint
) -> None:
    driver = Inbox()
    watcher = Inbox()
    async with (
        await connect(agent_server, transport, ws_endpoint, driver) as client,
        await connect(agent_server, transport, ws_endpoint, watcher) as other,
    ):
        session_id = (await create(client, where)).session_id
        subscribe = SessionSubscribeCommand(session_id=session_id)
        await client.call(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)
        start = TurnStartCommand(session_id=session_id, text="hello")
        await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
        await driver.until("turn.finished")

        replay = SessionSubscribeCommand(session_id=session_id, since_seq=0)
        result = await other.call(SessionSubscribeCommand.METHOD, replay, SubscribedResult)
        await watcher.until("turn.finished")

    assert (result.last_seq, result.replay_from, result.turn_running) == (5, 1, False)
    # The replay starts with session.started, which came before the driver subscribed.
    assert watcher.events[0].event.type == "session.started"
    assert watcher.events[1:] == driver.events


async def test_a_text_almost_as_long_as_a_line_does_not_make_the_session_unwatchable(
    agent_server: SocketServer, workspace: Path
) -> None:
    """The request fits a line, but turn.started wraps the same text in more bytes."""
    driver = Inbox()
    watcher = Inbox()
    text = "x" * (MAX_LINE_BYTES - 150)
    port = agent_server.port
    async with (
        await RpcClient.connect("127.0.0.1", port, on_event=driver) as client,
        await RpcClient.connect("127.0.0.1", port, on_event=watcher) as other,
    ):
        created = await create(client, workspace)
        session_id = created.session_id
        subscribe = SessionSubscribeCommand(session_id=session_id)
        await client.call(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)
        start = TurnStartCommand(session_id=session_id, text=text)
        await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
        await driver.until("turn.finished")

        replay = SessionSubscribeCommand(session_id=session_id, since_seq=0)
        await other.call(SessionSubscribeCommand.METHOD, replay, SubscribedResult)
        await watcher.until("turn.finished")

    assert watcher.events[1:] == driver.events  # [0]: session.started
    started = driver.events[0].event
    assert isinstance(started, TurnStartedEvent)
    assert started.truncated and text.startswith(started.text)
    # Only the line is cut: the session file keeps every character.
    assert created.session_file is not None
    recorded = list(read_records(Path(created.session_file)))[1].event  # [0]: session.started
    assert isinstance(recorded, TurnStarted)
    assert recorded.text == text


async def test_requests_sent_together_do_not_overflow_the_connection(
    agent_server: SocketServer, workspace: Path
) -> None:
    """Each replay alone fits the connection's queue; ten at once are far more than it holds."""
    subscribes = 10
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        session_id = (await create(client, workspace)).session_id
        start = TurnStartCommand(session_id=session_id, text="hi")
        for _ in range(REPLAY_BUFFER_EVENTS // 4):  # 4 events a turn
            await client.call(TurnStartCommand.METHOD, start, TurnStartResult)

        params: dict[str, JsonValue] = {"session_id": session_id, "since_seq": 0}
        lines = [
            JsonRpcRequest(jsonrpc="2.0", id=i, method="session.subscribe", params=params)
            for i in range(subscribes)
        ]
        reader, writer = await asyncio.open_connection("127.0.0.1", agent_server.port)
        writer.write(b"".join(line.model_dump_json().encode() + b"\n" for line in lines))
        await asyncio.sleep(0.1)  # all of them arrive before this client reads a line

        seqs: list[int] = []
        replies: list[object] = []
        async with asyncio.timeout(10):
            while len(replies) < subscribes:
                message = parse_server_line(await reader.readline())
                if isinstance(message, EventNotification):
                    seqs.append(message.params.seq)
                else:
                    replies.append(message.id)
        writer.close()

    assert replies == list(range(subscribes))
    # session.started and REPLAY_BUFFER_EVENTS turn events: the buffer keeps the last ones.
    assert seqs == list(range(2, REPLAY_BUFFER_EVENTS + 2)) * subscribes


async def test_errors_reach_the_client_and_keep_the_connection(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        nim = SessionCreateCommand(workspace=str(workspace), llm="nim")
        with pytest.raises(RpcCallError) as caught:
            await client.call(SessionCreateCommand.METHOD, nim, SessionCreatedResult)

        created = await create(client, workspace)

    assert caught.value.error.code == LLM_UNAVAILABLE
    assert created.session_id.startswith("s-")

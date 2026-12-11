"""The overview over TCP: one connection watches while another runs a session."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from hare_code.config import Config
from hare_code.core.app import serve
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.events import EventParams, SessionUpdatedEvent
from hare_code.rpc_client import AgentUnavailable, RpcClient


class Inbox:
    def __init__(self) -> None:
        self.events: list[EventParams] = []
        self._changed = asyncio.Event()

    def __call__(self, params: EventParams) -> None:
        self.events.append(params)
        self._changed.set()

    @property
    def kinds(self) -> list[str]:
        return [e.event.type for e in self.events]

    async def until(self, count: int) -> None:
        async with asyncio.timeout(2):
            while len(self.events) < count:
                self._changed.clear()
                await self._changed.wait()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


async def subscribe(client: RpcClient) -> CoreSubscribedResult:
    command = CoreSubscribeCommand()
    return await client.call(CoreSubscribeCommand.METHOD, command, CoreSubscribedResult)


async def create(client: RpcClient, workspace: Path) -> str:
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    created = await client.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
    return created.session_id


async def test_the_overview_follows_another_clients_session(
    agent_server: SocketServer, workspace: Path
) -> None:
    overview = Inbox()
    port = agent_server.port
    async with (
        await RpcClient.connect("127.0.0.1", port, on_event=overview) as watcher,
        await RpcClient.connect("127.0.0.1", port) as driver,
    ):
        snapshot = await subscribe(watcher)

        session_id = await create(driver, workspace)
        start = TurnStartCommand(session_id=session_id, text="hello")
        await driver.call(TurnStartCommand.METHOD, start, TurnStartResult)
        await overview.until(3)
        close = SessionCloseCommand(session_id=session_id)
        await driver.call(SessionCloseCommand.METHOD, close, EmptyResult)
        await overview.until(4)

    assert (snapshot.last_seq, snapshot.sessions) == (0, [])
    assert overview.kinds == [
        "session.created",
        "session.updated",
        "session.updated",
        "session.closed",
    ]
    assert [e.seq for e in overview.events] == [1, 2, 3, 4]
    assert {e.session_id for e in overview.events} == {session_id}
    running, idle = (e.event for e in overview.events[1:3])
    assert isinstance(running, SessionUpdatedEvent)
    assert isinstance(idle, SessionUpdatedEvent)
    assert (running.summary.state, running.summary.turns) == ("running", 1)
    assert (idle.summary.state, idle.summary.last_outcome) == ("idle", "finished")


async def test_a_late_watcher_gets_the_sessions_as_a_snapshot(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
        session_id = await create(client, workspace)

        snapshot = await subscribe(client)

    assert snapshot.last_seq == 1
    assert [s.session_id for s in snapshot.sessions] == [session_id]
    assert snapshot.sessions[0].state == "idle"


async def connect_when_up(port: int, on_event: Inbox) -> RpcClient:
    async with asyncio.timeout(2):
        while True:
            try:
                return await RpcClient.connect("127.0.0.1", port, on_event=on_event)
            except AgentUnavailable:
                await asyncio.sleep(0.01)


async def test_shutting_down_announces_each_close_before_hanging_up(
    free_port: Callable[[], int], workspace: Path
) -> None:
    port = free_port()
    stop = asyncio.Event()
    config = Config(port=port, session_dir=None, log_dir=None)
    serving = asyncio.create_task(serve(config, stop, grace=1))
    overview = Inbox()

    async with await connect_when_up(port, overview) as client:
        session_id = await create(client, workspace)
        await subscribe(client)

        stop.set()
        async with asyncio.timeout(3):
            why = await client.wait_closed()

    await asyncio.wait_for(serving, timeout=3)
    assert [(e.event.type, e.session_id) for e in overview.events] == [
        ("session.closed", session_id)
    ]
    assert why == "was closed by the agent"

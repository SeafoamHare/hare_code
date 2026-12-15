"""bash over real TCP: one client runs the turn, others may answer its approval.

hare-core runs in this test's loop; EchoLLM turns `$ command` into a bash call, and the
command really runs once approved.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hare_code.agent.recorder import read_records
from hare_code.cli.remote import RemoteSession
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
    SessionSubscribeCommand,
    SubscribedResult,
    ToolApproveCommand,
    ToolApproveResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import Decision
from hare_code.protocol.events import (
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    Event,
    EventParams,
    ToolFinishedEvent,
    TurnFinishedEvent,
)
from hare_code.rpc_client import RpcClient


@pytest.fixture
async def server(tmp_path: Path) -> AsyncIterator[SocketServer]:
    config = Config(
        session_dir=tmp_path / "sessions", log_dir=None, task_dir=None, bash="ask", write="off"
    )
    sessions = SessionRegistry(config)
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    yield server
    await server.close()
    await sessions.aclose()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


class Client:
    """A connection that keeps every event it is sent."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self._changed = asyncio.Event()
        self.rpc: RpcClient | None = None

    def receive(self, params: EventParams) -> None:
        self.events.append(params.event)
        self._changed.set()

    def of[E](self, kind: type[E]) -> list[E]:
        return [e for e in self.events if isinstance(e, kind)]

    async def until[E](self, kind: type[E], count: int = 1) -> list[E]:
        async with asyncio.timeout(5):
            while len(self.of(kind)) < count:
                self._changed.clear()
                await self._changed.wait()
        return self.of(kind)

    async def approve(self, session_id: str, call_id: str, decision: str) -> bool:
        assert self.rpc is not None
        command = ToolApproveCommand.model_validate(
            {"session_id": session_id, "call_id": call_id, "decision": decision}
        )
        result = await self.rpc.call(ToolApproveCommand.METHOD, command, ToolApproveResult)
        return result.accepted

    async def close(self) -> None:
        if self.rpc is not None:
            await self.rpc.close()


async def connect(server: SocketServer) -> Client:
    client = Client()
    client.rpc = await RpcClient.connect("127.0.0.1", server.port, on_event=client.receive)
    return client


async def subscribe(client: Client, session_id: str) -> None:
    assert client.rpc is not None
    command = SessionSubscribeCommand(session_id=session_id, since_seq=0)
    await client.rpc.call(SessionSubscribeCommand.METHOD, command, SubscribedResult)


async def start_turn(client: Client, session_id: str, text: str) -> None:
    assert client.rpc is not None
    command = TurnStartCommand(session_id=session_id, text=text)
    await client.rpc.call(TurnStartCommand.METHOD, command, TurnStartResult)


async def new_session(client: Client, workspace: Path) -> SessionCreatedResult:
    assert client.rpc is not None
    command = SessionCreateCommand(workspace=str(workspace))
    created = await client.rpc.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
    await subscribe(client, created.session_id)
    return created


async def test_another_client_approves_and_the_command_runs(
    server: SocketServer, workspace: Path
) -> None:
    driver, approver = await connect(server), await connect(server)
    try:
        created = await new_session(driver, workspace)
        session_id = created.session_id
        await subscribe(approver, session_id)
        await start_turn(driver, session_id, "$ echo ran > proof")
        (request,) = await approver.until(ApprovalRequestedEvent)
        assert request.command == "echo ran > proof"

        assert await approver.approve(session_id, request.call_id, "allow")
        await driver.until(TurnFinishedEvent)
    finally:
        await driver.close()
        await approver.close()

    assert (workspace / "proof").read_text() == "ran\n"
    (resolved,) = [e for e in driver.events if isinstance(e, ApprovalResolvedEvent)]
    assert (resolved.decision, resolved.by) == ("allow", "c2")
    (finished,) = [e for e in driver.events if isinstance(e, ToolFinishedEvent)]
    assert (finished.is_error, finished.preview) == (False, "exit code 0\n(no output)")

    # The session file says who approved it, for `hare replay`.
    assert created.session_file is not None
    kinds = [r.event.type for r in read_records(Path(created.session_file))]
    assert kinds.index("approval.requested") < kinds.index("approval.resolved")


async def test_two_answers_at_once_only_one_counts(server: SocketServer, workspace: Path) -> None:
    a, b = await connect(server), await connect(server)
    try:
        session_id = (await new_session(a, workspace)).session_id
        await subscribe(b, session_id)
        await start_turn(a, session_id, "$ touch made")
        (request,) = await b.until(ApprovalRequestedEvent)
        accepted = await asyncio.gather(
            a.approve(session_id, request.call_id, "deny"),
            b.approve(session_id, request.call_id, "allow"),
        )
        await a.until(TurnFinishedEvent)
    finally:
        await a.close()
        await b.close()

    assert sorted(accepted) == [False, True]
    (resolved,) = [e for e in a.events if isinstance(e, ApprovalResolvedEvent)]
    winner = "deny" if accepted[0] else "allow"
    assert resolved.decision == winner
    assert (workspace / "made").exists() == (winner == "allow")


async def test_allowed_for_the_session_is_not_asked_again(
    server: SocketServer, workspace: Path
) -> None:
    client = await connect(server)
    try:
        session_id = (await new_session(client, workspace)).session_id
        await start_turn(client, session_id, "$ echo again >> log")
        (request,) = await client.until(ApprovalRequestedEvent)
        assert await client.approve(session_id, request.call_id, "allow_session")
        await client.until(TurnFinishedEvent)

        await start_turn(client, session_id, "$ echo again >> log")
        await client.until(TurnFinishedEvent, count=2)
    finally:
        await client.close()

    assert (workspace / "log").read_text() == "again\nagain\n"
    resolved = [(e.decision, e.by) for e in client.events if isinstance(e, ApprovalResolvedEvent)]
    assert resolved == [("allow_session", "c1"), ("allow", "session")]


# ---- hare chat's side: RemoteSession answers, or stops asking ----


async def test_remote_session_sends_what_its_person_answers(
    server: SocketServer, workspace: Path
) -> None:
    asked: list[str] = []

    async def ask(request: ApprovalRequestedEvent) -> tuple[Decision, str | None]:
        asked.append(request.command)
        return "deny", "the user denied it: not now"

    events: list[Event] = []
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    session = await RemoteSession.open(
        "127.0.0.1", server.port, command, on_event=lambda p: events.append(p.event), ask=ask
    )
    try:
        await session.run_turn("$ touch made")
    finally:
        await session.aclose()

    assert asked == ["touch made"]
    (resolved,) = [e for e in events if isinstance(e, ApprovalResolvedEvent)]
    assert (resolved.decision, resolved.reason) == ("deny", "the user denied it: not now")
    assert not (workspace / "made").exists()


async def test_remote_session_stops_asking_when_someone_else_answers(
    server: SocketServer, workspace: Path
) -> None:
    asking = asyncio.Event()
    withdrawn = asyncio.Event()

    async def ask(_: ApprovalRequestedEvent) -> tuple[Decision, str | None]:
        asking.set()
        try:
            await asyncio.Event().wait()  # the person never answers here
        except asyncio.CancelledError:
            withdrawn.set()
            raise
        raise AssertionError("unreachable")

    command = SessionCreateCommand(workspace=str(workspace), record=False)
    session = await RemoteSession.open(
        "127.0.0.1", server.port, command, on_event=lambda _: None, ask=ask
    )
    other = await connect(server)
    try:
        await subscribe(other, session.session_id)
        turn = asyncio.create_task(session.run_turn("$ touch made"))
        async with asyncio.timeout(5):
            await asking.wait()
        (request,) = await other.until(ApprovalRequestedEvent)
        assert await other.approve(session.session_id, request.call_id, "allow")
        async with asyncio.timeout(5):
            await turn
    finally:
        await other.close()
        await session.aclose()

    assert withdrawn.is_set()
    assert (workspace / "made").exists()


async def test_a_resumed_session_asks_again_what_was_allowed_for_it(
    server: SocketServer, workspace: Path
) -> None:
    # An allow_session holds while the session runs; resuming starts a new run of it
    # (docs/design/session-resume.md 5.6).
    client = await connect(server)
    try:
        session_id = (await new_session(client, workspace)).session_id
        await start_turn(client, session_id, "$ echo again >> log")
        (request,) = await client.until(ApprovalRequestedEvent)
        assert await client.approve(session_id, request.call_id, "allow_session")
        await client.until(TurnFinishedEvent)
        assert client.rpc is not None
        close = SessionCloseCommand(session_id=session_id)
        await client.rpc.call(SessionCloseCommand.METHOD, close, EmptyResult)

        resume = SessionResumeCommand(session_id=session_id)
        await client.rpc.call(SessionResumeCommand.METHOD, resume, SessionCreatedResult)
        await subscribe(client, session_id)  # replays the file's last events
        client.events.clear()
        await start_turn(client, session_id, "$ echo again >> log")
        (request,) = await client.until(ApprovalRequestedEvent)
        assert await client.approve(session_id, request.call_id, "allow")
        await client.until(TurnFinishedEvent)
    finally:
        await client.close()

    assert (workspace / "log").read_text() == "again\nagain\n"

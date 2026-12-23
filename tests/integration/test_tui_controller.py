"""TuiController against a real hare-core over TCP, shown on a View that only records.

What `hare tui` does, whatever it looks like (docs/design/tui-scrollback.md 6): watching,
switching, approving, closing. The controller and the server share this test's event loop;
the server is the in-process agent_server, one built here, or a scripted one for what the
real one does only at the wrong moment.
"""

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLMReply
from hare_code.agent.messages import Message
from hare_code.agent.policy import DEFAULT_RULES, Rule, parse_rules
from hare_code.agent.tools import ToolSpec
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    EmptyResult,
    RepoSource,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    ToolApproveCommand,
    ToolApproveResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import SessionSummary, ToolMode
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.protocol.transport import MAX_LINE_BYTES, WsEndpoint
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.tui.controller import TuiController


class FakeView:
    """Remembers what it is told. transcripts: one (session id, lines) per watch."""

    def __init__(self) -> None:
        self.transcripts: list[tuple[str | None, list[str]]] = [(None, [])]
        self.sessions: dict[str, SessionSummary] = {}
        self.status = ""
        self.waiting: str | None = None
        self.waiting_label: str | None = None
        self.notices: list[tuple[str, bool]] = []
        self.failure: str | None = None
        self.quitted = False

    def show_line(self, text: str) -> None:
        self.transcripts[-1][1].append(text)

    def start_transcript(self, summary: SessionSummary) -> None:
        self.transcripts.append((summary.session_id, []))

    def session_changed(self, summary: SessionSummary) -> None:
        self.sessions[summary.session_id] = summary

    def session_removed(self, session_id: str) -> None:
        del self.sessions[session_id]

    def set_status(self, text: str) -> None:
        self.status = text

    def set_waiting(self, tool: str | None, label: str | None = None) -> None:
        self.waiting = tool
        self.waiting_label = label

    def inform(self, message: str, *, error: bool = False) -> None:
        self.notices.append((message, error))

    def fail(self, message: str) -> None:
        self.failure = message

    def quit(self) -> None:
        self.quitted = True

    def transcript(self) -> str:
        """The current watch's lines, as one text; durations made 0ms."""
        text = "".join(f"{line}\n" for line in self.transcripts[-1][1])
        return re.sub(r"  \d+ms", "  0ms", text)

    def notes(self) -> list[str]:
        return [message for message, _ in self.notices]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


@contextlib.asynccontextmanager
async def running(
    port: int, workspace: Path, *, timeout: float = 5.0
) -> AsyncIterator[tuple[TuiController, FakeView]]:
    view = FakeView()
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    controller = TuiController(view, "127.0.0.1", port, command, timeout=timeout)
    await controller.start()
    try:
        yield controller, view
    finally:
        await controller.aclose()


async def until(check: Callable[[], bool], timeout: float = 3) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def state(view: FakeView, session_id: str) -> str:
    return view.sessions[session_id].state


class FirstCallHangs:
    """The first LLM call never returns; later ones answer like EchoLLM."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        self.calls += 1
        if self.calls == 1:
            await asyncio.Event().wait()
        return await EchoLLM().complete(system=system, messages=messages, tools=tools)


@pytest.fixture
async def hanging_server() -> AsyncIterator[SocketServer]:
    """hare-core whose sessions' first LLM call never returns."""
    llm = FirstCallHangs()
    sessions = SessionRegistry(
        Config(session_dir=None, log_dir=None),
        make_llm=lambda choice, model, observe: (llm, "fake LLM"),
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    yield server
    await sessions.aclose()
    await server.close()


@contextlib.asynccontextmanager
async def core(
    bash: ToolMode = "off", write: ToolMode = "off", rules: Sequence[Rule] = DEFAULT_RULES
) -> AsyncIterator[int]:
    """A real hare-core with these approval modes and rules; EchoLLM runs `$ ...` and writes
    `> f: x`."""
    config = Config(session_dir=None, log_dir=None, task_dir=None, bash=bash, write=write)
    sessions = SessionRegistry(config, rules=rules)
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    try:
        yield server.port
    finally:
        await sessions.aclose()
        await server.close()


# ---- another client ----


async def other_session(port: int, workspace: Path, *questions: str) -> str:
    """A session made and driven by another client, which then hangs up."""
    async with await RpcClient.connect("127.0.0.1", port) as client:
        command = SessionCreateCommand(workspace=str(workspace), record=False)
        created = await client.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
        for text in questions:
            start = TurnStartCommand(session_id=created.session_id, text=text)
            await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
            await asyncio.sleep(0.05)  # EchoLLM answers at once
    return created.session_id


async def exists(port: int, session_id: str) -> bool:
    async with await RpcClient.connect("127.0.0.1", port) as client:
        try:
            close = SessionCloseCommand(session_id=session_id)
            await client.call(SessionCloseCommand.METHOD, close, EmptyResult)
        except RpcCallError as exc:
            assert exc.error.code == SESSION_NOT_FOUND
            return False
        return True


# ---- a chat ----


async def test_a_question_starts_a_session_and_shows_its_turn(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert view.status == f"No session yet: Enter starts one in {workspace}"

        assert await tui.submit("How long is README.md?")
        await until(lambda: "README.md: 3 lines" in view.transcript())
        (session_id,) = view.sessions
        await until(lambda: state(view, session_id) == "idle")

        assert view.transcript() == (
            "> How long is README.md?\n"
            "  -> read_file path=README.md\n"
            "  ok read_file  0ms\n"
            "(fake LLM) README.md: 3 lines\n"
            "\n"  # a blank line ends each turn, as in hare chat
        )
        assert view.status == f"{session_id} · fake LLM · {workspace}"
        assert view.sessions[session_id].last_outcome == "finished"

        assert await tui.submit("hello")
        await until(lambda: "You said: hello" in view.transcript())
        assert len(view.sessions) == 1  # the same session


async def test_blank_text_is_not_sent(agent_server: SocketServer, workspace: Path) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert not await tui.submit("   ")
        assert view.sessions == {}


async def test_sessions_already_running_show_up_and_the_first_is_replayed(
    agent_server: SocketServer, workspace: Path
) -> None:
    session_id = await other_session(agent_server.port, workspace, "hello")

    async with running(agent_server.port, workspace) as (_, view):
        await until(lambda: "You said: hello" in view.transcript())

        assert view.sessions[session_id].turns == 1
        assert view.transcripts[-1][0] == session_id
        assert view.transcript() == "> hello\n(fake LLM) You said: hello\n\n"


async def test_a_session_with_a_text_too_long_for_a_line_can_be_watched(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "x" * (MAX_LINE_BYTES - 150), "hello")

    async with running(agent_server.port, workspace) as (_, view):
        await until(lambda: "You said: hello" in view.transcript())
        assert "too long to send whole" in view.transcript()
    assert view.failure is None


async def test_another_clients_new_session_is_watched_when_none_is(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        session_id = await other_session(agent_server.port, workspace, "hi there")

        await until(lambda: "You said: hi there" in view.transcript())
        assert tui.watching == session_id


async def test_watching_another_session_replays_that_one(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "first session")
    second = await other_session(agent_server.port, workspace, "second session")

    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: "first session" in view.transcript())

        await tui.watch(second)
        await until(lambda: "second session" in view.transcript())

        assert "first session" not in view.transcript()
        assert view.status.startswith(second)


async def test_returning_to_a_session_shows_only_what_is_new(
    agent_server: SocketServer, workspace: Path
) -> None:
    first = await other_session(agent_server.port, workspace, "one")
    second = await other_session(agent_server.port, workspace, "elsewhere")

    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: "You said: one" in view.transcript())
        await tui.watch(second)
        await until(lambda: "You said: elsewhere" in view.transcript())

        await tui.watch(first)
        assert view.transcripts[-1] == (first, ["(nothing new)"])

        await tui.watch(second)
        async with await RpcClient.connect("127.0.0.1", agent_server.port) as client:
            start = TurnStartCommand(session_id=first, text="two")
            await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
            await asyncio.sleep(0.05)
        await tui.watch(first)
        await until(lambda: "You said: two" in view.transcript())
        assert view.transcript() == "> two\n(fake LLM) You said: two\n\n"


async def test_cancel_turn_stops_the_running_turn(
    hanging_server: SocketServer, workspace: Path
) -> None:
    async with running(hanging_server.port, workspace) as (tui, view):
        await tui.submit("first")
        await until(lambda: "> first" in view.transcript())
        (session_id,) = view.sessions
        await until(lambda: state(view, session_id) == "running")

        await tui.cancel_turn()
        await until(lambda: "! cancelled" in view.transcript())
        await until(lambda: state(view, session_id) == "idle")
        assert view.sessions[session_id].last_outcome == "cancelled"

        await tui.cancel_turn()
        assert view.notes() == ["No turn is running in this session."]

        await tui.submit("second")
        await until(lambda: "You said: firstsecond" in view.transcript())


async def test_a_new_session_is_watched(agent_server: SocketServer, workspace: Path) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        await tui.submit("hello")
        await until(lambda: "You said: hello" in view.transcript())
        first = tui.watching

        await tui.new_session()
        assert len(view.sessions) == 2
        assert tui.watching not in (None, first)
        assert view.transcript() == ""
        await tui.submit("again")
        await until(lambda: "You said: again" in view.transcript())


async def test_over_websocket_each_new_session_works_in_its_own_clone(
    agent_server: SocketServer, ws_endpoint: WsEndpoint, git_host: Any, tmp_path: Path
) -> None:
    url = git_host.publish({"README.md": "one\ntwo\n"})
    view = FakeView()
    command = SessionCreateCommand(repo=RepoSource(url=url), record=False)
    tui = TuiController(view, "127.0.0.1", 0, command, ws=ws_endpoint, create_timeout=30.0)
    await tui.start()
    try:
        assert view.status == f"No session yet: Enter starts one in a clone of {url}"
        assert await tui.submit("How long is README.md?")
        await until(lambda: "README.md: 2 lines" in view.transcript())
        first = tui.watching
        await tui.new_session()
        second = tui.watching
    finally:
        await tui.aclose()

    assert first is not None and second not in (None, first)
    clones = tmp_path / "clones"
    assert sorted(p.name for p in clones.iterdir()) == sorted([first, second])
    assert {sid: v.workspace for sid, v in view.sessions.items()} == {
        sid: str(clones / sid / "repo") for sid in (first, second)
    }


async def test_close_session_closes_the_watched_one(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        await tui.submit("hello")
        (session_id,) = view.sessions

        await tui.close_session()
        await until(lambda: view.sessions == {})
        assert tui.watching is None

    assert not await exists(agent_server.port, session_id)


async def test_closing_ends_only_the_sessions_it_created(
    agent_server: SocketServer, workspace: Path
) -> None:
    theirs = await other_session(agent_server.port, workspace)
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: len(view.sessions) == 1)
        await tui.new_session()
        mine = tui.watching
        assert mine is not None and mine != theirs

    assert not await exists(agent_server.port, mine)
    assert await exists(agent_server.port, theirs)


# ---- hare-core missing or gone ----


async def test_no_hare_core_fails_and_says_why(
    free_port: Callable[[], int], workspace: Path
) -> None:
    async with running(free_port(), workspace) as (_, view):
        assert view.failure is not None
        assert "is hare-core running?" in view.failure


async def test_losing_hare_core_fails_and_says_why(workspace: Path) -> None:
    sessions = SessionRegistry(Config(session_dir=None, log_dir=None))
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    async with running(server.port, workspace) as (tui, view):
        await tui.submit("hello")
        await until(lambda: len(view.sessions) == 1)

        await sessions.aclose()
        await server.close()
        await until(lambda: view.failure is not None)

    assert view.failure is not None
    assert "lost the connection to hare-core" in view.failure


# ---- typed text goes only where the user chose ----


async def test_closing_a_session_does_not_choose_its_neighbour(
    agent_server: SocketServer, workspace: Path
) -> None:
    theirs = await other_session(agent_server.port, workspace, "their question")
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: "their question" in view.transcript())
        await tui.new_session()
        assert len(view.sessions) == 2

        await tui.close_session()
        await until(lambda: len(view.sessions) == 1)
        await asyncio.sleep(0.1)
        assert view.transcript() == "(session closed)\n"
        assert tui.watching is None
        assert "No session chosen" in view.status

        # Nor does a session another client starts now.
        await other_session(agent_server.port, workspace)
        await until(lambda: len(view.sessions) == 2)
        await asyncio.sleep(0.1)
        assert tui.watching is None

        await tui.submit("mine")
        await until(lambda: "You said: mine" in view.transcript())
        assert len(view.sessions) == 3  # a new session took it
        assert view.sessions[theirs].turns == 1


async def test_a_refused_question_is_left_to_edit(
    hanging_server: SocketServer, workspace: Path
) -> None:
    async with running(hanging_server.port, workspace) as (tui, view):
        assert await tui.submit("first")
        await until(lambda: "> first" in view.transcript())

        assert not await tui.submit("a long second question")
        ((message, error),) = view.notices
        assert "still running" in message
        assert error


async def test_a_question_too_long_to_send_does_not_end_the_tui(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert not await tui.submit("x" * MAX_LINE_BYTES)
        assert "too long to send" in view.notes()[0]

        assert await tui.submit("hello")
        await until(lambda: "You said: hello" in view.transcript())
    assert view.failure is None


# ---- a scripted hare-core, for what the real one does only at the wrong moment ----


def summary(session_id: str, state: str = "idle", turns: int = 0) -> dict[str, object]:
    ended = turns - (state == "running")
    return {
        "session_id": session_id,
        "workspace": "/w",
        "llm_name": "fake LLM",
        "state": state,
        "turns": turns,
        "last_outcome": "finished" if ended else None,
        "usage": None,
    }


def event(seq: int, session_id: str, body: dict[str, object]) -> dict[str, object]:
    at = "2026-12-11T00:00:00+00:00"
    params = {"session_id": session_id, "seq": seq, "at": at, "event": body}
    return {"jsonrpc": "2.0", "method": "event", "params": params}


type Request = dict[str, Any]
type Message_ = dict[str, object]
type Answer = Callable[[Request], Any]


def reply(request: Request, result: dict[str, object]) -> Message_:
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


SUBSCRIBED: dict[str, object] = {"last_seq": 0, "turn_running": False, "replay_from": None}


@contextlib.asynccontextmanager
async def scripted_core(answer: Answer) -> AsyncIterator[int]:
    """Sends everything `answer` returns (or, for a coroutine, its result) in one write.

    Each request is answered in a task of its own, so an answer that waits holds up no other.
    """
    tasks: set[asyncio.Task[None]] = set()

    async def respond(request: Request, writer: asyncio.StreamWriter) -> None:
        messages = answer(request)
        if asyncio.iscoroutine(messages):
            messages = await messages
        writer.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            task = asyncio.create_task(respond(json.loads(line), writer))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield int(server.sockets[0].getsockname()[1])
    for task in tasks:
        task.cancel()


async def test_events_right_behind_the_snapshot_are_not_undone_by_it(workspace: Path) -> None:
    def answer(request: Request) -> list[Message_]:
        if request["method"] == "core.subscribe":
            sessions = [summary("s-b"), summary("s-a", "running", 1)]
            return [
                reply(request, {"last_seq": 5, "sessions": sessions}),
                event(6, "s-a", {"type": "session.updated", "summary": summary("s-a", turns=1)}),
                event(7, "s-b", {"type": "session.closed"}),
                event(8, "s-c", {"type": "session.created", "summary": summary("s-c")}),
            ]
        return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port, running(port, workspace) as (tui, view):
        await until(lambda: set(view.sessions) == {"s-a", "s-c"})
        await asyncio.sleep(0.1)
        assert state(view, "s-a") == "idle"
        assert view.sessions["s-a"].last_outcome == "finished"
        assert tui.watching == "s-a"  # the first that is still there
        assert view.status.startswith("s-a")


async def test_a_failed_unsubscribe_does_not_stop_the_switch(workspace: Path) -> None:
    subscribed: list[str] = []

    def answer(request: Request) -> list[Message_]:
        match request["method"]:
            case "core.subscribe":
                sessions = [summary("s-a"), summary("s-b")]
                return [reply(request, {"last_seq": 0, "sessions": sessions})]
            case "session.unsubscribe":  # s-a was closed; session.closed is on its way
                error = {"code": SESSION_NOT_FOUND, "message": "Session not found"}
                return [{"jsonrpc": "2.0", "id": request["id"], "error": error}]
            case _:
                subscribed.append(request["params"]["session_id"])
                return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port, running(port, workspace) as (tui, view):
        assert subscribed == ["s-a"]
        await tui.watch("s-b")
        assert subscribed == ["s-a", "s-b"]
        assert view.notices == []


async def test_a_failed_subscribe_can_be_tried_again(workspace: Path) -> None:
    asked: list[Request] = []

    def answer(request: Request) -> list[Message_]:
        if request["method"] == "core.subscribe":
            return [reply(request, {"last_seq": 0, "sessions": [summary("s-a", turns=1)]})]
        asked.append(request)
        if len(asked) == 1:
            return []  # no reply in time
        started = event(1, "s-a", {"type": "turn.started", "turn": 1, "text": "hi"})
        # The late replay of the first subscribe, then the second's.
        return [started, started, reply(request, {**SUBSCRIBED, "last_seq": 1, "replay_from": 1})]

    async with (
        scripted_core(answer) as port,
        running(port, workspace, timeout=0.2) as (tui, view),
    ):
        assert view.status == "Could not watch s-a: /watch 1 to retry"
        assert tui.watching is None
        assert "no reply within" in view.notes()[0]

        await tui.watch("s-a")
        await until(lambda: "hi" in view.transcript())
        assert view.transcript() == "> hi\n"
        assert view.status.startswith("s-a")


async def test_a_turn_start_without_a_reply_is_reported(workspace: Path) -> None:
    def answer(request: Request) -> list[Message_]:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": [summary("s-a")]})]
            case "turn.start":
                return []
            case _:
                return [reply(request, SUBSCRIBED)]

    async with (
        scripted_core(answer) as port,
        running(port, workspace, timeout=0.2) as (tui, view),
    ):
        assert not await tui.submit("my question")
        assert "turn.start: no reply within" in view.notes()[0]
        assert view.failure is None


async def test_a_skill_may_take_longer_than_other_replies(workspace: Path) -> None:
    """hare-core reads a project's skill in the session's sandbox, which has to start."""
    skill: dict[str, Any] = {"layer": "project", "name": "release", "path": "p", "status": "listed"}
    skill |= {"size": 1, "sha256": None, "error": None}
    go = asyncio.Event()

    async def started(request: Request) -> list[Message_]:
        await go.wait()
        return [reply(request, {"turn": 1})]

    def answer(request: Request) -> Any:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": [summary("s-a")]})]
            case "turn.start":
                return started(request)
            case "session.subscribe":
                loaded = event(1, "s-a", {"type": "skills.loaded", "sources": [skill]})
                return [reply(request, {**SUBSCRIBED, "last_seq": 1}), loaded]
            case _:
                return [reply(request, SUBSCRIBED)]

    async with (
        scripted_core(answer) as port,
        running(port, workspace, timeout=0.2) as (tui, view),
    ):
        await until(lambda: bool(tui._skills.get("s-a")))
        sending = asyncio.create_task(tui.submit("/release now"))
        await asyncio.sleep(0.4)
        assert not sending.done()
        go.set()
        assert await sending
        assert view.notices == []


async def test_events_that_left_the_buffer_are_noted(workspace: Path) -> None:
    def answer(request: Request) -> list[Message_]:
        if request["method"] == "core.subscribe":
            return [reply(request, {"last_seq": 0, "sessions": [summary("s-a", turns=1)]})]
        started = event(40, "s-a", {"type": "turn.started", "turn": 9, "text": "late"})
        return [started, reply(request, {**SUBSCRIBED, "last_seq": 40, "replay_from": 40})]

    async with scripted_core(answer) as port, running(port, workspace) as (_, view):
        assert view.transcript() == (
            "> late\n(events 1-39 left hare-core's buffer; the session file has them)\n"
        )


async def test_a_session_being_created_is_closed_too(workspace: Path) -> None:
    """aclose() comes before the reply that tells the controller its session's id."""
    replied = asyncio.Event()
    closed: list[str] = []

    async def answer(request: Request) -> list[Message_]:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": []})]
            case "session.create":
                await replied.wait()
                created = {"session_id": "s-1", "workspace": "/w", "llm_name": "fake LLM"}
                return [reply(request, {**created, "session_file": None, "opened_seq": 1})]
            case "session.close":
                closed.append(request["params"]["session_id"])
                return [reply(request, {})]
            case _:
                return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port:
        view = FakeView()
        command = SessionCreateCommand(workspace=str(workspace), record=False)
        tui = TuiController(view, "127.0.0.1", port, command)
        await tui.start()
        creating = asyncio.create_task(tui.new_session())
        await asyncio.sleep(0.05)
        closing = asyncio.create_task(tui.aclose())
        await asyncio.sleep(0.05)
        replied.set()
        await closing
        await creating

    assert closed == ["s-1"]
    assert view.transcripts == [(None, [])]  # quitting: it is not watched


# ---- approving commands and writes (docs/design/bash.md 4.6, files.md 5) ----


async def test_a_write_waits_for_an_answer_and_a_allows_it(workspace: Path) -> None:
    # bash off, write ask: writes are still asked about (docs/design/files.md 5.1).
    async with core(write="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("> made.md: hello")
        await until(lambda: view.waiting == "write_file")
        assert "    write made.md\n    --- /dev/null\n    +++ made.md\n" in view.transcript()
        assert "waits for approval" in view.status

        assert await tui.submit("a")
        await until(lambda: "created made.md" in view.transcript())
        assert re.search(r"approved for this session \(c\d+\)\n", view.transcript())
        assert (workspace / "made.md").read_text() == "hello"
        assert view.waiting is None


async def test_y_approves_a_command(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("$ echo hi from bash")
        await until(lambda: view.waiting == "bash")
        (session_id,) = view.sessions
        await until(lambda: state(view, session_id) == "waiting")

        assert await tui.submit("y")
        await until(lambda: "hi from bash" in view.transcript())
        await until(lambda: state(view, session_id) == "idle")
        assert view.waiting is None
        assert view.status.startswith(session_id)
        assert re.search(
            r"\n  approved \(c\d+\)\n  ok bash  0ms  exit code 0\n    hi from bash\n",
            view.transcript(),
        )


async def test_n_denies_with_a_reason(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("$ touch made")
        await until(lambda: view.waiting == "bash")

        assert not await tui.submit("maybe")  # not an answer: still waiting
        assert view.waiting == "bash"
        assert "Answer y, a or n" in view.notes()[0]

        assert await tui.submit("n not in this repo")
        await until(lambda: "bash was not run" in view.transcript())
        assert re.search(
            r"denied \(c\d+\): the user denied it: not in this repo\n", view.transcript()
        )
        assert not (workspace / "made").exists()


async def test_the_users_rules_decide_without_asking_and_say_which(workspace: Path) -> None:
    # docs/design/tool-policy.md: an allow rule runs it, a deny rule refuses it, and the
    # TUI is left waiting for neither.
    rules = parse_rules(deny=["bash(touch *)"], allow=["bash(echo *)"])
    async with core(bash="ask", rules=rules) as port, running(port, workspace) as (tui, view):
        await tui.submit("$ echo hi from a rule")
        await until(lambda: "hi from a rule" in view.transcript())
        (session_id,) = view.sessions
        await until(lambda: state(view, session_id) == "idle")
        assert "\n  approved (rule bash(echo *))\n  ok bash  " in view.transcript()
        assert view.waiting is None

        await tui.submit("$ touch made")
        await until(lambda: "denied by rule" in view.transcript())
        await until(lambda: state(view, session_id) == "idle")
        assert (
            "  error bash  0ms  bash was not run: denied by rule bash(touch *). "
            in view.transcript()
        )
        assert view.waiting is None
        assert "waits for approval" not in view.status
        assert not (workspace / "made").exists()


async def test_an_answer_from_another_client_ends_the_wait(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("$ touch made")
        await until(lambda: view.waiting == "bash")
        (session_id,) = view.sessions
        ((agent, call_id),) = tui.approvals
        assert agent is None
        async with await RpcClient.connect("127.0.0.1", port) as other:
            deny = ToolApproveCommand(session_id=session_id, call_id=call_id, decision="deny")
            assert (await other.call(ToolApproveCommand.METHOD, deny, ToolApproveResult)).accepted
        await until(lambda: view.waiting is None)
        await until(lambda: "bash was not run: the user denied it" in view.transcript())


async def test_watching_a_session_that_waits_brings_the_wait_back(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("$ touch made")
        await until(lambda: view.waiting == "bash")
        waiting = tui.watching
        assert waiting is not None

        await tui.new_session()
        assert view.waiting is None

        await tui.watch(waiting)
        await until(lambda: view.waiting == "bash")
        assert view.transcripts[-1] == (waiting, ["(nothing new)"])  # shown before

        assert await tui.submit("n")
        await until(lambda: "bash was not run" in view.transcript())
        assert re.match(r"\(nothing new\)\n  denied \(c\d+\)", view.transcript())


async def test_an_answer_while_away_is_shown_with_its_tool(workspace: Path) -> None:
    async with core(write="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("> made.md: hello")
        await until(lambda: view.waiting == "write_file")
        waiting = tui.watching
        assert waiting is not None
        ((_, call_id),) = tui.approvals
        await tui.new_session()

        async with await RpcClient.connect("127.0.0.1", port) as other:
            allow = ToolApproveCommand(session_id=waiting, call_id=call_id, decision="allow")
            assert (await other.call(ToolApproveCommand.METHOD, allow, ToolApproveResult)).accepted
            await asyncio.sleep(0.05)

        await tui.watch(waiting)
        await until(lambda: "created made.md" in view.transcript())
        assert view.waiting is None
        assert view.transcript().startswith("  approved (c")  # not the --bash of a lost tool


# ---- commands (tui-scrollback.md 3) ----


async def test_sessions_lists_them_numbered_and_marks_the_watched_one(
    agent_server: SocketServer, workspace: Path
) -> None:
    first = await other_session(agent_server.port, workspace, "one")
    second = await other_session(agent_server.port, workspace)
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: "You said: one" in view.transcript())

        assert await tui.submit("/sessions")
        header, one, two = view.transcripts[-1][1][-3:]
        assert header.split() == [
            "#",
            "session",
            "state",
            "turns",
            "last",
            "tokens",
            "llm",
            "workspace",
        ]
        assert one.split()[:4] == ["*", "1", first, "idle"]
        assert two.split()[:3] == ["2", second, "idle"]


async def test_watch_takes_a_number_or_the_start_of_an_id(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "one")
    second = await other_session(agent_server.port, workspace, "two")
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: "You said: one" in view.transcript())

        assert await tui.submit("/watch 2")
        assert tui.watching == second
        assert await tui.submit("/watch 1")
        assert await tui.submit(f"/watch {second[:6]}")
        assert tui.watching == second


async def test_a_watch_that_names_no_session_is_left_to_edit(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace)
    await other_session(agent_server.port, workspace)
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: len(view.sessions) == 2)

        assert not await tui.submit("/watch 7")
        assert not await tui.submit("/watch s-")  # both ids start so
        assert not await tui.submit("/watch")
        assert view.notes()[0] == "no session 7; /sessions lists them"
        assert view.notes()[1].startswith("s- could be s-")
        assert "which session?" in view.notes()[2]
        assert all(error for _, error in view.notices)


async def test_numbers_stay_when_a_session_closes(
    agent_server: SocketServer, workspace: Path
) -> None:
    first = await other_session(agent_server.port, workspace)
    third = await other_session(agent_server.port, workspace)
    async with running(agent_server.port, workspace) as (tui, view):
        await until(lambda: len(view.sessions) == 2)
        assert await exists(agent_server.port, first)  # closes it
        await until(lambda: len(view.sessions) == 1)

        assert not await tui.submit("/watch 1")
        assert await tui.submit("/watch 2")
        assert tui.watching == third


async def test_new_close_and_quit(agent_server: SocketServer, workspace: Path) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert not await tui.submit("/close")  # none watched
        assert await tui.submit("/new")
        (session_id,) = view.sessions
        assert tui.watching == session_id

        assert await tui.submit("/close")
        await until(lambda: view.sessions == {})

        assert await tui.submit("/quit")
        assert view.quitted
        assert tui.quitting


async def test_help_and_unknown_commands(agent_server: SocketServer, workspace: Path) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert await tui.submit("/help")
        assert any(line.startswith("/watch N") for line in view.transcript().splitlines())

        assert not await tui.submit("/frobnicate now")
        assert view.notices == [("unknown command /frobnicate; /help lists them", True)]
        assert view.sessions == {}


async def test_two_slashes_send_one_to_the_model(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert await tui.submit("//etc/hosts")
        await until(lambda: "> /etc/hosts\n" in view.transcript())


async def test_commands_work_while_a_call_waits(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as (tui, view):
        await tui.submit("$ touch made")
        await until(lambda: view.waiting == "bash")

        assert await tui.submit("/sessions")
        assert view.waiting == "bash"
        assert view.notices == []


# ---- /resume ----


async def closed_session(port: int, workspace: Path, *questions: str) -> str:
    """A recorded session another client made, asked, and closed."""
    async with await RpcClient.connect("127.0.0.1", port) as client:
        command = SessionCreateCommand(workspace=str(workspace))
        created = await client.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
        session_id = created.session_id
        for text in questions:
            start = TurnStartCommand(session_id=session_id, text=text)
            await client.call(TurnStartCommand.METHOD, start, TurnStartResult)
            await asyncio.sleep(0.05)  # EchoLLM answers at once
        close = SessionCloseCommand(session_id=session_id)
        await client.call(SessionCloseCommand.METHOD, close, EmptyResult)
    return session_id


async def test_resume_goes_on_with_a_closed_session_and_watches_it(
    agent_server: SocketServer, workspace: Path
) -> None:
    session_id = await closed_session(agent_server.port, workspace, "hello")
    async with running(agent_server.port, workspace) as (tui, view):
        assert await tui.submit(f"/resume {session_id}")
        assert tui.watching == session_id
        await until(lambda: "── resumed ──" in view.transcript())
        # The whole session, from its file: what came before the resume too.
        assert view.transcript() == "> hello\n(fake LLM) You said: hello\n\n── resumed ──\n"
        assert view.sessions[session_id].turns == 1

        assert await tui.submit("again")
        await until(lambda: "You said: again" in view.transcript())
    # Started here, so closed with the TUI, like a /new one.
    assert not await exists(agent_server.port, session_id)


async def test_resume_without_an_id_takes_the_newest(
    agent_server: SocketServer, workspace: Path
) -> None:
    await closed_session(agent_server.port, workspace, "older")
    newest = await closed_session(agent_server.port, workspace, "newer")
    async with running(agent_server.port, workspace) as (tui, _):
        assert await tui.submit("/resume")
        assert tui.watching == newest


async def test_resuming_an_open_session_watches_it(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert await tui.submit("/new")
        first = tui.watching
        assert first is not None
        assert await tui.submit("/new")

        assert await tui.submit(f"/resume {first}")

        assert tui.watching == first
        assert view.notices == [(f"{first} is open: watching it", False)]


async def test_a_resume_hare_core_refuses_is_left_to_edit(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert not await tui.submit("/resume s-nothere")
        assert view.notices == [("cannot resume: Session not found", True)]
        assert view.sessions == {}


async def test_compact_summarizes_the_watched_sessions_earlier_turns(
    agent_server: SocketServer, workspace: Path
) -> None:
    async with running(agent_server.port, workspace) as (tui, view):
        assert not await tui.submit("/compact")
        assert view.notices[-1] == ("No session is being watched.", True)

        # Longer than a summary and its mark, so summarizing it makes room.
        await tui.submit("first " + "word " * 60)
        (session_id,) = view.sessions
        await until(
            lambda: view.sessions[session_id].turns == 1 and state(view, session_id) == "idle"
        )
        assert not await tui.submit("/compact")
        assert view.notices[-1] == (
            "Cannot compact: nothing to compact yet: the last turn is always kept",
            True,
        )

        await tui.submit("second")
        await until(
            lambda: view.sessions[session_id].turns == 2 and state(view, session_id) == "idle"
        )
        assert await tui.submit("/compact what README says")
        assert view.notices[-1] == ("summarizing 1 earlier turn; esc stops it", False)
        await until(lambda: "── compacted: 1 earlier turn summarized" in view.transcript())

        await tui.submit("third")  # the session goes on
        await until(
            lambda: view.sessions[session_id].turns == 3 and state(view, session_id) == "idle"
        )


async def test_a_subagent_waiting_is_named_then_the_next_call_is_asked(workspace: Path) -> None:
    """docs/design/subagents.md 8.2: the oldest call is asked about first, saying whose."""
    approved: list[dict[str, object]] = []

    def asking(seq: int, agent: str | None, call_id: str) -> Message_:
        body = {"type": "approval.requested", "turn": 1, "agent": agent, "call_id": call_id}
        body |= {"tool": "bash", "command": "uv run pytest", "description": "Test"}
        return event(seq, "s-1", body)

    def answer(request: Request) -> list[Message_]:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": []})]
            case "session.create":
                created = {"session_id": "s-1", "workspace": "/w", "llm_name": "fake LLM"}
                return [
                    event(1, "s-1", {"type": "session.created", "summary": summary("s-1")}),
                    reply(request, {**created, "session_file": None, "opened_seq": 1}),
                ]
            case "session.subscribe":
                started = {"type": "subagent.started", "turn": 1, "id": "1", "call_id": "t1"}
                started |= {"role": "reviewer", "description": "Review", "prompt": "Review it"}
                started |= {"background": True, "tools": ["bash"]}
                return [  # replayed, then the reply
                    event(2, "s-1", started),
                    asking(3, "1", "t1"),
                    asking(4, None, "t1"),  # the same call id: another agent's
                    reply(request, {**SUBSCRIBED, "last_seq": 4, "turn_running": True}),
                ]
            case "tool.approve":
                approved.append(request["params"])
                resolved = {"type": "approval.resolved", "turn": 1, "agent": "1"}
                resolved |= {"call_id": "t1", "decision": "allow", "by": "c1"}
                return [event(5, "s-1", resolved), reply(request, {"accepted": True})]
            case _:
                return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port, running(port, workspace) as (tui, view):
        await tui.new_session()
        await until(lambda: view.waiting == "bash")
        assert view.waiting_label == "[1 reviewer]"
        assert view.status.startswith("A tool call of [1 reviewer] waits for approval")

        assert await tui.submit("y")
        await until(lambda: view.waiting_label is None)
        assert [(p["agent"], p["call_id"]) for p in approved] == [("1", "t1")]
        assert view.waiting == "bash"  # the session's own call, asked about next
        assert view.status.startswith("A tool call waits for approval")
        assert "    [1 reviewer] ? bash wants to: Test" in view.transcript().splitlines()

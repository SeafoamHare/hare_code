"""`hare tui` against a real hare-core over TCP, driven with Textual's test pilot.

The TUI and the server share this test's event loop: the TUI runs headless in
`app.run_test()`, the server is the in-process agent_server (or one built here when a
test needs an LLM that hangs).
"""

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable, Input, Log

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLMReply
from hare_code.agent.messages import Message
from hare_code.agent.tools import ToolSpec
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.tui.app import HareTui

type App = HareTui


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


def tui(port: int, workspace: Path) -> HareTui:
    return HareTui("127.0.0.1", port, SessionCreateCommand(workspace=str(workspace), record=False))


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
        Config(session_dir=None, log_dir=None), make_llm=lambda choice, model: (llm, "fake LLM")
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    yield server
    await sessions.aclose()
    await server.close()


# ---- reading the screen ----


def transcript(app: App) -> str:
    return re.sub(r"  \d+ms", "  0ms", "\n".join(app.query_one("#transcript", Log).lines))


def table(app: App) -> DataTable[str]:
    return app.query_one("#sessions", DataTable)


def cells(app: App, session_id: str) -> list[str]:
    return [str(cell) for cell in table(app).get_row(session_id)]


async def until(pilot: Pilot[None], check: Callable[[], bool], timeout: float = 3) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await pilot.pause(0.02)


async def ask(pilot: Pilot[None], text: str) -> None:
    pilot.app.query_one("#prompt", Input).value = text
    await pilot.press("enter")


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


# ---- a chat in the TUI ----


async def test_a_question_starts_a_session_and_shows_its_turn(
    agent_server: SocketServer, workspace: Path
) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "How long is README.md?")
        await until(pilot, lambda: "README.md: 3 lines" in transcript(app))
        (session_id,) = [str(key.value) for key in table(app).rows]
        await until(pilot, lambda: cells(app, session_id)[1] == "idle")

        assert transcript(app) == (
            "> How long is README.md?\n"
            "  -> read_file path=README.md\n"
            "  ok read_file  0ms\n"
            "(fake LLM) README.md: 3 lines\n"
            "\n"  # a blank line ends each turn, as in hare chat
        )
        assert cells(app, session_id)[:4] == [session_id, "idle", "1", "finished"]

        await ask(pilot, "hello")
        await until(pilot, lambda: "You said: hello" in transcript(app))
        assert table(app).row_count == 1  # the same session


async def test_sessions_already_running_show_up_and_the_first_is_replayed(
    agent_server: SocketServer, workspace: Path
) -> None:
    session_id = await other_session(agent_server.port, workspace, "hello")

    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "You said: hello" in transcript(app))

        assert cells(app, session_id)[:4] == [session_id, "idle", "1", "finished"]
        assert transcript(app) == "> hello\n(fake LLM) You said: hello\n\n"


async def test_a_session_with_a_text_too_long_for_a_line_can_be_watched(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "x" * (MAX_LINE_BYTES - 150), "hello")

    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "You said: hello" in transcript(app))
        assert "too long to send whole" in transcript(app)

    assert app.failure is None


async def test_another_clients_new_session_appears(
    agent_server: SocketServer, workspace: Path
) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        session_id = await other_session(agent_server.port, workspace, "hi there")

        await until(pilot, lambda: table(app).row_count == 1)
        await until(pilot, lambda: "You said: hi there" in transcript(app))
        assert cells(app, session_id)[1] == "idle"


async def test_choosing_another_session_replays_that_one(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "first session")
    await other_session(agent_server.port, workspace, "second session")

    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "first session" in transcript(app))

        table(app).move_cursor(row=1)
        await until(pilot, lambda: "second session" in transcript(app))

        assert "first session" not in transcript(app)


async def test_escape_stops_the_running_turn(hanging_server: SocketServer, workspace: Path) -> None:
    app = tui(hanging_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "first")
        await until(pilot, lambda: "> first" in transcript(app))
        (session_id,) = [str(key.value) for key in table(app).rows]
        await until(pilot, lambda: cells(app, session_id)[1] == "running")

        await pilot.press("escape")
        await until(pilot, lambda: "! cancelled" in transcript(app))
        await until(pilot, lambda: cells(app, session_id)[1] == "idle")
        assert cells(app, session_id)[3] == "cancelled"

        await ask(pilot, "second")
        await until(pilot, lambda: "You said: firstsecond" in transcript(app))


async def test_ctrl_n_starts_another_session(agent_server: SocketServer, workspace: Path) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "hello")
        await until(pilot, lambda: "You said: hello" in transcript(app))

        await pilot.press("ctrl+n")
        await until(pilot, lambda: table(app).row_count == 2)
        await until(pilot, lambda: transcript(app) == "")
        await ask(pilot, "again")
        await until(pilot, lambda: "You said: again" in transcript(app))

        assert "hello" not in transcript(app)


async def test_ctrl_w_closes_the_session(agent_server: SocketServer, workspace: Path) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "hello")
        await until(pilot, lambda: table(app).row_count == 1)
        (session_id,) = [str(key.value) for key in table(app).rows]

        await pilot.press("ctrl+w")
        await until(pilot, lambda: table(app).row_count == 0)

    assert not await exists(agent_server.port, session_id)


async def test_quitting_closes_only_the_sessions_it_created(
    agent_server: SocketServer, workspace: Path
) -> None:
    theirs = await other_session(agent_server.port, workspace)
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: table(app).row_count == 1)
        await pilot.press("ctrl+n")
        await until(pilot, lambda: table(app).row_count == 2)
        mine = next(str(k.value) for k in table(app).rows if str(k.value) != theirs)

        await pilot.press("ctrl+q")
        await until(pilot, lambda: app.return_code is not None)

    assert app.return_code == 0
    assert not await exists(agent_server.port, mine)
    assert await exists(agent_server.port, theirs)


# ---- hare-core missing or gone ----


async def test_no_hare_core_exits_1_and_says_why(
    free_port: Callable[[], int], workspace: Path
) -> None:
    app = tui(free_port(), workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: app.return_code is not None)

    assert app.return_code == 1
    assert app.failure is not None
    assert "is hare-core running?" in app.failure


async def test_losing_hare_core_exits_1_and_says_why(workspace: Path) -> None:
    sessions = SessionRegistry(Config(session_dir=None, log_dir=None))
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    app = tui(server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "hello")
        await until(pilot, lambda: table(app).row_count == 1)

        await sessions.aclose()
        await server.close()
        await until(pilot, lambda: app.return_code is not None)

    assert app.return_code == 1
    assert app.failure is not None
    assert "lost the connection to hare-core" in app.failure

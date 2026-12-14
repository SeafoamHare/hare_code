"""`hare tui` against a real hare-core over TCP, driven with Textual's test pilot.

The TUI and the server share this test's event loop: the TUI runs headless in
`app.run_test()`, the server is the in-process agent_server (or one built here when a
test needs an LLM that hangs).
"""

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.command import CommandPalette
from textual.pilot import Pilot
from textual.widgets import DataTable, Footer, Input, Log, Static
from textual.widgets._footer import FooterKey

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
    ToolApproveCommand,
    ToolApproveResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.tui.app import APPROVAL_PLACEHOLDER, PROMPT_PLACEHOLDER, HareTui

type App = HareTui


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


def tui(port: int, workspace: Path, *, timeout: float = 5.0) -> HareTui:
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    return HareTui("127.0.0.1", port, command, timeout=timeout)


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


# ---- reading the screen ----


def transcript(app: App) -> str:
    return re.sub(r"  \d+ms", "  0ms", "\n".join(app.query_one("#transcript", Log).lines))


def table(app: App) -> DataTable[Text]:
    return app.query_one("#sessions", DataTable)


def cells(app: App, session_id: str) -> list[str]:
    return [str(cell) for cell in table(app).get_row(session_id)]


def drawn(app: App, session_id: str) -> str:
    """The session's row as it is on screen: cells() has the values even when cut off."""
    row = table(app).get_row_index(session_id) + 1  # below the header
    return "".join(segment.text for segment in table(app).render_line(row))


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


async def test_an_error_in_the_tui_closes_its_sessions_too(
    agent_server: SocketServer, workspace: Path
) -> None:
    def fail() -> None:
        raise RuntimeError("a bug in the TUI")

    app = tui(agent_server.port, workspace)
    with pytest.raises(RuntimeError, match="a bug in the TUI"):
        async with app.run_test() as pilot:
            await pilot.press("ctrl+n")
            await until(pilot, lambda: table(app).row_count == 1)
            (mine,) = [str(key.value) for key in table(app).rows]

            app.call_next(fail)
            await until(pilot, lambda: app.return_code is not None)

    assert not await exists(agent_server.port, mine)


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


# ---- typed text goes only where the user chose


def prompt(app: App) -> str:
    return app.query_one("#prompt", Input).value


def status(app: App) -> str:
    return str(app.query_one("#status", Static).render())


def notices(app: App) -> list[str]:
    return [notice.message for notice in app._notifications]


async def test_closing_a_session_does_not_choose_its_neighbour(
    agent_server: SocketServer, workspace: Path
) -> None:
    theirs = await other_session(agent_server.port, workspace, "their question")
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "their question" in transcript(app))
        await pilot.press("ctrl+n")
        await until(pilot, lambda: table(app).row_count == 2)
        await until(pilot, lambda: transcript(app) == "")

        await pilot.press("ctrl+w")
        await until(pilot, lambda: table(app).row_count == 1)
        await pilot.pause(0.1)
        assert transcript(app).strip() == "(session closed)"
        assert "No session chosen" in status(app)

        # Nor does a session another client starts now.
        await other_session(agent_server.port, workspace)
        await until(pilot, lambda: table(app).row_count == 2)
        await pilot.pause(0.1)
        assert "No session chosen" in status(app)

        await ask(pilot, "mine")
        await until(pilot, lambda: "You said: mine" in transcript(app))
        assert table(app).row_count == 3  # a new session took it
        assert cells(app, theirs)[2] == "1"


async def test_after_a_close_the_row_under_the_cursor_can_be_chosen(
    agent_server: SocketServer, workspace: Path
) -> None:
    await other_session(agent_server.port, workspace, "their question")
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "their question" in transcript(app))
        await pilot.press("ctrl+n")
        await until(pilot, lambda: table(app).row_count == 2)
        await pilot.press("ctrl+w")
        await until(pilot, lambda: table(app).row_count == 1)

        table(app).focus()
        await pilot.press("enter")
        await until(pilot, lambda: "their question" in transcript(app))


async def test_the_cursor_stays_on_the_watched_session_when_one_above_closes(
    agent_server: SocketServer, workspace: Path
) -> None:
    ids = [await other_session(agent_server.port, workspace, f"q{n}") for n in range(3)]
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await until(pilot, lambda: "> q0" in transcript(app))
        table(app).move_cursor(row=1)
        await until(pilot, lambda: "> q1" in transcript(app))

        assert await exists(agent_server.port, ids[0])  # closes it
        await until(pilot, lambda: table(app).row_count == 2)
        await pilot.pause(0.1)

        assert table(app).cursor_row == table(app).get_row_index(ids[1])
        assert "> q1" in transcript(app)


async def test_a_refused_prompt_stays_in_the_box(
    hanging_server: SocketServer, workspace: Path
) -> None:
    app = tui(hanging_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "first")
        await until(pilot, lambda: "> first" in transcript(app))
        await until(pilot, lambda: prompt(app) == "")

        await ask(pilot, "a long second question")
        await until(pilot, lambda: notices(app) != [])

        assert "still running" in notices(app)[0]
        assert prompt(app) == "a long second question"


async def test_a_prompt_too_long_to_send_does_not_end_the_tui(
    agent_server: SocketServer, workspace: Path
) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "x" * MAX_LINE_BYTES)
        await until(pilot, lambda: notices(app) != [])
        assert "too long to send" in notices(app)[0]

        await ask(pilot, "hello")
        await until(pilot, lambda: "You said: hello" in transcript(app))
    assert app.failure is None


# ---- the command palette on top


async def test_keys_of_the_command_palette_do_not_reach_the_session(
    hanging_server: SocketServer, workspace: Path
) -> None:
    app = tui(hanging_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "first")
        await until(pilot, lambda: "> first" in transcript(app))
        (session_id,) = [str(key.value) for key in table(app).rows]

        await pilot.press("ctrl+p")
        await until(pilot, lambda: isinstance(app.screen, CommandPalette))
        await pilot.press("ctrl+w")
        await pilot.press("escape")
        await until(pilot, lambda: not isinstance(app.screen, CommandPalette))
        await pilot.pause(0.1)
        assert cells(app, session_id)[1] == "running"
        shown = {key.description for key in app.query_one(Footer).query(FooterKey)}
        assert {"Stop turn", "Close session"} <= shown

        await pilot.press("escape")  # now it is the turn's again
        await until(pilot, lambda: "! cancelled" in transcript(app))


# ---- [brackets] are text, not markup


@pytest.mark.parametrize("name", ["app/[slug]", "x[/y]"])
async def test_a_workspace_with_brackets_is_shown_as_it_is(
    agent_server: SocketServer, tmp_path: Path, name: str
) -> None:
    workspace = tmp_path / name
    workspace.mkdir(parents=True)
    app = tui(agent_server.port, workspace)
    async with app.run_test(size=(250, 40)) as pilot:
        assert name in status(app)
        await ask(pilot, "hello")
        await until(pilot, lambda: "You said: hello" in transcript(app))

        assert name in status(app)
        (key,) = table(app).rows
        cell = table(app).get_row(key)[-1]
        assert isinstance(cell, Text)  # a str would be parsed
        assert cell.plain.endswith(name)


async def test_a_refusal_with_brackets_is_shown_as_it_is(
    agent_server: SocketServer, workspace: Path
) -> None:
    app = tui(agent_server.port, workspace)
    async with app.run_test() as pilot:
        app._warn("no such thing: x[/y]")
        await pilot.pause(0.1)
        assert notices(app) == ["no such thing: x[/y]"]


# ---- a scripted hare-core, for what the real one does only at the wrong moment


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
type Answer = Callable[[Request], list[dict[str, object]]]


def reply(request: Request, result: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


SUBSCRIBED: dict[str, object] = {"last_seq": 0, "turn_running": False, "replay_from": None}


@contextlib.asynccontextmanager
async def scripted_core(answer: Answer) -> AsyncIterator[int]:
    """Sends everything `answer` returns for a request in one write."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            messages = answer(json.loads(line))
            writer.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield int(server.sockets[0].getsockname()[1])


async def test_events_right_behind_the_snapshot_are_not_undone_by_it(workspace: Path) -> None:
    def answer(request: Request) -> list[dict[str, object]]:
        if request["method"] == "core.subscribe":
            sessions = [summary("s-b"), summary("s-a", "running", 1)]
            return [
                reply(request, {"last_seq": 5, "sessions": sessions}),
                event(6, "s-a", {"type": "session.updated", "summary": summary("s-a", turns=1)}),
                event(7, "s-b", {"type": "session.closed"}),
                event(8, "s-c", {"type": "session.created", "summary": summary("s-c")}),
            ]
        return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port:
        app = tui(port, workspace)
        async with app.run_test() as pilot:
            await until(pilot, lambda: table(app).row_count == 2)
            await pilot.pause(0.1)
            assert cells(app, "s-a")[:4] == ["s-a", "idle", "1", "finished"]
            assert cells(app, "s-c")[1] == "idle"
            assert status(app).startswith("s-a")  # the first that is still there


async def test_the_columns_widen_for_longer_values(workspace: Path) -> None:
    usage = {"input_tokens": 3072, "output_tokens": 224}
    running = summary("s-a", "running", 1)
    finished = {**summary("s-a", turns=1), "usage": usage}

    def answer(request: Request) -> list[dict[str, object]]:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": [summary("s-a")]})]
            case "turn.start":
                updated = event(1, "s-a", {"type": "session.updated", "summary": running})
                return [reply(request, {"turn": 1}), updated]
            case "turn.cancel":  # Esc below: a later request to answer with the turn's end
                updated = event(2, "s-a", {"type": "session.updated", "summary": finished})
                return [reply(request, {"cancelled": True}), updated]
            case _:
                return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port:
        app = tui(port, workspace)
        async with app.run_test(size=(120, 30)) as pilot:
            # Drawn once with the short values: that is when the columns get their width.
            await until(pilot, lambda: table(app).row_count == 1 and "idle" in drawn(app, "s-a"))

            await ask(pilot, "hi")
            await until(pilot, lambda: cells(app, "s-a")[1] == "running")
            await pilot.pause()
            assert "running" in drawn(app, "s-a")

            await pilot.press("escape")
            await until(pilot, lambda: cells(app, "s-a")[1] == "idle")
            await pilot.pause()
            assert "finished" in drawn(app, "s-a")
            assert "in 3072 out 224" in drawn(app, "s-a")


async def test_a_failed_unsubscribe_does_not_stop_the_switch(workspace: Path) -> None:
    subscribed: list[str] = []

    def answer(request: Request) -> list[dict[str, object]]:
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

    async with scripted_core(answer) as port:
        app = tui(port, workspace)
        async with app.run_test() as pilot:
            await until(pilot, lambda: subscribed == ["s-a"])
            table(app).move_cursor(row=1)
            await until(pilot, lambda: subscribed == ["s-a", "s-b"])
            assert notices(app) == []


async def test_a_failed_subscribe_can_be_tried_again(workspace: Path) -> None:
    asked: list[Request] = []

    def answer(request: Request) -> list[dict[str, object]]:
        if request["method"] == "core.subscribe":
            return [reply(request, {"last_seq": 0, "sessions": [summary("s-a", turns=1)]})]
        asked.append(request)
        if len(asked) == 1:
            return []  # no reply in time
        started = event(1, "s-a", {"type": "turn.started", "turn": 1, "text": "hi"})
        # The late replay of the first subscribe, then the second's.
        return [started, started, reply(request, {**SUBSCRIBED, "last_seq": 1, "replay_from": 1})]

    async with scripted_core(answer) as port:
        app = tui(port, workspace, timeout=0.2)
        async with app.run_test() as pilot:
            await until(pilot, lambda: "choose it again" in status(app))
            assert "no reply within" in notices(app)[0]

            table(app).focus()
            await pilot.press("enter")
            await until(pilot, lambda: len(asked) == 2 and "hi" in transcript(app))
            assert transcript(app) == "> hi\n"
            assert status(app).startswith("s-a")


async def test_a_turn_start_without_a_reply_is_reported(workspace: Path) -> None:
    def answer(request: Request) -> list[dict[str, object]]:
        match request["method"]:
            case "core.subscribe":
                return [reply(request, {"last_seq": 0, "sessions": [summary("s-a")]})]
            case "turn.start":
                return []
            case _:
                return [reply(request, SUBSCRIBED)]

    async with scripted_core(answer) as port:
        app = tui(port, workspace, timeout=0.2)
        async with app.run_test() as pilot:
            await ask(pilot, "my question")
            await until(pilot, lambda: notices(app) != [])
            assert "turn.start: no reply within" in notices(app)[0]
            assert prompt(app) == "my question"
            assert app.return_code is None


# ---- approving commands (docs/design/bash.md 4.6) ----


@pytest.fixture
async def bash_server() -> AsyncIterator[SocketServer]:
    """hare-core whose sessions ask before every bash command; EchoLLM runs `$ ...` lines."""
    sessions = SessionRegistry(
        Config(session_dir=None, log_dir=None, task_dir=None, bash="ask", write="off")
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    yield server
    await sessions.aclose()
    await server.close()


def placeholder(app: App) -> str:
    return str(app.query_one("#prompt", Input).placeholder)


async def test_the_prompt_box_approves_a_write_shown_as_a_diff(workspace: Path) -> None:
    # bash off, write ask: writes are still asked about (docs/design/files.md 5.1).
    sessions = SessionRegistry(
        Config(session_dir=None, log_dir=None, task_dir=None, bash="off", write="ask")
    )
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    try:
        app = tui(server.port, workspace)
        async with app.run_test() as pilot:
            await ask(pilot, "> made.md: hello")
            await until(pilot, lambda: placeholder(app) == APPROVAL_PLACEHOLDER)
            assert "    write made.md\n    --- /dev/null\n    +++ made.md\n" in transcript(app)

            await ask(pilot, "a")
            await until(pilot, lambda: "created made.md" in transcript(app))
            assert re.search(r"approved for this session \(c\d+\)\n", transcript(app))
            assert (workspace / "made.md").read_text() == "hello"
    finally:
        await sessions.aclose()
        await server.close()


async def test_the_prompt_box_approves_a_command(
    bash_server: SocketServer, workspace: Path
) -> None:
    app = tui(bash_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "$ echo hi from bash")
        await until(pilot, lambda: "? bash wants to" in transcript(app))
        (session_id,) = [str(key.value) for key in table(app).rows]
        await until(pilot, lambda: cells(app, session_id)[1] == "waiting")
        assert placeholder(app) == APPROVAL_PLACEHOLDER

        await ask(pilot, "y")
        await until(pilot, lambda: "hi from bash" in transcript(app))
        await until(pilot, lambda: cells(app, session_id)[1] == "idle")
        assert placeholder(app) == PROMPT_PLACEHOLDER
        assert re.search(
            r"\n  approved \(c\d+\)\n  ok bash  0ms  exit code 0\n    hi from bash\n",
            transcript(app),
        )


async def test_the_prompt_box_denies_with_a_reason(
    bash_server: SocketServer, workspace: Path
) -> None:
    app = tui(bash_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "$ touch made")
        await until(pilot, lambda: placeholder(app) == APPROVAL_PLACEHOLDER)
        await ask(pilot, "maybe")  # not an answer: still waiting
        assert placeholder(app) == APPROVAL_PLACEHOLDER

        await ask(pilot, "n not in this repo")
        await until(pilot, lambda: "bash was not run" in transcript(app))
        assert re.search(
            r"denied \(c\d+\): the user denied it: not in this repo\n", transcript(app)
        )
        assert not (workspace / "made").exists()


async def test_an_answer_from_another_client_ends_the_wait(
    bash_server: SocketServer, workspace: Path
) -> None:
    app = tui(bash_server.port, workspace)
    async with app.run_test() as pilot:
        await ask(pilot, "$ touch made")
        await until(pilot, lambda: placeholder(app) == APPROVAL_PLACEHOLDER)
        (session_id,) = [str(key.value) for key in table(app).rows]
        (call_id,) = app._approvals
        async with await RpcClient.connect("127.0.0.1", bash_server.port) as other:
            deny = ToolApproveCommand(session_id=session_id, call_id=call_id, decision="deny")
            assert (await other.call(ToolApproveCommand.METHOD, deny, ToolApproveResult)).accepted
        await until(pilot, lambda: placeholder(app) == PROMPT_PLACEHOLDER)
        await until(pilot, lambda: "bash was not run: the user denied it" in transcript(app))

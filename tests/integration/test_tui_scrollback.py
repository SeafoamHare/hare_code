"""`hare tui --scrollback` against a real hare-core, typed at through a pipe.

prompt_toolkit reads keys from a pipe and draws nowhere (DummyOutput); what would go to the
terminal's scrollback is written to a StringIO. What the TUI does is TuiController's, tested
in test_tui_controller.py; this is about the keys, the prompt, the status line, and what is
printed (docs/design/tui-scrollback.md 2, 3, 5).
"""

import asyncio
import contextlib
import io
import re
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.output import DummyOutput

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
)
from hare_code.protocol.common import ToolMode
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.rpc_client import RpcCallError, RpcClient
from hare_code.tui.scrollback import ScrollbackTui

ENTER, ESC, CTRL_C, CTRL_D, TAB = "\r", "\x1b", "\x03", "\x04", "\t"


@dataclass
class Running:
    tui: ScrollbackTui
    keys: PipeInput
    out: io.StringIO
    ended: asyncio.Task[int]

    def scrollback(self) -> str:
        return re.sub(r"  \d+ms", "  0ms", self.out.getvalue())

    def typed(self) -> str:
        return self.tui._prompt.text

    def prompt(self) -> str:
        return self.tui._prompt_text()

    def status(self) -> str:
        return self.tui._status_text()

    async def type(self, text: str) -> None:
        self.keys.send_text(text)
        await asyncio.sleep(0.1)  # Esc waits ESCAPE_WAIT_S to be sure it is alone


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


@contextlib.asynccontextmanager
async def running(port: int, workspace: Path) -> AsyncIterator[Running]:
    out = io.StringIO()
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    with create_pipe_input() as keys:
        tui = ScrollbackTui("127.0.0.1", port, command, out=out, input=keys, output=DummyOutput())
        ended = asyncio.create_task(tui.run_async())
        await until(lambda: "hare tui:" in out.getvalue())
        await asyncio.sleep(0.1)  # the controller connects
        try:
            yield Running(tui, keys, out, ended)
        finally:
            if not ended.done():
                tui.quit()
            await ended


async def until(check: Callable[[], bool], timeout: float = 3) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


async def exists(port: int, session_id: str) -> bool:
    async with await RpcClient.connect("127.0.0.1", port) as client:
        try:
            close = SessionCloseCommand(session_id=session_id)
            await client.call(SessionCloseCommand.METHOD, close, EmptyResult)
        except RpcCallError as exc:
            assert exc.error.code == SESSION_NOT_FOUND
            return False
        return True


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


@contextlib.asynccontextmanager
async def core(
    bash: ToolMode = "off", write: ToolMode = "off", *, hangs: bool = False
) -> AsyncIterator[int]:
    config = Config(session_dir=None, log_dir=None, task_dir=None, bash=bash, write=write)
    if hangs:
        llm = FirstCallHangs()
        sessions = SessionRegistry(
            config, make_llm=lambda choice, model, observe: (llm, "fake LLM")
        )
    else:
        sessions = SessionRegistry(config)
    server = SocketServer(build_dispatcher(sessions), port=0)
    await server.start()
    try:
        yield server.port
    finally:
        await sessions.aclose()
        await server.close()


# ---- a chat ----


async def test_a_question_prints_its_turn_under_the_sessions_line(workspace: Path) -> None:
    async with core() as port, running(port, workspace) as tui:
        assert tui.scrollback().startswith(f"hare tui: hare-core 127.0.0.1:{port}. ")
        assert f"No session yet: Enter starts one in {workspace}" in tui.status()

        await tui.type("How long is README.md?" + ENTER)
        await until(lambda: "README.md: 3 lines" in tui.scrollback())
        (session_id,) = tui.tui._controller.summaries

        assert tui.scrollback().endswith(
            f"── {session_id} · fake LLM · {workspace} ──\n"
            "> How long is README.md?\n"
            "  -> read_file path=README.md\n"
            "  ok read_file  0ms\n"
            "(fake LLM) README.md: 3 lines\n"
            "\n"
        )
        assert tui.typed() == ""
        await until(lambda: "1 session: 1 idle" in tui.status())
        assert tui.status().startswith(f" {session_id} · fake LLM · {workspace} │ ")


async def test_a_refused_question_stays_on_the_line(workspace: Path) -> None:
    async with core(hangs=True) as port, running(port, workspace) as tui:
        await tui.type("first" + ENTER)
        await until(lambda: "> first" in tui.scrollback())

        await tui.type("second" + ENTER)
        await until(lambda: "still running" in tui.scrollback())
        assert tui.typed() == "second"
        assert "\nhare: " in tui.scrollback()


@pytest.mark.parametrize("key", [ESC, CTRL_C], ids=["esc", "ctrl+c"])
async def test_esc_and_ctrl_c_stop_the_turn(workspace: Path, key: str) -> None:
    async with core(hangs=True) as port, running(port, workspace) as tui:
        await tui.type("first" + ENTER)
        await until(lambda: "1 running" in tui.status())

        await tui.type(key)
        await until(lambda: "! cancelled" in tui.scrollback())


async def test_ctrl_c_clears_the_line_when_no_turn_runs(workspace: Path) -> None:
    async with core() as port, running(port, workspace) as tui:
        await tui.type("half a thought")
        assert tui.typed() == "half a thought"

        await tui.type(CTRL_C)
        assert tui.typed() == ""
        assert not tui.ended.done()


async def test_ctrl_d_quits_only_on_an_empty_line_and_closes_its_session(
    workspace: Path,
) -> None:
    async with core() as port, running(port, workspace) as tui:
        await tui.type("hello" + ENTER)
        await until(lambda: "You said: hello" in tui.scrollback())
        (session_id,) = tui.tui._controller.summaries

        await tui.type("x\x01")  # Ctrl+A: the cursor before the x, so Ctrl+D deletes it
        await tui.type(CTRL_D)
        assert tui.typed() == ""
        assert not tui.ended.done()

        await tui.type(CTRL_D)
        assert await tui.ended == 0

        assert not await exists(port, session_id)


async def test_quit_ends_with_0(workspace: Path) -> None:
    async with core() as port, running(port, workspace) as tui:
        await tui.type("/quit" + ENTER)
        assert await tui.ended == 0


async def test_tab_completes_a_command(workspace: Path) -> None:
    async with core() as port, running(port, workspace) as tui:
        await tui.type("/ses" + TAB)
        assert tui.typed() == "/sessions"


async def test_no_hare_core_ends_with_1_and_says_why(
    free_port: Callable[[], int], workspace: Path
) -> None:
    out = io.StringIO()
    command = SessionCreateCommand(workspace=str(workspace), record=False)
    with create_pipe_input() as keys:
        tui = ScrollbackTui(
            "127.0.0.1", free_port(), command, out=out, input=keys, output=DummyOutput()
        )
        assert await asyncio.wait_for(tui.run_async(), 5) == 1
    assert tui.failure is not None
    assert "is hare-core running?" in tui.failure


# ---- approvals ----


async def test_the_prompt_asks_while_a_command_waits(workspace: Path) -> None:
    async with core(bash="ask") as port, running(port, workspace) as tui:
        assert tui.prompt() == "> "
        await tui.type("$ echo hi" + ENTER)
        await until(lambda: tui.prompt().startswith("allow?"))
        assert "this command for the session" in tui.prompt()
        assert "waits for approval" in tui.status()

        await tui.type("y" + ENTER)
        await until(lambda: "    hi\n" in tui.scrollback())
        assert tui.prompt() == "> "


async def test_the_prompt_names_a_write(workspace: Path) -> None:
    async with core(write="ask") as port, running(port, workspace) as tui:
        await tui.type("> made.md: hello" + ENTER)
        await until(lambda: tui.prompt().startswith("allow?"))
        assert "writes to this file for the session" in tui.prompt()


# ---- what is printed cannot drive the terminal ----


async def test_a_commands_escape_sequences_are_printed_as_text(workspace: Path) -> None:
    async with core(bash="allow") as port, running(port, workspace) as tui:
        await tui.type(r"$ printf 'a\033[2Jb\n'" + ENTER)
        await until(lambda: "exit code 0" in tui.scrollback())
        await until(lambda: "a\\x1b[2Jb" in tui.scrollback())
        assert "\x1b" not in tui.scrollback()

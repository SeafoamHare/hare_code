"""`hare chat` through hare-core: the same chat as --local, with the session in the daemon.

`hare chat` is synchronous and runs its own event loop, so hare-core runs on another
loop in a thread of its own here (`start_daemon`), and each test calls main() as the
CLI does.
"""

import asyncio
import io
import re
import signal
import threading
from collections.abc import Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLM, LLMReply
from hare_code.agent.messages import Message
from hare_code.agent.tools import ToolSpec
from hare_code.cli.commands import chat
from hare_code.cli.main import main
from hare_code.cli.render import TerminalRenderer
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import LLMFactory, SessionRegistry
from hare_code.protocol.commands import EmptyResult, SessionCloseCommand
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.protocol.events import Event, TurnStartedEvent
from hare_code.rpc_client import RpcCallError, RpcClient

EXPECTED = (
    "> hello\n"
    "(fake LLM) You said: hello\n"
    "\n"
    "> How long is README.md?\n"
    "  -> read_file path=README.md\n"
    "  ok read_file  0ms\n"
    "(fake LLM) README.md: 3 lines\n"
    "\n"
)


@dataclass
class Daemon:
    port: int
    server: SocketServer
    session_dir: Path


type StartDaemon = Callable[..., Daemon]


@pytest.fixture
def start_daemon(tmp_path: Path) -> Iterator[StartDaemon]:
    """Returns `start(make_llm=None)`: hare-core in a thread, its session files in tmp_path."""
    stops: list[Callable[[], None]] = []

    def start(make_llm: LLMFactory | None = None) -> Daemon:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()

        def run(coro: Coroutine[Any, Any, Any]) -> Any:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=5)

        session_dir = tmp_path / "daemon-sessions"
        sessions = SessionRegistry(Config(session_dir=session_dir, log_dir=None), make_llm=make_llm)

        async def listen() -> SocketServer:
            server = SocketServer(build_dispatcher(sessions), port=0)
            await server.start()
            return server

        server: SocketServer = run(listen())

        def stop() -> None:
            run(server.close())
            run(sessions.aclose())
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5)
            loop.close()

        stops.append(stop)
        return Daemon(server.port, server, session_dir)

    yield start
    for stop in stops:
        stop()


def pipe(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))  # not a tty: no prompt, `> ` lines


def untimed(text: str) -> str:
    return re.sub(r"  \d+ms", "  0ms", text)


def session_id_of(session_file: Path) -> str:
    match = re.search(r"(s-[0-9a-f]+)\.jsonl$", session_file.name)
    assert match, session_file
    return match.group(1)


def session_is_gone(port: int, session_id: str) -> bool:
    """Whether hare-core has forgotten the session (asked over a connection of our own)."""

    async def close() -> bool:
        async with await RpcClient.connect("127.0.0.1", port) as client:
            command = SessionCloseCommand(session_id=session_id)
            try:
                await client.call(SessionCloseCommand.METHOD, command, EmptyResult)
            except RpcCallError as exc:
                return exc.error.code == SESSION_NOT_FOUND
            return False

    return asyncio.run(close())


class FirstCallHangs:
    """The first LLM call never returns; later ones answer like EchoLLM."""

    def __init__(self, on_first_call: Callable[[], None] = lambda: None) -> None:
        self.calls = 0
        self._on_first_call = on_first_call

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        self.calls += 1
        if self.calls == 1:
            self._on_first_call()
            await asyncio.Event().wait()
        return await EchoLLM().complete(system=system, messages=messages, tools=tools)


def always(llm: LLM) -> LLMFactory:
    return lambda choice, model: (llm, "fake LLM")


# ---- a chat


def test_piped_chat_through_hare_core_prints_like_local(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "hello\n\nHow long is README.md?\n")

    assert main(["chat", "--port", str(daemon.port)]) == 0

    out, err = capsys.readouterr()
    assert untimed(out) == EXPECTED
    (session_file,) = daemon.session_dir.glob("*.jsonl")
    assert err == f"hare: hare-core is recording to {session_file}\n"
    # The chat closed its session on the way out.
    assert session_is_gone(daemon.port, session_id_of(session_file))


def test_replay_of_the_daemons_file_matches_the_chat(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "hello\nHow long is README.md?\n")
    assert main(["chat", "--port", str(daemon.port)]) == 0
    live = capsys.readouterr().out
    (session_file,) = daemon.session_dir.glob("*.jsonl")

    assert main(["replay", str(session_file)]) == 0

    assert capsys.readouterr().out == live


def test_no_record_asks_hare_core_not_to_record(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "hello\n")

    assert main(["chat", "--port", str(daemon.port), "--no-record"]) == 0

    assert capsys.readouterr().err == ""
    assert not daemon.session_dir.exists()


def test_max_steps_reaches_hare_core(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "README.md\nhello\n")

    assert main(["chat", "--port", str(daemon.port), "--max-steps", "1", "--no-record"]) == 0

    out = capsys.readouterr().out
    assert "! turn failed: MaxStepsExceededError" in out  # a file question needs 2 calls
    assert out.endswith("> hello\n(fake LLM) You said: hello\n\n")


def test_workspace_is_sent_as_an_absolute_path(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    (home / "sub").mkdir()
    (home / "sub" / "README.md").write_text("one line\n")
    pipe(monkeypatch, "How long is README.md?\n")

    argv = ["chat", "--port", str(daemon.port), "--workspace", "sub", "--no-record"]
    assert main(argv) == 0

    assert "README.md: 1 lines" in capsys.readouterr().out


# ---- what hare-core refuses (exit 2, like the same mistake with --local)


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--workspace", "missing"], "--workspace: workspace is not a directory"),
        (["--llm", "nim"], "set NVIDIA_API_KEY where hare-core runs"),
    ],
)
def test_hare_core_refuses_the_session(
    home: Path,
    start_daemon: StartDaemon,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    message: str,
) -> None:
    daemon = start_daemon()

    assert main(["chat", "--port", str(daemon.port), *flags]) == 2

    assert message in capsys.readouterr().err


# ---- hare-core missing or gone


def test_no_hare_core_says_how_to_go_on(
    home: Path, free_port: Callable[[], int], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["chat", "--port", str(free_port())]) == 1

    err = capsys.readouterr().err
    assert "is hare-core running?" in err
    assert "hare chat --local" in err


def test_hare_core_going_away_mid_turn_ends_the_chat(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    servers: list[SocketServer] = []

    def shut_down() -> None:  # runs on hare-core's loop, inside the first LLM call
        asyncio.get_running_loop().create_task(servers[0].close())

    daemon = start_daemon(always(FirstCallHangs(on_first_call=shut_down)))
    servers.append(daemon.server)
    pipe(monkeypatch, "hello\nnever sent\n")

    assert main(["chat", "--port", str(daemon.port), "--no-record"]) == 1

    out, err = capsys.readouterr()
    assert out == "> hello\n"
    assert "lost the connection to hare-core" in err


# ---- Ctrl+C


def test_ctrl_c_at_the_prompt_exits_130_and_closes_the_session(
    home: Path, start_daemon: StartDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = start_daemon()

    def interrupted(_: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupted)

    assert main(["chat", "--port", str(daemon.port)]) == chat.EXIT_INTERRUPTED

    (session_file,) = daemon.session_dir.glob("*.jsonl")
    assert session_is_gone(daemon.port, session_id_of(session_file))


def test_ctrl_c_during_a_turn_cancels_it_in_hare_core(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pressed: list[bool] = []

    class CtrlCOnFirstTurn(TerminalRenderer):
        """Presses Ctrl+C (a real SIGINT, in this thread) once the first turn has started."""

        def __call__(self, event: Event) -> None:
            super().__call__(event)
            if isinstance(event, TurnStartedEvent) and not pressed:
                pressed.append(True)
                signal.raise_signal(signal.SIGINT)

    daemon = start_daemon(always(FirstCallHangs()))
    monkeypatch.setattr(chat, "TerminalRenderer", CtrlCOnFirstTurn)
    pipe(monkeypatch, "first\nsecond\n")

    assert main(["chat", "--port", str(daemon.port), "--no-record"]) == 0

    # Same as --local: the cancel is shown, and the chat goes on in the same session.
    assert capsys.readouterr().out == (
        "> first\n! cancelled\n\n> second\n(fake LLM) You said: firstsecond\n\n"
    )

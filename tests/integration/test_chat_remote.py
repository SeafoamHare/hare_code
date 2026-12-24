"""`hare chat` through hare-core: the same chat as --local, with the session in the daemon.

`hare chat` is synchronous and runs its own event loop, so hare-core runs on another
loop in a thread of its own here (`start_daemon`), and each test calls main() as the
CLI does.
"""

import asyncio
import functools
import io
import os
import re
import signal
import threading
import time
from collections.abc import Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from websockets.asyncio.server import serve

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLM, LLMReply
from hare_code.agent.messages import Message
from hare_code.agent.tools import ToolSpec
from hare_code.cli.approval_prompt import NO_TERMINAL
from hare_code.cli.commands import chat
from hare_code.cli.main import main
from hare_code.cli.render import TerminalRenderer
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import LLMFactory, SessionRegistry
from hare_code.core.workspaces import GitCloner
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import SESSION_NOT_FOUND
from hare_code.protocol.events import Event, TurnStartedEvent
from hare_code.protocol.transport import MAX_LINE_BYTES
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
    run: Callable[[Coroutine[Any, Any, Any]], Any]  # on hare-core's loop


type StartDaemon = Callable[..., Daemon]


@pytest.fixture
def start_daemon(tmp_path: Path) -> Iterator[StartDaemon]:
    """Returns `start(make_llm=None, cloner=None)`: hare-core in a thread, its session files
    in tmp_path; with a cloner, it clones session.create's repos."""
    stops: list[Callable[[], None]] = []

    def start(make_llm: LLMFactory | None = None, cloner: GitCloner | None = None) -> Daemon:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()

        def run(coro: Coroutine[Any, Any, Any]) -> Any:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=5)

        session_dir = tmp_path / "daemon-sessions"
        sessions = SessionRegistry(
            Config(session_dir=session_dir, log_dir=None), make_llm=make_llm, cloner=cloner
        )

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
        return Daemon(server.port, server, session_dir, run)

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
    return lambda choice, model, observe: (llm, "fake LLM")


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


def test_a_chat_in_a_repo_hare_core_clones(
    home: Path,
    start_daemon: StartDaemon,
    git_host: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = git_host.publish({"README.md": "one\ntwo\n"}, tag="v1")
    environ = {**os.environ, "GIT_SSL_CAINFO": str(git_host.ca_file)}
    clones = home / "clones"
    daemon = start_daemon(cloner=GitCloner(clones, 20.0, ("GIT_SSL_CAINFO",), environ))
    pipe(monkeypatch, "How long is README.md?\n")

    assert main(["chat", "--port", str(daemon.port), "--repo", url, "--ref", "v1"]) == 0

    assert "README.md: 2 lines" in capsys.readouterr().out  # the clone's, not home's (3)
    (session_dir,) = clones.iterdir()
    assert (session_dir / "repo" / "README.md").read_text() == "one\ntwo\n"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--ref", "v1"], "--ref picks what --repo checks out: give --repo too"),
        (["--repo", "https://example.com/r.git", "--local"], "drop --local"),
        (["--repo", "https://example.com/r.git", "--workspace", "."], "drop --workspace"),
        (["--repo", "https://example.com/r.git", "--resume"], "drop --repo"),
    ],
)
def test_repo_flags_that_do_not_go_together(
    home: Path, capsys: pytest.CaptureFixture[str], flags: list[str], message: str
) -> None:
    assert main(["chat", *flags]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("cloner", "url", "message"),
    [
        (False, "https://example.com/r.git", "--repo: hare-core clones no repos"),
        (True, "file:///etc", "--repo: only https:// URLs can be cloned"),
        (True, "https://127.0.0.1:1/r.git", "--repo: cannot reach 127.0.0.1"),
    ],
)
def test_hare_core_refuses_the_repo(
    home: Path,
    start_daemon: StartDaemon,
    capsys: pytest.CaptureFixture[str],
    cloner: bool,
    url: str,
    message: str,
) -> None:
    daemon = start_daemon(cloner=GitCloner(home / "clones", 20.0) if cloner else None)

    assert main(["chat", "--port", str(daemon.port), "--repo", url]) == 2

    assert message in capsys.readouterr().err


@pytest.mark.parametrize("where", [[], ["--local"]])
def test_an_empty_model_means_the_configured_one(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    where: list[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "hello\n")

    argv = ["chat", "--port", str(daemon.port), "--model", "", "--no-record", *where]
    assert main(argv) == 0

    assert "You said: hello" in capsys.readouterr().out


# ---- a turn that cannot start; the session is shared with other clients


def typing(monkeypatch: pytest.MonkeyPatch, *lines: str | Callable[[], str]) -> None:
    """input() returns each line in turn, then end of input. A function runs at the prompt."""
    left = iter(lines)

    def typed(_: str = "") -> str:
        line = next(left, None)
        if line is None:
            raise EOFError
        return line if isinstance(line, str) else line()

    monkeypatch.setattr("builtins.input", typed)


class OtherClient:
    """Stands in for a `hare tui` using the chat's session."""

    def __init__(self, daemon: Daemon) -> None:
        self._daemon = daemon

    def _call(
        self, command: type[BaseModel], method: str, result: type[BaseModel], **params: str
    ) -> None:
        (file,) = self._daemon.session_dir.glob("*.jsonl")

        async def call() -> None:
            async with await RpcClient.connect("127.0.0.1", self._daemon.port) as client:
                await client.call(method, command(session_id=session_id_of(file), **params), result)

        self._daemon.run(call())

    def start_turn(self, text: str) -> None:
        self._call(TurnStartCommand, TurnStartCommand.METHOD, TurnStartResult, text=text)

    def cancel_turn(self) -> None:
        self._call(TurnCancelCommand, TurnCancelCommand.METHOD, TurnCancelResult)

    def close_session(self) -> None:
        self._call(SessionCloseCommand, SessionCloseCommand.METHOD, EmptyResult)


def test_a_refused_turn_does_not_end_the_chat(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon(always(FirstCallHangs()))
    other = OtherClient(daemon)

    def while_the_other_client_runs_a_turn() -> str:
        other.start_turn("from the TUI")
        return "too early"

    def after_it_stopped() -> str:
        other.cancel_turn()
        return "now"

    typing(monkeypatch, while_the_other_client_runs_a_turn, after_it_stopped)

    assert main(["chat", "--port", str(daemon.port)]) == 0

    out, err = capsys.readouterr()
    assert "hare-core refused the turn: turn 1 is still running" in err
    assert "lost the connection" not in err
    assert out.endswith("> now\n(fake LLM) You said: from the TUInow\n\n")


def test_a_session_closed_by_another_client_ends_the_chat_and_says_so(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()

    def after_a_close() -> str:
        OtherClient(daemon).close_session()
        return "hello?"

    typing(monkeypatch, after_a_close)

    assert main(["chat", "--port", str(daemon.port)]) == 1

    err = capsys.readouterr().err
    assert "another client closed this session" in err
    assert "lost the connection" not in err


def test_a_line_too_long_to_send_does_not_end_the_chat(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "x" * MAX_LINE_BYTES + "\nhello\n")

    assert main(["chat", "--port", str(daemon.port), "--no-record"]) == 0

    out, err = capsys.readouterr()
    assert "the message is too long to send" in err
    assert out == "> hello\n(fake LLM) You said: hello\n\n"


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


def test_a_piped_chat_answers_pings_while_it_waits_for_a_line(
    home: Path,
    start_daemon: StartDaemon,
    git_host: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """hare-core drops a WebSocket that leaves its pings unanswered. The chat could not
    close its session then, which would keep its sandbox."""

    lines = ["hello", "still there?"]

    def slow_input(_: str = "") -> str:
        if not lines:
            raise EOFError
        if len(lines) == 1:
            time.sleep(1.5)  # longer than hare-core waits for an answer to its ping
        return lines.pop(0)

    impatient = functools.partial(serve, ping_interval=0.2, ping_timeout=0.5)
    monkeypatch.setattr("hare_code.core.server.serve", impatient)
    url = git_host.publish({"README.md": "one\n"})
    environ = {**os.environ, "GIT_SSL_CAINFO": str(git_host.ca_file)}
    daemon = start_daemon(cloner=GitCloner(home / "clones", 20.0, ("GIT_SSL_CAINFO",), environ))
    daemon.run(daemon.server.start_websocket("127.0.0.1", 0))
    pipe(monkeypatch, "")
    monkeypatch.setattr("builtins.input", slow_input)

    ws = f"ws://127.0.0.1:{daemon.server.ws_port}"
    code = main(["chat", "--url", ws, "--repo", url])

    out, err = capsys.readouterr()
    assert code == 0, err
    assert "(fake LLM) You said: hello\n" in out
    assert "> still there?\n(fake LLM)" in out
    (session_file,) = daemon.session_dir.glob("*.jsonl")
    assert session_is_gone(daemon.port, session_id_of(session_file))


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


# ---- bash (docs/design/bash.md) ----


def test_bash_allow_runs_the_command_in_hare_core(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "$ echo hi from hare-core\n")
    assert main(["chat", "--port", str(daemon.port), "--bash", "allow", "--no-record"]) == 0
    assert untimed(capsys.readouterr().out) == (
        "> $ echo hi from hare-core\n"
        "  -> bash command=echo hi from hare-core description=Run the command the user typed\n"
        "  ? bash wants to: Run the command the user typed\n"
        "    $ echo hi from hare-core\n"
        "  approved (--bash allow)\n"
        "  ok bash  0ms  exit code 0\n"
        "    hi from hare-core\n"
        "(fake LLM) exit code 0\n"
        "hi from hare-core\n"
        "\n"
    )


def test_a_piped_chat_denies_at_once_instead_of_leaving_hare_core_waiting(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    pipe(monkeypatch, "$ touch made\n")
    assert main(["chat", "--port", str(daemon.port), "--bash", "ask", "--no-record"]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"  denied \(c\d+\): {re.escape(NO_TERMINAL)}\n", out)
    assert not (home / "made").exists()


# ---- --resume


def test_resume_goes_on_with_a_closed_session_in_hare_core(
    home: Path,
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    daemon = start_daemon()
    port = ["--port", str(daemon.port)]
    pipe(monkeypatch, "hello\n")
    assert main(["chat", *port]) == 0
    (session_file,) = daemon.session_dir.glob("*.jsonl")
    session_id = session_id_of(session_file)
    capsys.readouterr()

    pipe(monkeypatch, "again\n")
    assert main(["chat", *port, "--resume"]) == 0  # the newest that is not open

    out, err = capsys.readouterr()
    assert out == "> again\n(fake LLM) You said: again\n\n"
    assert err == (
        f"hare: resumed {session_id} (workspace {home})\n"
        f"hare: hare-core is recording to {session_file}\n"
    )
    assert list(daemon.session_dir.glob("*.jsonl")) == [session_file]
    assert main(["replay", str(session_file)]) == 0
    assert capsys.readouterr().out == (
        "> hello\n(fake LLM) You said: hello\n\n── resumed ──\n> again\n"
        "(fake LLM) You said: again\n\n"
    )


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--resume", "s-nothere"], "hare-core has no session s-nothere to resume"),
        (["--resume"], "hare-core has no session to resume"),
        (["--resume", "s-1", "--workspace", "."], "drop --workspace"),
    ],
)
def test_what_hare_core_cannot_resume(
    home: Path,
    start_daemon: StartDaemon,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    message: str,
) -> None:
    daemon = start_daemon()
    assert main(["chat", "--port", str(daemon.port), *flags]) == 2
    assert message in capsys.readouterr().err

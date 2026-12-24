"""SIGHUP (the terminal was closed) and SIGTERM (kill) on `hare chat` and `hare tui`.

Both must leave no session of theirs in hare-core. They run on a pseudo-terminal, as they
do under a real one, and hare-core is asked what is left. After `kill -9`, which no client
can clean up after, hare-core closes the session itself in time.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    SessionCreateCommand,
    SessionCreatedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import SessionSummary
from hare_code.rpc_client import RpcCallError, RpcClient

type StartAgent = Callable[..., subprocess.Popen[str]]

APPS = ("chat", "tui")
READY = {"chat": ">", "tui": "No session yet"}  # on screen once it takes input
NEW_SESSION = "/new\r"

# What nohup does about signals, without its nohup.out.
IGNORE_HUP = (
    "import os, signal, sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
    "os.execv(sys.argv[1], sys.argv[1:])"
)


def until(check: Callable[[], bool], what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError(f"no {what} within {timeout}s")
        time.sleep(0.02)


class Terminal:
    """A command on a pseudo-terminal of its own, which is its controlling terminal."""

    def __init__(self, args: list[str], cwd: Path, env: dict[str, str]) -> None:
        self._master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        self.process = subprocess.Popen(
            args,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        )
        os.close(slave)
        self._output = bytearray()
        self._open = True
        # Polled, not blocked in read(): close() must be able to take the terminal away.
        os.set_blocking(self._master, False)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while self._open:
            try:
                data = os.read(self._master, 65536)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:  # Linux: nothing has the terminal open any more
                return
            if not data:
                return
            self._output += data

    @property
    def output(self) -> str:
        return self._output.decode(errors="replace")

    def wait_for(self, text: str) -> None:
        until(lambda: text in self.output, f"{text!r} on screen")

    def type(self, text: str) -> None:
        os.write(self._master, text.encode())

    def close(self) -> None:
        """What closing the window does: the terminal is gone, and the kernel sends SIGHUP."""
        if self._open:
            self._open = False
            self._reader.join()
            os.close(self._master)


type OpenTerminal = Callable[..., Terminal]


@pytest.fixture
def open_terminal(tmp_path: Path, hare_env: dict[str, str]) -> Iterator[OpenTerminal]:
    """Returns `open(app, port, *flags, under=())`, which runs `hare app` on a Terminal.

    `under` goes before the command, like nohup would.
    """
    terminals: list[Terminal] = []

    def open_(app: str, port: int, *flags: str, under: tuple[str, ...] = ()) -> Terminal:
        command = [*under, sys.executable, "-m", "hare_code.cli", app, "--port", str(port)]
        terminal = Terminal([*command, *flags], tmp_path, {**hare_env, "TERM": "xterm-256color"})
        terminals.append(terminal)
        return terminal

    yield open_
    for terminal in terminals:
        terminal.process.kill()  # does nothing once wait() has seen it end
        terminal.process.wait(timeout=5)
        terminal.close()


@pytest.fixture
def silent_llm() -> Iterator[int]:
    """The port of an LLM API that takes every request and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def sessions(port: int) -> list[SessionSummary]:
    """What hare-core holds, asked over a connection of our own."""

    async def ask() -> list[SessionSummary]:
        async with await RpcClient.connect("127.0.0.1", port) as client:
            result = await client.call(
                CoreSubscribeCommand.METHOD, CoreSubscribeCommand(), CoreSubscribedResult
            )
            return result.sessions

    return asyncio.run(ask())


def another_clients_session(port: int, workspace: Path) -> str:
    async def create() -> str:
        async with await RpcClient.connect("127.0.0.1", port) as client:
            command = SessionCreateCommand(workspace=str(workspace), record=False)
            result = await client.call(SessionCreateCommand.METHOD, command, SessionCreatedResult)
            return result.session_id

    return asyncio.run(create())


def ask_something(terminal: Terminal, app: str, port: int, state: str = "idle") -> None:
    """Start the app's session with a question; return once its turn is in `state`."""
    terminal.wait_for(READY[app])
    terminal.type("hello\r")
    until(
        lambda: any(s.turns == 1 and s.state == state for s in sessions(port)),
        f"{state} session with a turn",
    )


def logged_errors(tmp_path: Path, app: str) -> list[str]:
    log = (tmp_path / "logs" / f"hare-{app}.log").read_text()
    return [line for line in log.splitlines() if " ERROR " in line]


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGTERM], ids=lambda sig: sig.name)
@pytest.mark.parametrize("app", APPS)
def test_a_signal_closes_the_session(
    open_terminal: OpenTerminal, agent_process: int, app: str, sig: signal.Signals
) -> None:
    terminal = open_terminal(app, agent_process)
    ask_something(terminal, app, agent_process)

    terminal.process.send_signal(sig)

    assert terminal.process.wait(timeout=5) == 128 + sig
    assert sessions(agent_process) == []
    assert "Traceback" not in terminal.output


@pytest.mark.parametrize(
    "sig", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT], ids=lambda sig: sig.name
)
def test_a_signal_closes_the_session_of_a_chat_waiting_on_a_pipe(
    agent_process: int, tmp_path: Path, hare_env: dict[str, str], sig: signal.Signals
) -> None:
    """It waits in input(), while its event loop runs in another thread."""
    command = [sys.executable, "-m", "hare_code.cli", "chat", "--port", str(agent_process)]
    with (tmp_path / "chat.out").open("w+") as output:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=output, stderr=output, cwd=tmp_path, env=hare_env
        )
        try:
            assert process.stdin is not None
            process.stdin.write(b"hello\n")
            process.stdin.flush()
            until(
                lambda: any(s.turns and s.state == "idle" for s in sessions(agent_process)), "turn"
            )
            time.sleep(0.3)  # it has to hear of the turn's end, and ask for the next line

            process.send_signal(sig)

            assert process.wait(timeout=5) == 128 + sig
        finally:
            process.kill()  # does nothing once wait() has seen it end
            process.communicate(timeout=5)
        output.seek(0)
        assert "Traceback" not in output.read()
    assert sessions(agent_process) == []


@pytest.mark.parametrize("app", APPS)
def test_closing_the_terminal_closes_the_session(
    open_terminal: OpenTerminal, agent_process: int, tmp_path: Path, app: str
) -> None:
    terminal = open_terminal(app, agent_process)
    ask_something(terminal, app, agent_process)

    terminal.close()

    terminal.process.wait(timeout=5)
    assert sessions(agent_process) == []
    assert logged_errors(tmp_path, app) == []  # nothing tripped over the missing screen


def test_closing_the_terminal_of_a_busy_tui_closes_its_session(
    open_terminal: OpenTerminal, agent_process: int
) -> None:
    """The TUI goes on drawing for a moment on a terminal that is gone."""
    terminal = open_terminal("tui", agent_process)
    ask_something(terminal, "tui", agent_process)
    (session,) = sessions(agent_process)
    done = threading.Event()

    async def keep_it_drawing() -> None:
        async with await RpcClient.connect("127.0.0.1", agent_process) as client:
            command = TurnStartCommand(session_id=session.session_id, text="a line\n" * 20)
            while not done.is_set():
                with contextlib.suppress(RpcCallError):  # the last turn still runs, or closed
                    await client.call(TurnStartCommand.METHOD, command, TurnStartResult)
                await asyncio.sleep(0.002)

    other = threading.Thread(target=lambda: asyncio.run(keep_it_drawing()))
    other.start()
    try:
        time.sleep(0.4)
        terminal.close()
        terminal.process.wait(timeout=5)
    finally:
        done.set()
        other.join()

    assert sessions(agent_process) == []


@pytest.mark.parametrize("how", ["SIGTERM", "terminal closed"])
@pytest.mark.parametrize("app", APPS)
def test_a_running_turn_does_not_keep_the_session(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    silent_llm: int,
    open_terminal: OpenTerminal,
    tmp_path: Path,
    app: str,
    how: str,
) -> None:
    port = free_port()
    nim = {"HARE_NIM_BASE_URL": f"http://127.0.0.1:{silent_llm}", "NVIDIA_API_KEY": "test"}
    start_agent(port=port, env=nim)
    terminal = open_terminal(app, port, "--llm", "nim")
    ask_something(terminal, app, port, state="running")

    if how == "SIGTERM":
        terminal.process.terminate()
    else:
        terminal.close()

    terminal.process.wait(timeout=5)
    assert sessions(port) == []
    assert logged_errors(tmp_path, app) == []


@pytest.mark.parametrize("app", APPS)
def test_a_repeated_signal_does_not_stop_the_cleanup(
    open_terminal: OpenTerminal, agent_process: int, app: str
) -> None:
    """Closing one window can send several SIGHUPs: the kernel's, the shell's, uv run's."""
    terminal = open_terminal(app, agent_process)
    ask_something(terminal, app, agent_process)

    for _ in range(3):
        terminal.process.send_signal(signal.SIGHUP)
        time.sleep(0.001)

    terminal.process.wait(timeout=5)
    assert sessions(agent_process) == []


@pytest.mark.parametrize("app", APPS)
def test_another_clients_session_stays(
    open_terminal: OpenTerminal, agent_process: int, tmp_path: Path, app: str
) -> None:
    theirs = another_clients_session(agent_process, tmp_path)
    terminal = open_terminal(app, agent_process)
    if app == "tui":  # hare chat starts a session of its own by itself
        terminal.wait_for(theirs)
        terminal.type(NEW_SESSION)
    until(lambda: len(sessions(agent_process)) == 2, "second session")

    terminal.process.terminate()

    terminal.process.wait(timeout=5)
    assert [session.session_id for session in sessions(agent_process)] == [theirs]


@pytest.mark.parametrize("app", APPS)
def test_a_stuck_hare_core_cannot_keep_it_alive(
    start_agent: StartAgent, free_port: Callable[[], int], open_terminal: OpenTerminal, app: str
) -> None:
    port = free_port()
    agent = start_agent(port=port)
    terminal = open_terminal(app, port, "--timeout", "1")
    ask_something(terminal, app, port)
    agent.send_signal(signal.SIGSTOP)

    terminal.process.terminate()

    assert terminal.process.wait(timeout=5) == 128 + signal.SIGTERM


@pytest.mark.parametrize("app", APPS)
def test_a_session_being_created_is_closed_too(open_terminal: OpenTerminal, app: str) -> None:
    """The signal comes before the reply that tells the client its session's id."""
    methods: list[str] = []
    created = threading.Event()
    signalled = threading.Event()
    results: dict[str, dict[str, object]] = {
        "core.subscribe": {"last_seq": 0, "sessions": []},
        "session.create": {
            "session_id": "s-1",
            "workspace": "/work",
            "llm_name": "fake LLM",
            "session_file": None,
            "opened_seq": 1,
        },
        "session.subscribe": {"last_seq": 0, "turn_running": False, "replay_from": None},
    }

    def serve(listener: socket.socket) -> None:
        connection, _ = listener.accept()
        with connection, connection.makefile("rwb") as stream:
            for line in stream:
                request = json.loads(line)
                methods.append(request["method"])
                if request["method"] == "session.create":
                    created.set()
                    signalled.wait(timeout=5)
                result = results.get(request["method"], {})
                reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
                stream.write(json.dumps(reply).encode() + b"\n")
                stream.flush()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = threading.Thread(target=serve, args=(listener,), daemon=True)
        server.start()
        terminal = open_terminal(app, listener.getsockname()[1])
        if app == "tui":  # hare chat starts its session by itself
            terminal.wait_for(READY[app])
            terminal.type(NEW_SESSION)
        assert created.wait(timeout=10)

        terminal.process.terminate()
        time.sleep(0.1)  # let it arrive first
        signalled.set()

        assert terminal.process.wait(timeout=5) == 128 + signal.SIGTERM
        server.join(timeout=5)

    assert methods[-1] == "session.close"


def test_after_kill_9_hare_core_closes_the_session_in_time(
    start_agent: StartAgent, free_port: Callable[[], int], open_terminal: OpenTerminal
) -> None:
    port = free_port()
    agent = start_agent(port=port, env={"HARE_SESSION_IDLE_HOURS": str(1.5 / 3600)})
    killed, alive = open_terminal("chat", port), open_terminal("chat", port)
    until(lambda: len(sessions(port)) == 2, "two sessions")

    killed.process.kill()
    killed.process.wait(timeout=5)

    assert len(sessions(port)) == 2  # not at once
    until(lambda: len(sessions(port)) == 1, "session closed")
    time.sleep(2)
    assert len(sessions(port)) == 1  # the other one is in use
    assert alive.process.poll() is None
    agent.terminate()
    _, log = agent.communicate(timeout=5)
    assert "closing a session nobody uses" in log


@pytest.mark.parametrize("app", APPS)
def test_under_nohup_sighup_is_still_ignored(
    open_terminal: OpenTerminal, agent_process: int, app: str
) -> None:
    terminal = open_terminal(app, agent_process, under=(sys.executable, "-c", IGNORE_HUP))
    ask_something(terminal, app, agent_process)

    terminal.process.send_signal(signal.SIGHUP)

    with pytest.raises(subprocess.TimeoutExpired):
        terminal.process.wait(timeout=0.5)
    assert len(sessions(agent_process)) == 1

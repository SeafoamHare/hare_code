"""hare-core listening for WebSocket (HARE_WS_HOST), and `hare --url` talking to it.

Real processes on both ends; only what a user sees is checked. A chat over WebSocket
must look exactly like the same chat over TCP.
"""

import re
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]

QUESTIONS = "hello\nHow long is README.md?\n"


def untimed(text: str) -> str:
    return re.sub(r"\d+ms", "Nms", text)


def wait_for_port(port: int, timeout: float = 5.0) -> None:
    """hare-core opens its WebSocket listener just after its TCP one."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"nothing listens on port {port} within {timeout}s")


def start_with_websocket(start_agent: StartAgent, free_port: Callable[[], int]) -> tuple[int, int]:
    """A hare-core listening on TCP and WebSocket; returns both ports."""
    port, ws_port = free_port(), free_port()
    start_agent(port=port, env={"HARE_WS_HOST": "127.0.0.1", "HARE_WS_PORT": str(ws_port)})
    wait_for_port(ws_port)
    return port, ws_port


def test_ping_over_websocket(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare
) -> None:
    _, ws_port = start_with_websocket(start_agent, free_port)

    result = run_hare("ping", "--url", f"ws://127.0.0.1:{ws_port}")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"
    assert result.stderr == ""


def test_a_chat_over_websocket_looks_like_one_over_tcp(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare, tmp_path: Path
) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    port, ws_port = start_with_websocket(start_agent, free_port)

    over_tcp = run_hare("chat", "--port", str(port), stdin=QUESTIONS)
    over_ws = run_hare("chat", "--url", f"ws://127.0.0.1:{ws_port}", stdin=QUESTIONS)

    assert over_tcp.returncode == over_ws.returncode == 0, over_ws.stderr
    assert "(fake LLM) README.md: 3 lines" in over_ws.stdout
    assert untimed(over_ws.stdout) == untimed(over_tcp.stdout)


def test_hare_core_refuses_websocket_beyond_loopback(start_agent: StartAgent) -> None:
    agent = start_agent(env={"HARE_WS_HOST": "0.0.0.0"})

    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 2
    assert "HARE_WS_HOST" in stderr
    assert "loopback" in stderr


def test_a_url_beyond_loopback_is_refused_before_connecting(run_hare: RunHare) -> None:
    result = run_hare("ping", "--url", "ws://192.0.2.1:7438")

    assert result.returncode == 2
    assert "loopback" in result.stderr
    assert "Traceback" not in result.stderr


def test_ping_without_a_websocket_listener_fails_clearly(
    free_port: Callable[[], int], run_hare: RunHare
) -> None:
    result = run_hare("ping", "--url", f"ws://127.0.0.1:{free_port()}")

    assert result.returncode == 1
    assert "cannot reach the agent" in result.stderr
    assert "HARE_WS_HOST" in result.stderr

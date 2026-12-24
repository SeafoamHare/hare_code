"""hare-core listening for WebSocket (HARE_WS_HOST), and `hare --url` talking to it.

Real processes on both ends; only what a user sees is checked. A chat over WebSocket
must look exactly like the same chat over TCP (in a clone, ADR 0010). With
HARE_TOKENS_FILE, only a client with the token gets in, and the token is nowhere in what
either side writes.
"""

import re
import signal
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hare_code.core.auth import hash_token, new_token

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


def start_with_websocket(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    env: dict[str, str] | None = None,
) -> tuple[int, int]:
    """A hare-core listening on TCP and WebSocket; returns both ports."""
    port, ws_port = free_port(), free_port()
    start_agent(
        port=port,
        env={"HARE_WS_HOST": "127.0.0.1", "HARE_WS_PORT": str(ws_port), **(env or {})},
    )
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
    start_agent: StartAgent,
    free_port: Callable[[], int],
    run_hare: RunHare,
    tmp_path: Path,
    git_host: Any,
) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    url = git_host.publish({"README.md": "a\nb\nc\n"})
    clones = {"HARE_CLONE_DIR": str(tmp_path / "clones"), **git_host.env}
    port, ws_port = start_with_websocket(start_agent, free_port, clones)

    over_tcp = run_hare("chat", "--port", str(port), stdin=QUESTIONS)
    over_ws = run_hare("chat", "--url", f"ws://127.0.0.1:{ws_port}", "--repo", url, stdin=QUESTIONS)

    assert over_tcp.returncode == over_ws.returncode == 0, over_ws.stderr
    assert "(fake LLM) README.md: 3 lines" in over_ws.stdout
    assert untimed(over_ws.stdout) == untimed(over_tcp.stdout)


def test_over_websocket_hare_core_caps_what_a_session_may_be(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    run_hare: RunHare,
    tmp_path: Path,
    git_host: Any,
) -> None:
    url = git_host.publish({"README.md": "a\n"})
    env = {"HARE_CLONE_DIR": str(tmp_path / "clones"), "HARE_BASH": "allow", **git_host.env}
    _, ws_port = start_with_websocket(start_agent, free_port, env)
    ws = f"ws://127.0.0.1:{ws_port}"

    a_path = run_hare("chat", "--url", ws)
    allow = run_hare("chat", "--url", ws, "--repo", url, "--bash", "allow")
    lowered = run_hare("chat", "--url", ws, "--repo", url, stdin="$ echo ran\n")

    assert a_path.returncode == 2
    assert "hare: --workspace: over WebSocket hare-core picks the workspace" in a_path.stderr
    assert allow.returncode == 2
    assert "hare: --bash allow: over WebSocket bash may be ask at most" in allow.stderr
    assert "HARE_REMOTE_BASH_MAX" in allow.stderr
    # HARE_BASH=allow is lowered to ask, and nobody approves.
    assert lowered.returncode == 0, lowered.stderr
    assert "ran" not in lowered.stdout.replace("echo ran", "")
    assert "denied" in lowered.stdout


def test_hare_core_refuses_websocket_beyond_loopback_without_tokens(
    start_agent: StartAgent,
) -> None:
    agent = start_agent(env={"HARE_WS_HOST": "0.0.0.0"})

    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 2
    assert "HARE_WS_HOST" in stderr
    assert "HARE_TOKENS_FILE" in stderr


def test_hare_core_refuses_websocket_beyond_loopback_with_no_token_in_the_file(
    start_agent: StartAgent, tmp_path: Path
) -> None:
    tokens = tmp_path / "tokens"
    tokens.write_text("# nobody yet\n")
    agent = start_agent(env={"HARE_WS_HOST": "0.0.0.0", "HARE_TOKENS_FILE": str(tokens)})

    _, stderr = agent.communicate(timeout=10)

    assert agent.returncode == 2
    assert "holds no token hash" in stderr


def test_only_the_token_gets_in_and_it_is_written_nowhere(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare, tmp_path: Path
) -> None:
    token = new_token()
    tokens = tmp_path / "tokens"
    tokens.write_text(hash_token(token) + "\n")
    (tmp_path / "token").write_text(token + "\n")
    port, ws_port = free_port(), free_port()
    agent = start_agent(
        port=port,
        env={
            "HARE_WS_HOST": "127.0.0.1",
            "HARE_WS_PORT": str(ws_port),
            "HARE_TOKENS_FILE": str(tokens),
            "HARE_TRACE_DIR": str(tmp_path / "trace"),
            "HARE_LOG_LEVEL": "DEBUG",  # websockets would log the headers at DEBUG
        },
    )
    wait_for_port(ws_port)
    url = f"ws://127.0.0.1:{ws_port}"

    without = run_hare("ping", "--url", url)
    wrong = run_hare("ping", "--url", url, env={"HARE_TOKEN": new_token()})
    from_env = run_hare("ping", "--url", url, env={"HARE_TOKEN": token, "HARE_LOG_LEVEL": "DEBUG"})
    from_file = run_hare("ping", "--url", url, "--token-file", "token")
    agent.send_signal(signal.SIGTERM)
    agent.wait(timeout=10)

    assert (without.returncode, wrong.returncode) == (1, 1)
    assert "HTTP 401" in without.stderr
    assert "set HARE_TOKEN or give --token-file" in without.stderr
    assert "does not know this token" in wrong.stderr
    assert (from_env.stdout.strip(), from_file.stdout.strip()) == ("pong", "pong"), from_env.stderr
    # Everything either side wrote: logs, trace, stderr, session files.
    written = [
        path
        for path in tmp_path.rglob("*")
        if path.is_file() and path.name != "token" and "__pycache__" not in path.parts
    ]
    assert any(path.suffix == ".jsonl" for path in written)
    for path in written:
        assert token not in path.read_text(errors="replace"), path
    outputs = [without, wrong, from_env, from_file]
    assert all(token not in result.stdout + result.stderr for result in outputs)
    principal = hash_token(token)[:8]
    trace = next(tmp_path.joinpath("trace").rglob("trace.jsonl")).read_text()
    assert f'"principal":"{principal}"' in trace


def test_a_session_is_its_owner_s_through_a_new_token(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    run_hare: RunHare,
    tmp_path: Path,
    git_host: Any,
) -> None:
    """Two people: neither resumes the other's session; amy resumes hers with a new token."""
    url = git_host.publish({"README.md": "a\nb\nc\n"})
    amy, amy_later, bob = new_token(), new_token(), new_token()
    tokens = tmp_path / "tokens"

    def serve(amys: str) -> tuple[subprocess.Popen[str], str]:
        tokens.write_text(f"{hash_token(amys)} amy\n{hash_token(bob)} bob\n")
        ws_port = free_port()
        agent = start_agent(
            port=free_port(),
            env={
                "HARE_WS_HOST": "127.0.0.1",
                "HARE_WS_PORT": str(ws_port),
                "HARE_TOKENS_FILE": str(tokens),
                "HARE_CLONE_DIR": str(tmp_path / "clones"),
                "HARE_SESSION_DIR": str(tmp_path / "core-sessions"),
                **git_host.env,
            },
        )
        wait_for_port(ws_port)
        return agent, f"ws://127.0.0.1:{ws_port}"

    agent, ws = serve(amy)
    first = run_hare("chat", "--url", ws, "--repo", url, stdin="hello\n", env={"HARE_TOKEN": amy})
    assert first.returncode == 0, first.stderr
    (session_file,) = (tmp_path / "core-sessions").rglob("*.jsonl")
    found = re.search(r"s-[0-9a-f]+", session_file.name)
    assert found is not None
    session_id = found[0]
    agent.send_signal(signal.SIGTERM)
    agent.wait(timeout=10)

    _, ws = serve(amy_later)
    resume = ("chat", "--url", ws, "--resume", session_id)
    not_his = run_hare(*resume, stdin="hello\n", env={"HARE_TOKEN": bob})
    old_token = run_hare(*resume, stdin="hello\n", env={"HARE_TOKEN": amy})
    hers = run_hare(*resume, stdin="How long is README.md?\n", env={"HARE_TOKEN": amy_later})

    assert not_his.returncode == 2
    assert f"hare: hare-core has no session {session_id} to resume" in not_his.stderr
    assert "HTTP 401" in old_token.stderr
    assert hers.returncode == 0, hers.stderr
    assert "(fake LLM) README.md: 3 lines" in hers.stdout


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

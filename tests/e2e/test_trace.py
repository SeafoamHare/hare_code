"""`hare-core --trace-dir` as a user runs it: a chat through it leaves a trace to read.

Only what a user sees is checked: the files, their permissions, and what jq would find.
"""

import json
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

type StartAgent = Callable[..., subprocess.Popen[str]]
type RunHare = Callable[..., subprocess.CompletedProcess[str]]


def test_a_chat_through_hare_core_is_traced(
    start_agent: StartAgent, run_hare: RunHare, free_port: Callable[[], int], tmp_path: Path
) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    port = free_port()
    agent = start_agent("--trace-dir", str(tmp_path / "traces"), port=port)

    chat = run_hare("chat", "--port", str(port), stdin="How long is README.md?\n")
    agent.send_signal(signal.SIGINT)
    _, stderr = agent.communicate(timeout=10)

    assert chat.returncode == 0, chat.stderr
    assert agent.returncode == 0, stderr
    (run_dir,) = (tmp_path / "traces").iterdir()
    assert f"trace={run_dir}" in stderr  # the startup log says where
    trace = run_dir / "trace.jsonl"
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(trace.stat().st_mode) == 0o600

    entries: list[dict[str, Any]] = [json.loads(line) for line in trace.read_text().splitlines()]
    records = [entry["record"] for entry in entries]
    assert [entry["n"] for entry in entries] == list(range(1, len(entries) + 1))
    # The fixture's readiness probe is a connection too (c1, no lines); the chat's comes next.
    chat_conn = next(r["conn"] for r in records if r["kind"] == "rpc.request")
    chats = [r for r in records if r.get("conn") == chat_conn]
    assert chats[0]["kind"] == "conn.opened"
    assert chats[-1] == records[-2] == {"kind": "conn.closed", "conn": chat_conn}
    assert records[0]["kind"] == "trace.started"
    assert records[-1] == {"kind": "trace.closed", "last_n": len(records) - 1}
    methods = [r["method"] for r in records if r["kind"] == "rpc.request"]
    assert methods[:3] == ["session.create", "session.subscribe", "turn.start"]
    assert [r["type"] for r in records if r["kind"] == "event"] == [
        "session.started",
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "tool.finished",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    pushed = [r["type"] for r in records if r["kind"] == "push"]
    assert pushed.count("tool.finished") == 1
    assert "Traceback" not in stderr


# ---- hare trace, on a real hare-core ----


def test_hare_trace_follows_hare_core_and_accounts_for_every_record(
    start_agent: StartAgent,
    run_hare: RunHare,
    hare_env: dict[str, str],
    free_port: Callable[[], int],
    tmp_path: Path,
) -> None:
    """Started before hare-core: waits for its run, reads it as it is written, and finds
    every n from trace.started to trace.closed."""
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    traces = tmp_path / "traces"
    follower = subprocess.Popen(
        [sys.executable, "-m", "hare_code.cli", "trace", "-f", "--raw"],
        cwd=tmp_path,
        env={**hare_env, "HARE_TRACE_DIR": str(traces)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(follower.stdout or []), daemon=True)
    reader.start()
    try:
        port = free_port()
        agent = start_agent("--trace-dir", str(traces), port=port)
        chat = run_hare("chat", "--port", str(port), stdin="How long is README.md?\n")
        agent.send_signal(signal.SIGINT)
        agent.communicate(timeout=10)
        assert chat.returncode == 0, chat.stderr

        deadline = time.monotonic() + 10
        while not any('"trace.closed"' in line for line in lines):
            assert time.monotonic() < deadline, f"hare trace -f never saw trace.closed: {lines}"
            time.sleep(0.05)
    finally:
        follower.send_signal(signal.SIGINT)
        _, stderr = follower.communicate(timeout=10)
        reader.join(timeout=5)

    assert follower.returncode == 130, stderr
    entries = [json.loads(line) for line in lines]
    assert [entry["n"] for entry in entries] == list(range(1, len(entries) + 1))
    assert entries[0]["record"]["kind"] == "trace.started"
    assert entries[-1]["record"] == {"kind": "trace.closed", "last_n": len(entries) - 1}
    (run_dir,) = traces.iterdir()
    assert stderr == f"── {run_dir.name} ──\n"  # nothing missing, nothing unreadable


def test_hare_trace_says_when_hare_core_died_without_closing(
    start_agent: StartAgent, run_hare: RunHare, free_port: Callable[[], int], tmp_path: Path
) -> None:
    traces = tmp_path / "traces"
    port = free_port()
    agent = start_agent("--trace-dir", str(traces), port=port)
    assert run_hare("ping", "--port", str(port)).returncode == 0
    agent.kill()
    agent.wait(timeout=10)  # reaped: a zombie still answers kill(pid, 0)

    result = run_hare("trace", env={"HARE_TRACE_DIR": str(traces)})

    assert result.returncode == 1, result.stderr
    assert "ended without closing the trace; records after n=" in result.stderr
    assert '"' not in result.stdout.splitlines()[0]  # human output, not --raw

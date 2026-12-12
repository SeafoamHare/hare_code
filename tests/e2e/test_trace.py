"""`hare-core --trace-dir` as a user runs it: a chat through it leaves a trace to read.

Only what a user sees is checked: the files, their permissions, and what jq would find.
"""

import json
import signal
import stat
import subprocess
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
    assert chats[-1] == records[-1] == {"kind": "conn.closed", "conn": chat_conn}
    methods = [r["method"] for r in records if r["kind"] == "rpc.request"]
    assert methods[:3] == ["session.create", "session.subscribe", "turn.start"]
    assert [r["type"] for r in records if r["kind"] == "event"] == [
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

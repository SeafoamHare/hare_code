"""`hare chat` (through hare-core and --local) and `hare replay` as real processes.

What a user types and sees.

Only stdout, stderr, exit codes and the session file's existence are checked.
"""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]

QUESTIONS = "hello\nHow long is README.md and nope.md?\n"
ANSWERS = (
    "> hello\n"
    "(fake LLM) You said: hello\n"
    "\n"
    "> How long is README.md and nope.md?\n"
    "  -> read_file path=README.md\n"
    "  ok read_file  Nms\n"
    "  -> read_file path=nope.md\n"
    "  error read_file  Nms  file not found: nope.md\n"
    "(fake LLM) README.md: 3 lines\n"
    "nope.md: error: file not found: nope.md\n"
    "\n"
)


def untimed(text: str) -> str:
    return re.sub(r"\d+ms", "Nms", text)


def test_chat_then_replay_shows_the_same_conversation(run_hare: RunHare, tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")

    chat = run_hare("chat", "--local", stdin=QUESTIONS)

    assert chat.returncode == 0, chat.stderr
    (session,) = (tmp_path / "sessions").glob("*.jsonl")
    assert chat.stderr == f"hare: recording to {session}\n"
    assert untimed(chat.stdout) == ANSWERS

    by_name = run_hare("replay", str(session))
    newest = run_hare("replay")

    assert by_name.returncode == newest.returncode == 0
    assert by_name.stdout == newest.stdout == chat.stdout  # durations come from the file


def test_chat_through_hare_core_then_replay(
    run_hare: RunHare, agent_process: int, tmp_path: Path
) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")

    chat = run_hare("chat", "--port", str(agent_process), stdin=QUESTIONS)

    assert chat.returncode == 0, chat.stderr
    # hare-core wrote the file, in its own HARE_SESSION_DIR; the chat's stays empty.
    (session,) = (tmp_path / "core-sessions").glob("*.jsonl")
    assert not (tmp_path / "sessions").exists()
    assert chat.stderr == f"hare: hare-core is recording to {session}\n"
    assert untimed(chat.stdout) == ANSWERS

    replay = run_hare("replay", str(session))

    assert replay.returncode == 0
    assert replay.stdout == chat.stdout


def test_chat_without_hare_core_says_what_to_do(
    run_hare: RunHare, free_port: Callable[[], int]
) -> None:
    result = run_hare("chat", "--port", str(free_port()))

    assert result.returncode == 1
    assert "is hare-core running?" in result.stderr
    assert "hare chat --local" in result.stderr


def test_replay_with_nothing_recorded(run_hare: RunHare) -> None:
    result = run_hare("replay")

    assert result.returncode == 1
    assert "no session to replay" in result.stderr

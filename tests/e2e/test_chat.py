"""`hare chat` (through hare-core and --local) and `hare replay` as real processes.

What a user types and sees.

Only stdout, stderr, exit codes and the session file's existence are checked.
"""

import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]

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


def test_two_chats_at_once_each_see_and_record_only_their_own_session(
    start_agent: StartAgent, free_port: Callable[[], int], hare_env: dict[str, str], tmp_path: Path
) -> None:
    """Two `hare chat` through one hare-core, their turns running at the same time.

    The commands wait on files, not on time: A's command runs until the test sees B
    exit, and B's command runs only once A's has started. So B's turn runs while A's does,
    and B must end while A is still running.
    """
    port = free_port()
    start_agent(port=port, env={"HARE_BASH": "allow"})
    inputs = {
        "A": "$ touch a-started; until [ -e b-exited ]; do sleep 0.05; done; echo from-A\n"
        "hello from A\n",
        "B": "$ until [ -e a-started ]; do sleep 0.05; done; echo from-B\nhello from B\n",
    }
    chats = {}
    for name, text in inputs.items():
        typed = tmp_path / f"{name}.in"  # piped, like `hare chat < questions.txt`
        typed.write_text(text)
        with typed.open() as stdin:
            chats[name] = subprocess.Popen(
                [sys.executable, "-m", "hare_code.cli", "chat", "--port", str(port)],
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=tmp_path,
                env=hare_env,
            )
    try:
        b_out, b_err = chats["B"].communicate(timeout=10)
        assert chats["A"].poll() is None  # B ended on its own, with A's turn still running
        (tmp_path / "b-exited").touch()
        a_out, a_err = chats["A"].communicate(timeout=10)
    finally:
        (tmp_path / "b-exited").touch()
        for chat in chats.values():
            if chat.poll() is None:
                chat.kill()
                chat.communicate()

    outputs = {"A": (a_out, a_err), "B": (b_out, b_err)}
    files: dict[str, Path] = {}
    for name, (out, err) in outputs.items():
        other = "B" if name == "A" else "A"
        assert chats[name].returncode == 0, err
        assert f"from-{name}" in out
        assert f"from-{other}" not in out
        assert f"from {other}" not in out
        match = re.fullmatch(r"hare: hare-core is recording to (\S+)\n", err)
        assert match, err
        files[name] = Path(match[1])
    assert files["A"] != files["B"]
    assert sorted(files.values()) == sorted((tmp_path / "core-sessions").glob("*.jsonl"))

    for name, path in files.items():
        other = "B" if name == "A" else "A"
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert [r["seq"] for r in records] == list(range(1, len(records) + 1))
        turns = [r["event"]["text"] for r in records if r["event"]["type"] == "turn.started"]
        assert turns == inputs[name].splitlines()
        ends = [r["event"]["type"] for r in records if r["event"]["type"].startswith("turn.")]
        assert ends == ["turn.started", "turn.finished"] * 2
        assert f"from-{other}" not in path.read_text()
        assert f"from {other}" not in path.read_text()


def test_hare_core_starts_each_session_with_the_users_instructions(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare, tmp_path: Path
) -> None:
    # The whole way from HARE_INSTRUCTIONS to a session (docs/design/memory.md 4.1): hare-core
    # reads the user's HARE.md and the workspace's for each session, and records which.
    mine = tmp_path / "mine.md"
    mine.write_text("answer in Traditional Chinese\n")
    (tmp_path / "HARE.md").write_text("run tests with make verify\n")  # the chat's workspace
    port = free_port()
    start_agent(port=port, env={"HARE_INSTRUCTIONS": str(mine)})

    chat = run_hare("chat", "--port", str(port), stdin="hello\n")

    assert chat.returncode == 0, chat.stderr
    assert chat.stdout.startswith(f"memory: {mine}, HARE.md\n> hello\n")
    (session,) = (tmp_path / "core-sessions").glob("*.jsonl")
    loaded = [json.loads(line)["event"] for line in session.read_text().splitlines()][1]
    assert loaded["type"] == "memory.loaded"
    assert [s["path"] for s in loaded["sources"]] == [str(mine), str(tmp_path / "HARE.md")]


def test_hare_core_gives_each_session_its_memory(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare, tmp_path: Path
) -> None:
    # The whole way from HARE_MEMORY_DIR to a session (docs/design/memory.md 5): the index
    # the model keeps is read for every session, and shown as read.
    memory = tmp_path / "memory"
    (memory / "global").mkdir(parents=True)
    (memory / "global" / "MEMORY.md").write_text("- preferences.md: short answers\n")
    port = free_port()
    start_agent(port=port, env={"HARE_MEMORY_DIR": str(memory)})

    chat = run_hare("chat", "--port", str(port), stdin="hello\n")

    assert chat.returncode == 0, chat.stderr
    assert chat.stdout.startswith("memory: global/MEMORY.md\n> hello\n")

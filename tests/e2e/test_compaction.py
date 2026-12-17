"""A session nearing its context window, through a real hare-core (docs/design/compaction.md 11).

Old tool results are cleared, then the earlier turn is summarized, in the middle of a turn
that goes on to answer. The session file still holds every word, `hare replay` shows the
same lines, and a resumed session rebuilds the compacted history and goes on with it.
"""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]

FILES = "abcdefgh"
LINES = 40
# The fake LLM reads every file a message names. Eight results, six kept: the second turn
# clears the two oldest, and is still past compact_at, so it summarizes the first.
QUESTIONS = "a.txt b.txt c.txt d.txt\ne.txt f.txt g.txt h.txt\n"
# The window where both tiers run is about 12000 to 15000 with these files: below it the
# history is summarized before anything is cleared, above it clearing is enough. It moves
# with the size of the system prompt and the tool specs; re-center it if they grow a lot.
CONTEXT = {"HARE_CONTEXT_TOKENS": "13500", "HARE_NIM_MAX_TOKENS": "256"}

CLEARED = re.compile(r"── cleared 2 old tool results \(\d+ characters\) to save context ──\n")
COMPACTED = re.compile(r"── compacted: 1 earlier turn summarized, ~\d+k -> ~\d+k tokens ──\n")


def write_files(workspace: Path) -> None:
    for name in FILES:
        body = "".join(f"{name} line {i:02d} {'x' * 60}\n" for i in range(LINES))
        (workspace / f"{name}.txt").write_text(f"{body}{name}-END\n")


def answer(names: str) -> str:
    return "\n".join(f"{name}.txt: {LINES + 1} lines" for name in names)


def test_compaction_clears_summarizes_and_survives_replay_and_resume(
    run_hare: RunHare,
    start_agent: StartAgent,
    free_port: Callable[[], int],
    tmp_path: Path,
) -> None:
    write_files(tmp_path)
    port = free_port()
    start_agent(port=port, env=CONTEXT)

    chat = run_hare("chat", "--port", str(port), stdin=QUESTIONS)

    assert chat.returncode == 0, chat.stderr
    first, second = chat.stdout.split("> e.txt f.txt g.txt h.txt\n")
    assert "── " not in first  # nothing to make room for yet
    cleared, compacted = CLEARED.search(second), COMPACTED.search(second)
    assert cleared is not None and compacted is not None, second
    assert cleared.start() < compacted.start()  # the cheap tier first
    # The turn goes on after the summary and answers from its own results.
    assert second.endswith(f"(fake LLM) {answer('efgh')}\n\n"), second

    # Compaction changes what the model sees, never the record: every result is there.
    (session,) = (tmp_path / "core-sessions").glob("*.jsonl")
    recorded = session.read_text()
    for name in FILES:
        assert f"{name}-END" in recorded

    replay = run_hare("replay", str(session))
    assert replay.returncode == 0, replay.stderr
    assert replay.stdout == chat.stdout

    # A new hare-core rebuilds the compacted history from the session file. The fake LLM
    # checks every history it is sent, so one rebuilt wrong fails this turn.
    port = free_port()
    start_agent(port=port, env=CONTEXT)
    resumed = run_hare("chat", "--port", str(port), "--resume", stdin="a.txt\n")

    assert resumed.returncode == 0, resumed.stderr
    # It starts from the compacted history, so its first call needs no room made. Rebuilt
    # without the summary, the whole first turn is back and gets summarized again first.
    assert resumed.stdout.startswith("> a.txt\n  -> read_file path=a.txt\n"), resumed.stdout
    assert resumed.stdout.endswith(f"(fake LLM) {answer('a')}\n\n"), resumed.stdout
    assert "turn failed" not in resumed.stdout


def test_a_context_the_system_prompt_fills_is_said_once_and_never_summarized(
    run_hare: RunHare,
    start_agent: StartAgent,
    free_port: Callable[[], int],
    tmp_path: Path,
) -> None:
    """HARE_CONTEXT_TOKENS far below the model's: the system prompt and the tool specs alone
    are past compact_at. Summarizing the turns cannot make room, so none is asked for, and
    the chat says so once rather than before every call."""
    port = free_port()
    start_agent(port=port, env={"HARE_CONTEXT_TOKENS": "3000", "HARE_NIM_MAX_TOKENS": "256"})

    chat = run_hare("chat", "--port", str(port), stdin="hello\nhi\nhey\nyo\n")

    assert chat.returncode == 0, chat.stderr
    assert "── compacted" not in chat.stdout
    [said] = [line for line in chat.stdout.splitlines() if line.startswith("── not compacted:")]
    assert "too little to summarize" in said
    assert said.endswith("is the context (3000 tokens) the model's? ──")
    for text in ("hello", "hi", "hey", "yo"):
        assert f"(fake LLM) You said: {text}\n" in chat.stdout

    (session,) = (tmp_path / "core-sessions").glob("*.jsonl")
    replay = run_hare("replay", str(session))
    assert replay.returncode == 0, replay.stderr
    assert replay.stdout == chat.stdout

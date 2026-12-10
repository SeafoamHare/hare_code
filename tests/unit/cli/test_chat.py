"""`hare chat --local` in-process: flag errors, piped input, recording, Ctrl+C."""

import asyncio
import builtins
import io
import logging
import re
import signal
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLMReply
from hare_code.agent.messages import Message
from hare_code.agent.tools import ToolSpec
from hare_code.cli.commands import chat
from hare_code.cli.main import main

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


@pytest.fixture
def home(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """cwd is a workspace with a README; logs and sessions go under it, never to ~/.hare.

    chat configures the root logger, so its handlers and level are restored afterwards.
    """
    (clean_env / "README.md").write_text("a\nb\nc\n")
    monkeypatch.setenv("HARE_LOG_DIR", str(clean_env / "logs"))
    monkeypatch.setenv("HARE_SESSION_DIR", str(clean_env / "sessions"))
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield clean_env
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def pipe(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))  # not a tty: no prompt, `> ` lines


def untimed(text: str) -> str:
    """Tool durations vary; show them all as 0ms."""
    return re.sub(r"  \d+ms", "  0ms", text)


# ---- flag errors (exit 2, before anything is written)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["chat"], "use `hare chat --local`"),
        (["chat", "--local", "--max-steps", "0"], "--max-steps 0: must be at least 1"),
        (
            ["chat", "--local", "--workspace", "missing"],
            "--workspace: workspace is not a directory",
        ),
        (["chat", "--local", "--llm", "nim"], "--llm nim needs an API key: set NVIDIA_API_KEY"),
    ],
)
def test_bad_flags(
    home: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    assert main(argv) == 2
    assert message in capsys.readouterr().err
    assert not (home / "sessions").exists()


def test_record_and_no_record_cannot_be_combined(home: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["chat", "--local", "--record", "x.jsonl", "--no-record"])
    assert exit_info.value.code == 2


# ---- piped input


def test_piped_chat_prints_like_a_replay(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe(monkeypatch, "hello\n\n   \nHow long is README.md?\n")  # blank lines are skipped

    assert main(["chat", "--local"]) == 0

    out, err = capsys.readouterr()
    assert untimed(out) == EXPECTED
    (session,) = (home / "sessions").glob("*.jsonl")
    assert err == f"hare: recording to {session}\n"  # logs went to the file, not stderr
    assert "chat started" in (home / "logs" / "hare-chat.log").read_text()


def test_record_to_a_chosen_file(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipe(monkeypatch, "hello\n")
    assert main(["chat", "--local", "--record", "mine/s.jsonl"]) == 0
    assert (home / "mine" / "s.jsonl").read_text().count("\n") == 4  # one turn, 4 events
    assert not (home / "sessions").exists()


def test_no_record(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe(monkeypatch, "hello\n")
    assert main(["chat", "--local", "--no-record"]) == 0
    assert not (home / "sessions").exists()
    assert capsys.readouterr().err == ""


def test_empty_session_dir_turns_recording_off(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_SESSION_DIR", "")
    pipe(monkeypatch, "hello\n")
    assert main(["chat", "--local"]) == 0
    assert capsys.readouterr().err == ""


def test_workspace_flag(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = home / "other"
    other.mkdir()
    (other / "README.md").write_text("only one line\n")
    pipe(monkeypatch, "README.md\n")
    assert main(["chat", "--local", "--no-record", "--workspace", str(other)]) == 0
    assert "(fake LLM) README.md: 1 lines" in capsys.readouterr().out


def test_a_failed_turn_does_not_end_the_chat(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe(monkeypatch, "README.md\nhello\n")  # the first turn needs 2 LLM calls
    assert main(["chat", "--local", "--no-record", "--max-steps", "1"]) == 0
    out = capsys.readouterr().out
    assert "! turn failed: MaxStepsExceededError: no final answer after 1 LLM calls" in out
    assert out.endswith("> hello\n(fake LLM) You said: hello\n\n")


# ---- Ctrl+C


def test_ctrl_c_at_the_prompt_exits_130(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(_: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(builtins, "input", interrupted)
    assert main(["chat", "--local", "--no-record"]) == chat.EXIT_INTERRUPTED


def test_ctrl_c_during_a_turn_only_stops_that_turn(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class CtrlCOnFirstCall:
        """Presses Ctrl+C (a real SIGINT) while the first turn waits for its reply."""

        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            self.calls += 1
            if self.calls == 1:
                signal.raise_signal(signal.SIGINT)
                await asyncio.Event().wait()
            return await EchoLLM().complete(system=system, messages=messages, tools=tools)

    pipe(monkeypatch, "first\nsecond\n")
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (CtrlCOnFirstCall(), "fake LLM"))

    assert main(["chat", "--local", "--no-record"]) == 0
    # The first turn showed its cancel, and the second went on from a valid history: the
    # cancelled turn's text is still in it, joined with the new one (EchoLLM echoes both).
    assert capsys.readouterr().out == (
        "> first\n! cancelled\n\n> second\n(fake LLM) You said: firstsecond\n\n"
    )

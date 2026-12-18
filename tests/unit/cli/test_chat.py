"""`hare chat --local` in-process: flag errors, piped input, recording, Ctrl+C.

Chatting through hare-core is in tests/integration/test_chat_remote.py.
"""

import asyncio
import builtins
import io
import os
import re
import signal
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.events import SessionResumed, SessionStarted, TurnStarted
from hare_code.agent.llm import LLMReply, ScriptedLLM
from hare_code.agent.messages import Message, ToolUseBlock, assistant
from hare_code.agent.recorder import JsonlRecorder, read_records
from hare_code.agent.tools import ToolSpec
from hare_code.cli.approval_prompt import NO_TERMINAL
from hare_code.cli.commands import chat
from hare_code.cli.commands.chat import session_command
from hare_code.cli.main import build_parser, main
from hare_code.cli.signals import Ended
from hare_code.config import get_config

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


def pipe(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))  # not a tty: no prompt, `> ` lines


def untimed(text: str) -> str:
    """Tool durations vary; show them all as 0ms."""
    return re.sub(r"  \d+ms", "  0ms", text)


# ---- flag errors (exit 2, before anything is written)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        # Refused before connecting: hare-core picks where its session files go.
        (["chat", "--record", "x.jsonl"], "--record FILE needs --local"),
        (["chat", "--port", "0"], "the port the agent listens on, not 0"),
        (["chat", "--max-steps", "0"], "--max-steps 0: must be at least 1"),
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


# ---- resuming (--local) ----


def chat_once(monkeypatch: pytest.MonkeyPatch, text: str, *argv: str) -> int:
    pipe(monkeypatch, text)
    return main(["chat", "--local", *argv])


def test_resume_goes_on_with_the_newest_session(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert chat_once(monkeypatch, "hello\n", "--bash", "allow") == 0
    (session,) = (home / "sessions").glob("*.jsonl")
    capsys.readouterr()

    llm = ScriptedLLM([assistant("I remember")])
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (llm, "scripted LLM"))
    assert chat_once(monkeypatch, "again\n", "--resume") == 0

    out, err = capsys.readouterr()
    assert out == "> again\nI remember\n\n"  # the old turns are not printed again
    assert err == (
        f"hare: resumed local-{os.getpid()} (1 turns, workspace {home})\n"
        f"hare: recording to {session}\n"
    )
    assert [m.text for m in llm.calls[0].messages] == [
        "hello",
        "(fake LLM) You said: hello",
        "again",
    ]
    assert list((home / "sessions").glob("*.jsonl")) == [session]  # the same file
    events = [r.event for r in read_records(session)]
    resumed = events[5]
    assert isinstance(resumed, SessionResumed)
    # The recorded settings, not HARE_BASH (off): bash stays allowed.
    assert (resumed.bash, resumed.write, resumed.llm) == ("allow", "off", "echo")


def test_resume_a_chosen_file_with_new_settings(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert chat_once(monkeypatch, "hello\n", "--record", "mine.jsonl") == 0
    assert chat_once(monkeypatch, "again\n", "--resume", "mine.jsonl", "--max-steps", "3") == 0

    events = [r.event for r in read_records(home / "mine.jsonl")]
    assert [e.type for e in events if isinstance(e, SessionStarted | SessionResumed)] == [
        "session.started",
        "session.resumed",
    ]
    assert isinstance(events[5], SessionResumed) and events[5].max_steps == 3
    assert events[6] == TurnStarted(turn=2, text="again")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--resume", "none.jsonl"], "no such session file: none.jsonl"),
        (["--resume", "old.jsonl"], "recorded before sessions could be resumed"),
        (["--resume", "mine.jsonl", "--workspace", "."], "drop --workspace"),
    ],
)
def test_what_cannot_be_resumed(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    message: str,
) -> None:
    (home / "old.jsonl").write_text(
        '{"seq":1,"at":"2026-12-07T16:00:00+00:00","event":'
        '{"type":"turn.started","turn":1,"text":"hi"}}\n'
    )
    assert chat_once(monkeypatch, "hello\n", *argv) == 2
    assert message in capsys.readouterr().err


def test_a_wrong_rules_file_stops_chat_before_it_starts(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = home / "rules.toml"
    rules.write_text('allow = ["bash(git status"]\n')
    monkeypatch.setenv("HARE_RULES", str(rules))
    assert chat_once(monkeypatch, "hello\n") == 2
    err = capsys.readouterr().err
    assert f"hare: invalid config: HARE_RULES={rules}: allow[0]:" in err
    assert 'missing ")"' in err


def test_resume_skips_a_session_another_hare_process_has_open(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    older, newer = home / "sessions" / "older.jsonl", home / "sessions" / "newer.jsonl"
    assert chat_once(monkeypatch, "hello\n", "--record", str(older)) == 0
    assert chat_once(monkeypatch, "hi\n", "--record", str(newer)) == 0
    os.utime(newer, (time.time() + 5, time.time() + 5))  # newest, whatever the clock
    capsys.readouterr()

    with JsonlRecorder(newer):  # another hare process records to it
        assert chat_once(monkeypatch, "again\n", "--resume") == 0
        assert chat_once(monkeypatch, "more\n", "--resume") == 0  # older is closed again
    assert "in use" not in capsys.readouterr().err
    texts = [r.event.text for r in read_records(older) if isinstance(r.event, TurnStarted)]
    assert texts == ["hello", "again", "more"]


def test_nothing_to_resume_when_every_session_is_in_use(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    only = home / "sessions" / "only.jsonl"
    assert chat_once(monkeypatch, "hello\n", "--record", str(only)) == 0
    capsys.readouterr()

    with JsonlRecorder(only):
        assert chat_once(monkeypatch, "again\n", "--resume") == 2
    assert "every session in" in capsys.readouterr().err


def test_nothing_to_resume(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert chat_once(monkeypatch, "hello\n", "--resume") == 2
    assert "no session to resume in" in capsys.readouterr().err


@pytest.mark.parametrize("other", [["--no-record"], ["--record", "x.jsonl"]])
def test_resume_cannot_be_combined_with_recording_flags(home: Path, other: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["chat", "--local", "--resume", "s.jsonl", *other])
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
    assert (home / "mine" / "s.jsonl").read_text().count(
        "\n"
    ) == 5  # session.started, one turn of 4 events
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


def test_local_chat_starts_with_the_users_and_the_workspaces_instructions(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = home / "mine.md"
    mine.write_text("answer in Traditional Chinese\n")
    (home / "HARE.md").write_text("run tests with make verify\n")  # home is the workspace
    monkeypatch.setenv("HARE_INSTRUCTIONS", str(mine))
    llm = ScriptedLLM([assistant("done")])
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (llm, "scripted LLM"))
    pipe(monkeypatch, "hi\n")

    assert main(["chat", "--local", "--no-record"]) == 0
    system = llm.calls[0].system
    assert system.index("Traditional Chinese") < system.index("make verify")
    # What the session read is the first thing shown (memory.md 6).
    assert capsys.readouterr().out.startswith(f"memory: {mine}, HARE.md\n> hi\n")


def test_local_chat_reads_no_users_instructions_when_set_to_empty(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = ScriptedLLM([assistant("done")])
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (llm, "scripted LLM"))
    pipe(monkeypatch, "hi\n")

    assert main(["chat", "--local", "--no-record"]) == 0  # the home fixture empties it
    assert "# Instructions" not in llm.calls[0].system


def test_local_chat_keeps_a_task_list(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = ScriptedLLM(
        [
            assistant(ToolUseBlock(id="t1", name="task_create", input={"subject": "Plan"})),
            assistant("done"),
        ]
    )
    monkeypatch.setenv("HARE_TASK_DIR", str(home / "tasks"))
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (llm, "scripted LLM"))
    pipe(monkeypatch, "plan it\n")

    assert main(["chat", "--local", "--no-record"]) == 0
    (task_file,) = (home / "tasks").glob("*/1.json")
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}-{os.getpid()}", task_file.parent.name)
    assert "task_create" in [t.name for t in llm.calls[0].tools]
    assert "-> task_create subject=Plan" in capsys.readouterr().out


# ---- bash ----


def test_a_piped_chat_cannot_approve_so_it_denies(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe(monkeypatch, "$ touch made\n")
    assert main(["chat", "--local", "--bash", "ask", "--no-record"]) == 0
    out = capsys.readouterr().out
    assert "  ? bash wants to: Run the command the user typed\n    $ touch made\n" in out
    assert f"  denied (terminal): {NO_TERMINAL}\n" in out
    assert not (home / "made").exists()


def test_bash_off_offers_no_bash(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe(monkeypatch, "$ touch made\n")
    assert main(["chat", "--local", "--bash", "off", "--no-record"]) == 0
    assert "You said: $ touch made" in capsys.readouterr().out
    assert not (home / "made").exists()


def test_hare_bash_is_the_default(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_BASH", "ask")
    pipe(monkeypatch, "$ touch made\n")
    assert main(["chat", "--local", "--no-record"]) == 0
    assert "denied (terminal)" in capsys.readouterr().out


def test_hare_max_steps_is_the_default_with_local(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_MAX_STEPS", "1")
    pipe(monkeypatch, "README.md\n")  # needs 2 LLM calls
    assert main(["chat", "--local", "--no-record"]) == 0
    assert "no final answer after 1 LLM calls" in capsys.readouterr().out


def test_remote_chat_asks_hare_core_for_its_max_steps() -> None:
    args = build_parser(get_config()).parse_args(["chat"])
    assert session_command(args).max_steps is None
    args = build_parser(get_config()).parse_args(["chat", "--max-steps", "60"])
    assert session_command(args).max_steps == 60


def test_remote_chat_asks_hare_core_for_its_bash_mode() -> None:
    args = build_parser(get_config()).parse_args(["chat"])
    assert session_command(args).bash is None
    args = build_parser(get_config()).parse_args(["chat", "--bash", "allow"])
    assert session_command(args).bash == "allow"


def test_a_slash_name_asks_for_a_listed_skill_in_a_local_chat(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skills = tmp_path / "my-skills" / "release"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "---\nname: release\ndescription: cut a release\n---\n\nTag it.\n"
    )
    monkeypatch.setenv("HARE_SKILLS_DIR", str(tmp_path / "my-skills"))
    pipe(monkeypatch, "/release v1.2\n/tmp/file\n")  # only the first names a skill

    assert main(["chat", "--local"]) == 0

    out, _ = capsys.readouterr()
    assert "skills: release\n" in out
    assert "> /release v1.2\n" in out  # what was typed, not the skill's instructions
    assert "> /tmp/file\n" in out
    (session,) = (home / "sessions").glob("*.jsonl")
    started = [r.event for r in read_records(session) if isinstance(r.event, TurnStarted)]
    assert [(s.skill, s.typed) for s in started] == [("release", "v1.2"), (None, None)]
    assert "Tag it." in started[0].text and started[1].text == "/tmp/file"


# ---- interactive prompt_toolkit helpers ----


def test_loop_ending_cancels_guarded_work_and_only_counts_first_signal() -> None:
    ending = chat._LoopEnding()
    called: list[str] = []

    async def scenario() -> None:
        async def work() -> None:
            asyncio.get_running_loop().call_soon(ending._on_signal, signal.SIGTERM)
            asyncio.get_running_loop().call_soon(ending._on_signal, signal.SIGHUP)
            await asyncio.sleep(10)

        with pytest.raises(Ended) as exc:
            await ending.guard(work(), on_end=lambda: called.append("end"))
        assert exc.value.exit_code == 128 + signal.SIGTERM

    asyncio.run(scenario())
    assert ending.received == signal.SIGTERM
    assert called == ["end"]


def test_loop_ending_before_guard_closes_coroutine_and_raises() -> None:
    ending = chat._LoopEnding()
    ending._on_signal(signal.SIGHUP)

    async def never_runs() -> str:
        return "never"  # pragma: no cover

    async def scenario() -> None:
        with pytest.raises(Ended) as exc:
            await ending.guard(never_runs())
        assert exc.value.exit_code == 128 + signal.SIGHUP

    asyncio.run(scenario())


def test_quiet_terminal_swallows_oserror_once_terminal_is_gone() -> None:
    class BrokenStream(io.StringIO):
        def write(self, s: str) -> int:
            raise OSError(5, "Input/output error")

        def isatty(self) -> bool:
            return True

    term = chat._QuietTerminal(BrokenStream())
    assert term.isatty() is True
    assert term.write("hi") == 2
    assert term.isatty() is False
    term.flush()  # stays quiet once gone

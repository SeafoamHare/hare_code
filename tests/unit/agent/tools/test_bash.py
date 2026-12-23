"""bash without running anything: its input, the status line, the warnings, the allowlist,
the output trimming, and the guard's list. Running real commands is in
tests/integration/agent/test_bash.py."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.tools import ToolContext
from hare_code.agent.tools.bash import (
    BACKSTOP_TIMEOUT_S,
    BASH,
    MAX_TIMEOUT_S,
    MAY_OUTLIVE,
    BashInput,
    describe,
    status,
    warnings,
)
from hare_code.agent.tools.bash_guard import read_groups
from hare_code.agent.tools.shell import BashGuard, Finished, Output, Shell


def test_needs_approval_and_outlasts_its_own_timeout() -> None:
    assert BASH.needs_approval
    assert not BASH.read_only
    assert BASH.timeout_s == BACKSTOP_TIMEOUT_S > MAX_TIMEOUT_S


def test_input_needs_a_description() -> None:
    with pytest.raises(ValidationError, match="description"):
        BashInput.model_validate({"command": "ls"})


@pytest.mark.parametrize("timeout_s", [0, MAX_TIMEOUT_S + 1])
def test_timeout_is_bounded(timeout_s: int) -> None:
    with pytest.raises(ValidationError, match="timeout_s"):
        BashInput(command="ls", description="list", timeout_s=timeout_s)


def test_schema_has_no_refs() -> None:
    assert "$defs" not in BASH.spec().input_schema


@pytest.mark.parametrize(
    ("finished", "line"),
    [
        (Finished(0, False, ""), "exit code 0"),
        (Finished(2, False, ""), "exit code 2"),
        (Finished(-9, False, ""), "killed by SIGKILL"),
        (Finished(-15, False, ""), "killed by SIGTERM"),
        (Finished(-15, True, ""), "timed out after 120s"),
    ],
)
def test_status(finished: Finished, line: str) -> None:
    assert status(finished, 120) == line


@pytest.mark.parametrize(
    "command",
    [
        "npm run dev &",
        "sleep 10 & echo started",
        "nohup ./server",
        "setsid sleep 100",
        "tmux new -d 'top'",
        "docker run -d nginx",
        "docker compose up --detach",
        "./run; disown",
    ],
)
def test_warns_of_what_may_outlive_the_command(command: str) -> None:
    assert warnings(command) == (MAY_OUTLIVE,)


@pytest.mark.parametrize(
    "command",
    [
        "make && make test",
        "ls > out.txt 2>&1",
        "pytest &> log",
        "cat a |& tee b",
        "docker run --rm nginx",
        "echo screenshot",
    ],
)
def test_no_warning_for_ordinary_commands(command: str) -> None:
    assert warnings(command) == ()


async def test_describe_shows_the_whole_command(tmp_path: Path) -> None:
    command = "echo " + "x" * 5000 + " &"
    args = BashInput.model_validate({"command": command, "description": "print x"})
    assert await describe(args, ToolContext(tmp_path)) == Shown(command, "print x", (MAY_OUTLIVE,))


def test_environment_is_an_allowlist() -> None:
    environ = {
        "PATH": "/bin",
        "HOME": "/h",
        "LC_CTYPE": "UTF-8",
        "NVIDIA_API_KEY": "secret",
        "GITHUB_TOKEN": "secret",
        "TERM": "xterm-256color",
        "WANTED": "yes",
    }
    shell = Shell(BashGuard(), "s-1", extra_env=("WANTED",), environ=environ)
    assert shell.environment("toolu_7") == {
        "PATH": "/bin",
        "HOME": "/h",
        "LC_CTYPE": "UTF-8",
        "WANTED": "yes",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "PAGER": "cat",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "HARE_BASH_RUN": "s-1/toolu_7",
    }


def test_output_short_is_whole() -> None:
    output = Output(head=5, tail=5)
    output.feed(b"abc")
    output.feed(b"defgh", final=True)
    assert output.text() == "abcdefgh"


def test_output_long_keeps_head_and_tail() -> None:
    output = Output(head=3, tail=4)
    for chunk in (b"01", b"23456", b"789", b"abcdef"):
        output.feed(chunk)
    output.feed(b"", final=True)
    assert output.text() == "012\n[... 9 characters cut ...]\ncdef"


def test_output_decodes_across_chunks() -> None:
    output = Output()
    data = "héllo".encode()
    output.feed(data[:2])  # splits the é
    output.feed(data[2:], final=True)
    assert output.text() == "héllo"


def test_output_replaces_a_cut_off_character_at_the_end() -> None:
    output = Output()
    output.feed("é".encode()[:1])
    output.feed(b"", final=True)
    assert output.text() == "�"


def test_guard_list() -> None:
    lines = [b"+100\n", b"+200\n", b"-100\n", b"+300", b"garbage\n", b"+0\n", b"+1\n", b"-999\n"]
    assert read_groups(lines) == {200, 300}


async def test_the_subject_is_the_whole_command_as_it_runs(tmp_path: Path) -> None:
    assert BASH.subject is not None
    args = BASH.params_model.model_validate(
        {"command": "git status && make", "description": "check"}
    )
    assert await BASH.subject(args, ToolContext(tmp_path)) == Subject(
        "git status && make", "command"
    )

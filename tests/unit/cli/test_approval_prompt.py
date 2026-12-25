"""TerminalPrompt: the y / a / n question, read from a pipe standing in for the terminal."""

import asyncio
import contextlib
import io
import os
from collections.abc import Iterator
from dataclasses import replace

import pytest

from hare_code.agent.approval import ApprovalRequest
from hare_code.cli.approval_prompt import (
    AGAIN,
    MEMORY_PROMPT,
    NO_TERMINAL,
    NO_TERMINAL_MEMORY,
    NO_TERMINAL_WRITE,
    PROMPT,
    REASON_PROMPT,
    WRITE_PROMPT,
    TerminalApprover,
    TerminalPrompt,
    no_terminal,
    prompt_for,
)

REQUEST = ApprovalRequest(turn=1, call_id="t1", tool="bash", command="ls", description="d")


def test_each_tool_that_asks_has_its_own_words() -> None:
    assert [prompt_for(t) for t in ("bash", "write_file", "edit_file", "memory_write")] == [
        PROMPT,
        WRITE_PROMPT,
        WRITE_PROMPT,
        MEMORY_PROMPT,
    ]
    assert "this memory file" in MEMORY_PROMPT
    assert [no_terminal(t) for t in ("bash", "write_file", "edit_file", "memory_write")] == [
        NO_TERMINAL,
        NO_TERMINAL_WRITE,
        NO_TERMINAL_WRITE,
        NO_TERMINAL_MEMORY,
    ]
    assert "memory_write(project/**)" in NO_TERMINAL_MEMORY


def test_no_one_to_approve_a_memory_write_stops_the_model_and_keeps_global_approved() -> None:
    # Seen on a real model: told only to "allow them with a rule", it asked the user to
    # allow memory_write(global/**) (memory.md 12).
    message = NO_TERMINAL_MEMORY
    assert "every memory_write in this session is refused" in message
    assert "do not try another" in message
    assert "hare tui" in message
    assert "global/**" not in message
    assert "approved one at a time" in message


@pytest.fixture
def terminal() -> Iterator[tuple[int, int]]:
    read_fd, write_fd = os.pipe()
    yield read_fd, write_fd
    for fd in (read_fd, write_fd):
        with contextlib.suppress(OSError):  # a test may have closed it already
            os.close(fd)


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        ("y\n", ("allow", None)),
        ("A\n", ("allow_session", None)),
        ("n\n\n", ("deny", "the user denied it")),
        ("n\nuse uv\n", ("deny", "the user denied it: use uv")),
    ],
)
async def test_answers(terminal: tuple[int, int], typed: str, answer: tuple[str, object]) -> None:
    read_fd, write_fd = terminal
    os.write(write_fd, typed.encode())
    out = io.StringIO()
    assert await TerminalPrompt(out, read_fd).ask() == answer
    assert out.getvalue().startswith(PROMPT)


async def test_anything_else_is_asked_again(terminal: tuple[int, int]) -> None:
    read_fd, write_fd = terminal
    os.write(write_fd, b"maybe\ny\n")
    out = io.StringIO()
    assert await TerminalPrompt(out, read_fd).ask() == ("allow", None)
    assert out.getvalue() == f"{PROMPT}{AGAIN}\n{PROMPT}"


async def test_end_of_input_is_no(terminal: tuple[int, int]) -> None:
    read_fd, write_fd = terminal
    os.write(write_fd, b"n\n")
    os.close(write_fd)
    out = io.StringIO()
    assert await TerminalPrompt(out, read_fd).ask() == ("deny", "the user denied it")
    assert out.getvalue() == PROMPT + REASON_PROMPT


async def test_a_withdrawn_question_ends_its_line_and_takes_no_input(
    terminal: tuple[int, int],
) -> None:
    read_fd, write_fd = terminal
    out = io.StringIO()
    asking = asyncio.create_task(TerminalPrompt(out, read_fd).ask())
    await asyncio.sleep(0.05)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert out.getvalue() == PROMPT + "\n"

    await asyncio.sleep(0.15)  # the reading thread has seen it is no longer wanted
    os.write(write_fd, b"next line\n")
    assert os.read(read_fd, 100) == b"next line\n"  # still there for whoever reads next


async def test_without_a_terminal_every_command_is_denied() -> None:
    approver = TerminalApprover(TerminalPrompt(io.StringIO(), 0), interactive=False)
    approval = await approver(REQUEST)
    assert (approval.decision, approval.by, approval.reason) == ("deny", "terminal", NO_TERMINAL)


async def test_without_a_terminal_a_write_is_denied_naming_its_flag() -> None:
    approver = TerminalApprover(TerminalPrompt(io.StringIO(), 0), interactive=False)
    approval = await approver(replace(REQUEST, tool="write_file"))
    assert approval.reason == NO_TERMINAL_WRITE
    assert "--write allow" in NO_TERMINAL_WRITE


async def test_a_write_says_what_a_covers(terminal: tuple[int, int]) -> None:
    read_fd, write_fd = terminal
    os.write(write_fd, b"a\n")
    out = io.StringIO()
    assert await TerminalPrompt(out, read_fd).ask("write_file") == ("allow_session", None)
    assert out.getvalue() == WRITE_PROMPT
    assert "writes to this file for the session" in WRITE_PROMPT


async def test_a_subagent_s_call_says_whose_it_is(terminal: tuple[int, int]) -> None:
    read_fd, write_fd = terminal
    os.write(write_fd, b"y\n")
    out = io.StringIO()
    approver = TerminalApprover(TerminalPrompt(out, read_fd), interactive=True)
    approval = await approver(replace(REQUEST, agent="1.2"))
    assert approval.decision == "allow"
    assert out.getvalue() == f"  [1.2] {PROMPT.lstrip()}"  # its role is not known here


async def test_two_agents_asking_at_once_are_asked_one_after_the_other(
    terminal: tuple[int, int],
) -> None:
    """A background subagent may ask while its parent does: both must not read one line."""
    read_fd, write_fd = terminal
    out = io.StringIO()
    approver = TerminalApprover(TerminalPrompt(out, read_fd), interactive=True)
    first = asyncio.create_task(approver(REQUEST))
    second = asyncio.create_task(approver(replace(REQUEST, agent="1")))
    await asyncio.sleep(0.05)
    assert out.getvalue() == PROMPT  # only the first is on screen

    os.write(write_fd, b"y\n")
    assert (await first).decision == "allow"
    os.write(write_fd, b"n\n\n")
    assert (await second).decision == "deny"
    assert out.getvalue().startswith(PROMPT + f"  [1] {PROMPT.lstrip()}")

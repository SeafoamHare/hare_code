"""Asking the person at the terminal to approve a command, while a turn runs.

    prompt = TerminalPrompt(sys.stderr)
    decision, reason = await prompt.ask()               # y / a / n, then a reason for n

The renderer has already shown what is asked (approval.requested: the command, what it is
for, any warning); this only reads the answer:

      allow? [y] once  [a] this command for the session  [n] no > n
      why not? (the model reads this; Enter to skip) > use uv instead

For write_file and edit_file, [a] says what it covers there: writes to this file for the
session, with either; for memory_write, writes to this memory file. A subagent's call says
whose it is, with the label the renderer marks its lines with (TerminalRenderer.label):

      [1.2 reviewer] allow? [y] once  [a] this command for the session  [n] no >

`hare chat --local` uses TerminalApprover, an Approver (agent/approval.py) built on it;
`hare chat` through hare-core sends the answer with tool.approve instead (cli/remote.py).

The line is read in a thread that checks every POLL_S whether it is still wanted, never
with input(): a turn cancelled (Ctrl+C), or an answer from another client, must be able
to stop the question without leaving a thread that takes the next line typed.
"""

import asyncio
import contextlib
import os
import select
import sys
import threading
from collections.abc import Callable
from typing import TextIO

from hare_code.agent.approval import Approval, ApprovalRequest, Decision, denied
from hare_code.cli.render import mode_flag

POLL_S = 0.1
PROMPT = "  allow? [y] once  [a] this command for the session  [n] no > "
WRITE_PROMPT = "  allow? [y] once  [a] writes to this file for the session  [n] no > "
MEMORY_PROMPT = "  allow? [y] once  [a] writes to this memory file for the session  [n] no > "
REASON_PROMPT = "  why not? (the model reads this; Enter to skip) > "
AGAIN = "  answer y, a or n"
NO_TERMINAL = (
    "no one can approve commands: hare chat reads from a pipe, not a terminal. Start it "
    "with --bash allow to run commands without asking"
)
NO_TERMINAL_WRITE = (
    "no one can approve writes: hare chat reads from a pipe, not a terminal. Start it "
    "with --write allow to write files without asking"
)

# The model reads this too, and passes it on to the user: it must not make one more try
# or ask the user to open up global/, whose notes reach every project (memory.md 12).
NO_TERMINAL_MEMORY = (
    "no one can approve memory writes: hare chat reads from a pipe, not a terminal, so "
    "every memory_write in this session is refused; do not try another. Tell the user what "
    "you wanted to note instead. To approve memory writes, run hare chat in a terminal or "
    'use hare tui. A rule in HARE_RULES can allow project notes (allow = ["memory_write('
    'project/**)"]); global notes reach every project, so they are approved one at a time'
)


def no_terminal(tool: str) -> str:
    """Why a call is denied when nobody can answer: names what would allow `tool`."""
    if tool == "memory_write":
        return NO_TERMINAL_MEMORY  # it has no mode of its own: only a rule allows it
    return NO_TERMINAL_WRITE if mode_flag(tool) == "--write" else NO_TERMINAL


def prompt_for(tool: str, label: str | None = None) -> str:
    """The y / a / n question, saying what [a] covers for `tool`, and which subagent asks:
    its label, `[1.2 reviewer]` (None: the session's own agent)."""
    if tool == "memory_write":
        prompt = MEMORY_PROMPT
    else:
        prompt = WRITE_PROMPT if mode_flag(tool) == "--write" else PROMPT
    return prompt if label is None else f"  {label} {prompt.lstrip()}"


def plain_label(path: str) -> str:
    """`[1.2]`: a subagent's label where its role is not known."""
    return f"[{path}]"


ANSWERS: dict[str, Decision] = {
    "y": "allow",
    "yes": "allow",
    "a": "allow_session",
    "always": "allow_session",
    "n": "deny",
    "no": "deny",
}


class _Stopped(Exception):
    """The question was withdrawn before a line came."""


class TerminalPrompt:
    def __init__(self, out: TextIO, stdin_fd: int | None = None) -> None:
        """stdin_fd: where answers come from; None: sys.stdin's, looked up when asking."""
        self._out = out
        self._fd = stdin_fd
        self._open = False  # a prompt is on screen, waiting for its line

    async def ask(
        self, tool: str = "bash", label: str | None = None
    ) -> tuple[Decision, str | None]:
        """The person's decision about a call of `tool` by the subagent `label` names (None:
        the session's own agent), and for deny what the model is told (None: nothing).

        End of input counts as no. Cancelling it ends the prompt's line first.
        """
        while True:
            try:
                answer = (await self.read_line(prompt_for(tool, label))).strip().lower()
            except EOFError:
                return "deny", None
            decision = ANSWERS.get(answer)
            if decision is None:
                self._write(f"{AGAIN}\n")
                continue
            if decision != "deny":
                return decision, None
            try:
                words = await self.read_line(REASON_PROMPT)
            except EOFError:
                words = ""
            return "deny", denied(words)

    async def read_line(self, prompt: str) -> str:
        """One line from the terminal, without its newline. EOFError at end of input."""
        self._write(prompt)
        self._open = True
        stop = threading.Event()
        fd = sys.stdin.fileno() if self._fd is None else self._fd
        try:
            return await asyncio.to_thread(_read_line, fd, stop)
        except asyncio.CancelledError:
            self.break_line()
            raise
        finally:
            stop.set()
            self._open = False

    def break_line(self) -> None:
        """End the prompt's line if one is waiting, so what is printed next starts afresh."""
        if self._open:
            self._open = False
            self._write("\n")

    def _write(self, text: str) -> None:
        with contextlib.suppress(OSError):  # the terminal may be gone
            self._out.write(text)
            self._out.flush()


class TerminalApprover:
    """The Approver of `hare chat --local` in ask mode.

    Without a terminal nobody can answer, so every command is denied, saying how to allow
    them instead.

    One question at a time: a subagent in the background may ask while another agent
    does, and both would read the same line. The second waits for the first answer.
    """

    def __init__(
        self,
        prompt: TerminalPrompt,
        *,
        interactive: bool,
        label: Callable[[str], str] = plain_label,
    ) -> None:
        """label: a subagent's label from its path, as the renderer shows its lines."""
        self._prompt = prompt
        self._interactive = interactive
        self._label = label
        self._one_at_a_time = asyncio.Lock()

    async def __call__(self, request: ApprovalRequest) -> Approval:
        if not self._interactive:
            return Approval("deny", by="terminal", reason=no_terminal(request.tool))
        async with self._one_at_a_time:
            label = None if request.agent is None else self._label(request.agent)
            decision, reason = await self._prompt.ask(request.tool, label)
        return Approval(decision, by="terminal", reason=reason)


def _read_line(fd: int, stop: threading.Event) -> str:
    """Read up to a newline, one byte at a time so nothing after it is taken."""
    data = bytearray()
    while not stop.is_set():
        ready, _, _ = select.select([fd], [], [], POLL_S)
        if not ready:
            continue
        byte = os.read(fd, 1)
        if not byte:
            if data:
                return data.decode(errors="replace")
            raise EOFError
        if byte == b"\n":
            return data.decode(errors="replace")
        data += byte
    raise _Stopped

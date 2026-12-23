"""bash: run one shell command in the workspace, after a person approves it.

    exit code 1
    ....F..
    FAILED tests/unit/test_x.py::test_y - assert 1 == 2

The first line says how it ended: `exit code N`, `killed by SIGKILL`, or `timed out after
120s`. Then stdout and stderr, together and in order; past HEAD_CHARS + TAIL_CHARS the
middle is cut and says how much. Anything but exit code 0 is an error result, so the same
failing command three times ends the turn (agent/loop.py). The duration is left out on
purpose: in tool.finished it is, and here it would make every failure look new.

Running it (process group, timeouts, the guard, the environment) is shell.py's job; this
module is the tool around it. docs/design/bash.md has the reasons.
"""

import logging
import re
import signal
import time

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.tools.base import (
    CURRENT_CALL_ID,
    CannotStart,
    Effect,
    Tool,
    ToolContext,
    ToolError,
)
from hare_code.agent.tools.shell import HEAD_CHARS, TAIL_CHARS, Finished, GuardError, run

log = logging.getLogger(__name__)

MAX_COMMAND_CHARS = 10_000
MAX_DESCRIPTION_CHARS = 200
DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600
# The tool's own timeout: only reached if stopping the command itself hangs.
BACKSTOP_TIMEOUT_S = MAX_TIMEOUT_S + 30

MAY_OUTLIVE = "this command may leave processes running after it ends"
# Ways a command can start something that leaves its process group, or runs on after it:
# hare cannot stop those (docs/design/bash.md 3.4). A hint for the person, not a guarantee.
_OUTLIVING = re.compile(
    r"\b(?:setsid|nohup|disown|daemon(?:ize)?|tmux|screen)\b"
    r"|\bdocker\s+(?:run|compose\s+up)\b[^\n;&|]*\s(?:-d|--detach)\b"
    r"|(?<![&>|<])&(?![&>])"  # a lone &, not && or a redirection
)


class BashInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        min_length=1,
        max_length=MAX_COMMAND_CHARS,
        description="The command, run with `bash -c` in the workspace root",
    )
    description: str = Field(
        min_length=1,
        max_length=MAX_DESCRIPTION_CHARS,
        description="What the command does and why, in a few words. Shown to the user, "
        "who may have to approve it",
    )
    timeout_s: int = Field(
        DEFAULT_TIMEOUT_S,
        ge=1,
        le=MAX_TIMEOUT_S,
        description="Stop the command after this many seconds",
    )


async def bash(args: BashInput, ctx: ToolContext) -> str:
    shell = ctx.shell
    if shell is None:
        raise ToolError("bash is not available in this session")
    call_id = CURRENT_CALL_ID.get()
    started = time.monotonic()
    outcome = "cancelled"
    try:
        finished = await run(
            args.command,
            cwd=ctx.workspace,
            env=shell.environment(call_id),
            timeout_s=args.timeout_s,
            guard=shell.guard,
        )
        outcome = status(finished, args.timeout_s)
    except GuardError as exc:
        outcome = "not run"
        raise CannotStart(str(exc)) from None
    except OSError as exc:
        outcome = "not run"
        raise CannotStart(f"cannot start bash: {exc.strerror or exc}") from None
    finally:
        log.info(
            "bash run",
            extra={
                "session": shell.label,
                "id": call_id,
                "command": args.command,
                "outcome": outcome,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "warnings": warnings(args.command),
            },
        )
    content = f"{outcome}\n{finished.output or '(no output)'}"
    if finished.timed_out or finished.returncode != 0:
        raise ToolError(content)
    return content


def status(finished: Finished, timeout_s: float) -> str:
    """The first line of the result: how the command ended."""
    if finished.timed_out:
        return f"timed out after {timeout_s:g}s"
    code = finished.returncode
    if code is None:  # not reaped yet; cannot happen after process.wait()
        return "ended"
    if code < 0:
        try:
            return f"killed by {signal.Signals(-code).name}"
        except ValueError:
            return f"killed by signal {-code}"
    return f"exit code {code}"


def warnings(command: str) -> tuple[str, ...]:
    return (MAY_OUTLIVE,) if _OUTLIVING.search(command) else ()


async def describe(args: BashInput, _: ToolContext) -> Shown:
    return Shown(args.command, args.description, warnings(args.command))


async def subject(args: BashInput, _: ToolContext) -> Subject:
    return Subject(args.command, "command")


BASH = Tool(
    name="bash",
    description=(
        "Run a shell command with bash in the workspace and get its exit code and output "
        "(stdout and stderr together). Each call starts a new shell in the workspace root: "
        "cd, export and shell variables do not carry over, so join steps with && in one "
        "command. There is no stdin; interactive commands get end of input at once. "
        "Processes the command starts in the background are stopped when it ends. Output "
        f"longer than {HEAD_CHARS + TAIL_CHARS} characters keeps its start and its end. "
        "The user may have to approve each command first: if they deny one, do not retry "
        "it in another form; ask them, or do something else."
    ),
    params_model=BashInput,
    func=bash,
    effect=Effect.SYSTEM,
    timeout_s=BACKSTOP_TIMEOUT_S,
    describe=describe,
    subject=subject,
    runs_in="sandbox",
    input_only=True,
)

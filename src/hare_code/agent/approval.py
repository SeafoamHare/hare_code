"""Approval: asking a person before a tool that changes things runs (docs/design/bash.md 4).

ToolRegistry asks; whoever builds the session decides who answers, by putting an Approver
in the ToolContext. agent/ never knows whether that is a terminal prompt (`hare chat
--local`) or a client of hare-core answering tool.approve:

    async def approver(request: ApprovalRequest) -> Approval:
        ...                                   # show request.command, wait for a person
        return Approval("allow", by="terminal")

    context = ToolContext(workspace, approver=approver)

Decisions:

- allow          run it this once
- allow_session  run it, and the same command again in this session without asking
- deny           do not run it; `reason` goes to the model (without one: "the user denied it")

`by` says who decided: "terminal", a connection ("c3"), "timeout", "mode" (the session
allows the tool), "session" (allowed earlier with allow_session), "rule" (an allow rule,
agent/policy.py), "error". It is recorded in approval.resolved, so a session file shows
how every command was approved.

A subagent asks the same person, through tagged(): its requests name it by `agent`, so
two agents' calls with the same id are never taken for one (docs/design/subagents.md 8).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Final, Literal, get_args

type Decision = Literal["allow", "allow_session", "deny"]
DECISIONS: Final[tuple[str, ...]] = get_args(Decision.__value__)

DENIED = "the user denied it"


@dataclass(frozen=True, slots=True)
class Shown:
    """What a tool asks approval for, in words a person can judge (Tool.describe).

    command: shown in full, never shortened: it is what the person approves. ToolRegistry
      also remembers it for allow_session, so it names what "the same again" means: the
      whole command for bash, the path for write_file and edit_file (docs/design/files.md
      5.2).
    warnings: things to look out for, such as processes that may outlive the command.
    diff: the change a write makes, as a unified diff, shown whole under the command.
    base: what the tool saw when it described the call (write_file and edit_file: the
      file's SHA-256), for the tool to check nothing changed while the person was
      deciding. Not shown.
    """

    command: str
    description: str
    warnings: tuple[str, ...] = ()
    diff: str | None = None
    base: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """agent: the subagent that asks, by its path; None for the session's own agent.
    call_id is unique only within one agent: (agent, call_id) names the call."""

    turn: int
    call_id: str
    tool: str
    command: str
    description: str
    warnings: tuple[str, ...] = ()
    diff: str | None = None
    agent: str | None = None


@dataclass(frozen=True, slots=True)
class Approval:
    decision: Decision
    by: str
    reason: str | None = None  # for deny: what the model is told; for by="rule": the rule


type Approver = Callable[[ApprovalRequest], Awaitable[Approval]]


def tagged(approver: Approver, path: str) -> Approver:
    """The approver of subagent `path`: `approver`, told which agent asks. A request that
    already names one comes from a subagent of it, and passes as it is."""

    async def ask(request: ApprovalRequest) -> Approval:
        if request.agent is None:
            request = replace(request, agent=path)
        return await approver(request)

    return ask


async def allow_all(_: ApprovalRequest) -> Approval:
    """The approver of a session whose mode is `allow`: nobody is asked."""
    return Approval("allow", by="mode")


def denied(words: str | None) -> str:
    """The reason for a person's deny: their words, when they gave any."""
    words = (words or "").strip()
    return f"{DENIED}: {words}" if words else DENIED

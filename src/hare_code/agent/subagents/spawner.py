"""Spawner: where an agent starts its subagents, each a new run_turn on an empty history.

    root = Spawner(llm=llm, tools=tools, context=context, events=bus, system_tail=memory)
    context = replace(context, subagents=root)       # the agent tool finds it here
    text = await root.run("reviewer", "Review the diff", "Review the change to loop.py")

A subagent is a function call: `prompt` is all it gets, its last text all it gives back.
What it read and did stays in its own history, thrown away when it ends; its events go
on to this spawner's sink with its path as their `agent` (events.TaggedSink).

Its tools are those of this agent's that its role allows (roles.Role.allowed_tools), so
a subagent never has a tool its parent lacks; at MAX_DEPTH it has none of SPAWN_TOOLS
either, so a grandchild cannot start anything. Its context is this agent's, with no task
list, with a spawner of its own when it may start subagents, and with this agent's
approver told which subagent asks (approval.tagged). The Policy is the same object, so a
call allowed for the rest of the session is allowed in every agent of it.

Not imported by agent/subagents/__init__.py: this module imports the loop, which imports
the tools, which import the roles through that package.

Design: docs/design/subagents.md 5.
"""

import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from hare_code.agent.approval import tagged
from hare_code.agent.compact import Compactor
from hare_code.agent.events import (
    AGENT_PATH,
    EventSink,
    SubagentFinished,
    SubagentStarted,
    TaggedSink,
)
from hare_code.agent.llm import LLM
from hare_code.agent.loop import MaxStepsExceededError, RepeatedToolFailureError, run_turn
from hare_code.agent.messages import Message
from hare_code.agent.subagents.roles import ROLES, SPAWN_TOOLS, Role, RoleName, system_prompt
from hare_code.agent.tools import Tool, ToolContext, ToolError, ToolRegistry
from hare_code.agent.tools.base import CURRENT_CALL_ID, CURRENT_TURN

MAX_DEPTH = 2
"""The deepest a subagent may be: 0 the root, 1 its subagents, 2 theirs."""

CUT_OFF_NOTE = "[the subagent's answer was cut off by the output limit]"

# Tools whose effects stay when a subagent stops midway.
_LEAVES_CHANGES = frozenset({"write_file", "bash"})
CHECK_CHANGES = "It may have changed files or run commands: check before you start another."


def _no_compactor() -> Compactor | None:
    return None


class Spawner:
    """One agent's: it numbers the subagents that agent starts and builds each of them.

    llm: the session's; a subagent calls the same one.
    tools: the tools this agent has, the most a subagent of it may get.
    context: this agent's ToolContext. Its `subagents` is ignored: each subagent gets its
    own spawner, or none.
    events: where this agent's events go: the session's bus for the root, its TaggedSink
    for a subagent.
    system_tail: what ends every subagent's system prompt, the root's project
    instructions and memory index (Memory.render()).
    compactor: makes each subagent its own Compactor, which keeps state of its own; by
    default none, and its history only grows.
    path: this agent's; None for the root.
    """

    def __init__(
        self,
        *,
        llm: LLM,
        tools: Sequence[Tool[Any]],
        context: ToolContext,
        events: EventSink,
        system_tail: str = "",
        compactor: Callable[[], Compactor | None] = _no_compactor,
        path: str | None = None,
    ) -> None:
        if path is not None and depth_of(path) > MAX_DEPTH:
            raise ValueError(f"subagent {path} would be deeper than {MAX_DEPTH}")
        self._llm = llm
        self._tools = tuple(tools)
        self._context = replace(context, subagents=None)
        self._events = events
        self._system_tail = system_tail
        self._compactor = compactor
        self._path = path
        self._started = 0

    @property
    def path(self) -> str | None:
        return self._path

    @property
    def depth(self) -> int:
        return 0 if self._path is None else depth_of(self._path)

    def tools_for(self, role: Role) -> tuple[Tool[Any], ...]:
        """What a subagent of `role` gets: this agent's tools its role allows, in this
        agent's order, without SPAWN_TOOLS when it would be at MAX_DEPTH."""
        allowed = role.allowed_tools
        if self.depth + 1 >= MAX_DEPTH:
            allowed -= SPAWN_TOOLS
        return tuple(tool for tool in self._tools if tool.name in allowed)

    async def run(self, role_name: RoleName, description: str, prompt: str) -> str:
        """Start a subagent and wait for it; its last text, which the agent tool returns.

        Raises ToolError, which the agent tool's caller gets as its error result, when this
        agent is at MAX_DEPTH or the subagent ends without an answer
        (docs/design/subagents.md 4.4). A cancel cancels the subagent too.
        """
        if self.depth >= MAX_DEPTH:
            raise ToolError(f"a subagent {MAX_DEPTH} levels down cannot start another")
        role = ROLES[role_name]
        self._started += 1
        path = str(self._started) if self._path is None else f"{self._path}.{self._started}"
        tools = self.tools_for(role)
        sink = TaggedSink(self._events, path)
        approver = self._context.approver
        context = replace(
            self._context,
            tasks=None,
            approver=None if approver is None else tagged(approver, path),
        )
        if any(tool.name in SPAWN_TOOLS for tool in tools):
            child = Spawner(
                llm=self._llm,
                tools=tools,
                context=context,
                events=sink,
                system_tail=self._system_tail,
                compactor=self._compactor,
                path=path,
            )
            context = replace(context, subagents=child)
        turn = CURRENT_TURN.get()
        self._events.emit(
            SubagentStarted(
                turn=turn,
                agent=self._path,
                id=path,
                call_id=CURRENT_CALL_ID.get(),
                role=role.name,
                description=description,
                prompt=prompt,
                background=False,
                tools=tuple(tool.name for tool in tools),
            )
        )

        def finished(**outcome: Any) -> None:
            self._events.emit(
                SubagentFinished(
                    turn=turn,
                    agent=self._path,
                    id=path,
                    steps=sink.steps,
                    usage=sink.usage,
                    **outcome,
                )
            )

        history: list[Message] = []
        try:
            reply = await run_turn(
                history,
                prompt,
                turn=1,
                llm=self._llm,
                tools=ToolRegistry(tools, context),
                system=system_prompt(role, self._system_tail),
                max_steps=role.max_steps,
                events=sink,
                compactor=self._compactor(),
            )
        except asyncio.CancelledError:
            finished(outcome="cancelled")
            raise
        except Exception as exc:
            error = _failure(role, tools, exc)
            finished(outcome="failed", error=error)
            raise ToolError(error) from exc
        text = reply.text
        if not text.strip():
            error = f"the {role.name} finished without an answer."
            finished(outcome="failed", error=error)
            raise ToolError(error)
        if sink.last_stop_reason == "max_tokens":
            text = f"{text}\n\n{CUT_OFF_NOTE}"
        finished(outcome="finished", result=text)
        return text


def depth_of(path: str) -> int:
    """1 for "1", 2 for "1.2": how many agents down from the root."""
    if not re.fullmatch(AGENT_PATH, path):
        raise ValueError(f"not a subagent's path: {path!r}")
    return path.count(".") + 1


def _failure(role: Role, tools: Sequence[Tool[Any]], exc: Exception) -> str:
    """What the agent that started a failed subagent is told: with the tools it had, it
    may have left changes behind."""
    match exc:
        case MaxStepsExceededError():
            said = f"the {role.name} stopped after {role.max_steps} steps without an answer."
            if any(tool.name in _LEAVES_CHANGES for tool in tools):
                said += f" {CHECK_CHANGES}"
            return said
        case RepeatedToolFailureError():
            return f"the {role.name} stopped: {exc}"
        case _:
            return f"the {role.name} failed: {type(exc).__name__}: {exc}"

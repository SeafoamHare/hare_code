"""Spawner: where an agent starts its subagents, each a new run_turn on an empty history.

    root = Spawner(llm=llm, tools=tools, context=context, events=bus, system_tail=memory)
    context = replace(context, subagents=root)       # the agent tool finds it here
    text = await root.run("reviewer", "Review the diff", "Review the change to loop.py")
    path = root.start("planner", "Plan the tests", "...")  # in the background: "2"
    text = await root.result(path, wait=True)
    await root.aclose()                              # cancels any still running

A subagent is a function call: `prompt` is all it gets, its last text all it gives back.
What it read and did stays in its own history, thrown away when it ends; its events go
on to this spawner's sink with its path as their `agent` (events.TaggedSink).

Its tools are those of this agent's that its role allows (roles.Role.allowed_tools), so
a subagent never has a tool its parent lacks; at MAX_DEPTH it has none of SPAWN_TOOLS
either, so a grandchild cannot start anything. Its context is this agent's, with no task
list, with a spawner of its own when it may start subagents, and with this agent's
approver told which subagent asks (approval.tagged). The Policy is the same object, so a
call allowed for the rest of the session is allowed in every agent of it.

A subagent in the background runs in its own task while its parent goes on; whoever
started it gets its answer with result(), any time while the session lasts. Only roles
that change nothing may (roles.Role.background), at most max_background at once. When a
subagent ends, foreground or not, its own background subagents are cancelled first: nobody
is left to ask for their answers. aclose does the same for the root, when the session ends.

Every subagent ends with one subagent.finished, which is also what result() answers from:
a session resumed after a crash passes its earlier subagents' (outcome lost for those the
crash cut off, resume.closing_events) as `earlier`.

Not imported by agent/subagents/__init__.py: this module imports the loop, which imports
the tools, which import the roles through that package.

Design: docs/design/subagents.md 5, 6.
"""

import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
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

MAX_BACKGROUND = 4
"""The most background subagents one agent may have running at once."""

CUT_OFF_NOTE = "[the subagent's answer was cut off by the output limit]"

# Tools whose effects stay when a subagent stops midway.
_LEAVES_CHANGES = frozenset({"write_file", "edit_file", "bash"})
CHECK_CHANGES = "It may have changed files or run commands: check before you start another."


def _no_compactor() -> Compactor | None:
    return None


class Spawner:
    """One agent's: it numbers the subagents that agent starts, builds and runs each of them,
    and keeps how each ended.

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
    max_background: the most background subagents running at once.
    earlier: the subagent.finished of the subagents this agent started before the session
    was resumed; numbering goes on after them, and result() still answers for them.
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
        max_background: int = MAX_BACKGROUND,
        earlier: Sequence[SubagentFinished] = (),
    ) -> None:
        if path is not None and depth_of(path) > MAX_DEPTH:
            raise ValueError(f"subagent {path} would be deeper than {MAX_DEPTH}")
        if max_background < 0:
            raise ValueError("max_background cannot be negative")
        for event in earlier:
            if event.agent != path:
                raise ValueError(f"subagent {event.id} was not started by agent {path}")
        self._llm = llm
        self._tools = tuple(tools)
        self._context = replace(context, subagents=None)
        self._events = events
        self._system_tail = system_tail
        self._compactor = compactor
        self._path = path
        self._max_background = max_background
        # How each subagent ended, by path; and the background ones not ended yet.
        self._ended: dict[str, SubagentFinished] = {event.id: event for event in earlier}
        self._running: dict[str, _Background] = {}
        self._started = max((_number(event.id) for event in earlier), default=0)
        self._closed = False

    @property
    def path(self) -> str | None:
        return self._path

    @property
    def depth(self) -> int:
        return 0 if self._path is None else depth_of(self._path)

    @property
    def running(self) -> tuple[str, ...]:
        """The background subagents that have not ended yet, oldest first."""
        return tuple(path for path in self._running if path not in self._ended)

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
        child = self._prepare(ROLES[role_name], description, prompt, background=False)
        return await self._execute(child, prompt)

    def start(self, role_name: RoleName, description: str, prompt: str) -> str:
        """Start a subagent in the background and return its path at once.

        Raises ToolError when its role may not run in the background, or max_background
        are running already. It goes on when the turn that started it ends, or is
        cancelled; only aclose, or the end of the subagent that started it, cancels it.
        """
        role = ROLES[role_name]
        if not role.background:
            raise ToolError(
                f"the {role.name} cannot run in the background; run it in the foreground."
            )
        if self._max_background == 0:
            raise ToolError(
                f"this session cannot keep subagents running in the background; run the "
                f"{role.name} in the foreground."
            )
        running = self.running
        if len(running) >= self._max_background:
            many = (
                f"{len(running)} background agents are"
                if len(running) > 1
                else ("1 background agent is")
            )
            raise ToolError(
                f"{many} already running ({', '.join(running)}); "
                "wait for one with agent_result first."
            )
        loop = asyncio.get_running_loop()  # before subagent.started: it must get an end
        child = self._prepare(role, description, prompt, background=True)
        task = loop.create_task(self._execute(child, prompt), name=f"subagent {child.path}")
        self._running[child.path] = _Background(task, child)
        task.add_done_callback(partial(self._background_done, child))
        return child.path

    async def result(self, path: str, *, wait: bool) -> str:
        """The answer of a subagent this agent started, as the agent tool would have
        returned it; ToolError when it did not answer, or there is no such subagent.

        wait: until it ends; False answers at once that it still runs. Cancelling the
        wait does not cancel the subagent.
        """
        background = self._running.get(path)
        if background is not None and path not in self._ended:
            if not wait:
                child = background.child
                return (
                    f"agent {path} ({child.role.name}) is still running, "
                    f"{child.sink.steps} steps so far."
                )
            await asyncio.wait({background.task})  # cancelled: only the wait ends
        ended = self._ended.get(path)
        if ended is None:
            started = ", ".join(self._ended | dict.fromkeys(self._running))
            raise ToolError(
                f"you started no agent {path}; "
                + (f"you started: {started}." if started else "you have started none.")
            )
        return _answer(ended)

    async def aclose(self) -> None:
        """Cancel the background subagents still running, and wait until each has ended:
        its subagent.finished is emitted before this returns. Nothing starts after it.
        Idempotent."""
        self._closed = True
        tasks = {background.task for background in self._running.values()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    def _prepare(self, role: Role, description: str, prompt: str, *, background: bool) -> "_Child":
        """Number and build a subagent of `role`, and emit its subagent.started."""
        if self._closed:
            raise ToolError("this agent has ended: it cannot start subagents")
        if self.depth >= MAX_DEPTH:
            raise ToolError(f"a subagent {MAX_DEPTH} levels down cannot start another")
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
        spawner = None
        if any(tool.name in SPAWN_TOOLS for tool in tools):
            spawner = Spawner(
                llm=self._llm,
                tools=tools,
                context=context,
                events=sink,
                system_tail=self._system_tail,
                compactor=self._compactor,
                path=path,
                max_background=self._max_background,
            )
            context = replace(context, subagents=spawner)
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
                background=background,
                tools=tuple(tool.name for tool in tools),
            )
        )
        return _Child(role, path, turn, tools, context, sink, spawner)

    async def _execute(self, child: "_Child", prompt: str) -> str:
        """Run a prepared subagent to its end; as run() answers, and ends it once."""
        role = child.role
        history: list[Message] = []
        try:
            reply = await run_turn(
                history,
                prompt,
                turn=1,
                llm=self._llm,
                tools=ToolRegistry(child.tools, child.context),
                system=system_prompt(role, self._system_tail),
                max_steps=role.max_steps,
                events=child.sink,
                compactor=self._compactor(),
            )
        except asyncio.CancelledError:
            await self._end(child, outcome="cancelled")
            raise
        except Exception as exc:
            error = _failure(role, child.tools, exc)
            await self._end(child, outcome="failed", error=error)
            raise ToolError(error) from exc
        text = reply.text
        if not text.strip():
            error = f"the {role.name} finished without an answer."
            await self._end(child, outcome="failed", error=error)
            raise ToolError(error)
        if child.sink.last_stop_reason == "max_tokens":
            text = f"{text}\n\n{CUT_OFF_NOTE}"
        await self._end(child, outcome="finished", result=text)
        return text

    async def _end(self, child: "_Child", **outcome: Any) -> None:
        """Cancel the subagent's own background subagents, then emit its subagent.finished."""
        if child.spawner is not None:
            await child.spawner.aclose()
        self._finished(child, **outcome)

    def _finished(self, child: "_Child", **outcome: Any) -> None:
        event = SubagentFinished(
            turn=child.turn,
            agent=self._path,
            id=child.path,
            steps=child.sink.steps,
            usage=child.sink.usage,
            **outcome,
        )
        self._ended[child.path] = event
        self._events.emit(event)

    def _background_done(self, child: "_Child", task: "asyncio.Task[str]") -> None:
        if child.path not in self._ended:
            # Cancelled before it ever ran: no subagent of its own to end, no turn either.
            self._finished(child, outcome="cancelled")
        if not task.cancelled():
            task.exception()  # retrieved: result() answers from its subagent.finished


@dataclass(frozen=True)
class _Child:
    """A subagent built by _prepare, for _execute to run."""

    role: Role
    path: str
    turn: int  # of the agent that started it, as its subagent.* events carry it
    tools: tuple[Tool[Any], ...]
    context: ToolContext
    sink: TaggedSink
    spawner: Spawner | None  # None: it may not start subagents


@dataclass(frozen=True)
class _Background:
    task: "asyncio.Task[str]"
    child: _Child


def _answer(ended: SubagentFinished) -> str:
    """What result() gives for a subagent that ended: its answer, or why there is none."""
    match ended.outcome:
        case "finished":
            assert ended.result is not None
            return ended.result
        case "failed":
            assert ended.error is not None
            raise ToolError(ended.error)
        case "cancelled":
            raise ToolError(f"agent {ended.id} was cancelled.")
        case "lost":
            raise ToolError(
                f"agent {ended.id} was lost when the session's process ended; start it "
                "again if you still need it."
            )


def _number(path: str) -> int:
    """3 for "1.3": which of its parent's subagents it is."""
    return int(path.rsplit(".", 1)[-1])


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

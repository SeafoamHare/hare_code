"""Executor: where the parts of a tool call that may touch the workspace run.

ToolRegistry decides whether a call runs: it validates the input, applies the Policy, asks
for approval. The three steps in between that run the tool's own
code, and reading a skill, go through an Executor, so that they can run somewhere else
than in this process
(docs/adr/0013-run-commands-in-a-sandbox-pod.md, docs/design/cloud-native-phase5.md 3.2):

    subject   what the call acts on, for the Policy
    describe  what the person approving sees, and the `base` checked before writing
    run       the call itself, under the tool's timeout
    read_skill  a skill's instructions, for the skill tool and for a turn the user starts
              with /name

One call of a method is one step of one tool call, and everything the step needs is in its
arguments: nothing is passed on the side in a ContextVar, which would not leave this
process. LocalExecutor runs the steps here; sandbox.client.SandboxExecutor has the
session's sandbox run them.
"""

import asyncio
from typing import Any, Protocol

from pydantic import BaseModel

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.skills import SkillError
from hare_code.agent.tools.base import (
    CURRENT_CALL_ID,
    CURRENT_SHOWN,
    CURRENT_TURN,
    Tool,
    ToolContext,
    ToolError,
    rerun_note,
)


class Executor(Protocol):
    """Runs the steps of a tool call. `args` is the input, validated by tool.params_model;
    `context` is that of the agent that made the call (a subagent has its own).

    Each may raise ToolError, whose message goes to the model. Any other exception is a
    bug, and is reported as one. Cancelling a step stops what it was doing.
    """

    async def subject(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Subject | None:
        """Tool.subject; None for a tool without one."""
        ...

    async def describe(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Shown | None:
        """Tool.describe; None for a tool without one."""
        ...

    async def run(
        self,
        tool: Tool[Any],
        args: BaseModel,
        context: ToolContext,
        *,
        call_id: str,
        turn: int,
        shown: Shown | None,
    ) -> str:
        """Run the call and return its output; ToolError once it has run for tool.timeout_s,
        which only the call itself uses up, not getting ready for it. shown: what the person
        approved; None: it needed no approval."""
        ...

    async def read_skill(self, name: str, context: ToolContext) -> str:
        """The skill `name` of context.skills, as SkillSet.read gives it. Raises SkillError
        and nothing else for one that is not there or cannot be read."""
        ...


class LocalExecutor:
    """Runs every step in this process, with the tool's own functions."""

    async def subject(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Subject | None:
        return None if tool.subject is None else await tool.subject(args, context)

    async def describe(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Shown | None:
        return None if tool.describe is None else await tool.describe(args, context)

    async def run(
        self,
        tool: Tool[Any],
        args: BaseModel,
        context: ToolContext,
        *,
        call_id: str,
        turn: int,
        shown: Shown | None,
    ) -> str:
        # The tools read these; they are set for this call only.
        id_token = CURRENT_CALL_ID.set(call_id)
        turn_token = CURRENT_TURN.set(turn)
        shown_token = CURRENT_SHOWN.set(shown)
        deadline = asyncio.timeout(tool.timeout_s)
        try:
            async with deadline:
                return await tool.func(args, context)
        except TimeoutError:
            if not deadline.expired():  # the tool's own
                raise
            raise ToolError(
                f"{tool.name} timed out after {tool.timeout_s:g}s. {rerun_note(tool.idempotent)}"
            ) from None
        finally:
            CURRENT_SHOWN.reset(shown_token)
            CURRENT_TURN.reset(turn_token)
            CURRENT_CALL_ID.reset(id_token)

    async def read_skill(self, name: str, context: ToolContext) -> str:
        if context.skills is None:
            raise SkillError(f"no skill named '{name}'. Skills: none")
        # File I/O blocks: keep it off the event loop.
        return await asyncio.to_thread(context.skills.read, name)

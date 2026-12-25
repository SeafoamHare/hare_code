"""The built-in subagent roles: what each one is told and which tools it may have.

    role = ROLES["reviewer"]
    system = system_prompt(role, memory.render())
    names = role.allowed_tools  # an upper bound: the parent's own tools narrow it further

A role is data, not code: Spawner (spawner.py) builds the subagent from it. Its tools are
the parent's tools that the role allows, so a subagent never has a tool its parent lacks;
at the deepest level SPAWN_TOOLS are taken away too (docs/design/subagents.md 5).

This module names tools only by their names, so it imports no tool: agent/tools/agent.py
will import it, not the reverse.

Design: docs/design/subagents.md 3.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

type RoleName = Literal["planner", "executor", "reviewer"]

SPAWN_TOOLS = frozenset({"agent", "agent_result"})
"""The tools that start a subagent or get its answer: never given at the deepest level."""

SUBAGENT_PROMPT = (
    "You are a subagent of hare, a coding agent. Another agent started you with one prompt; "
    "you have not seen its conversation, so everything you know is in that prompt or in the "
    "workspace. Your last message is all it will see: make it complete on its own, and do "
    "not refer to anything you did or read earlier without saying what it was."
)

PLANNER_PROMPT = (
    "You are a planner. Read the workspace and work out how to do the task; you cannot "
    "change anything. End with the plan only: numbered steps, the files each one touches, "
    "and how to tell it is done. Say what you are unsure of."
)

EXECUTOR_PROMPT = (
    "You are an executor. Do the task you were given, and only that. Read a file before "
    "you change it. End with what you changed (each file, in one line), what you checked "
    "and how, and anything you left undone or could not verify."
)

REVIEWER_PROMPT = (
    "You are a reviewer. Check the work you were pointed at for bugs, broken behaviour and "
    "missing tests; you may run the tests, but do not change any file. End with your "
    "findings, most severe first, each with file:line and why it is wrong, or say plainly "
    "that you found none."
)


_READ = frozenset({"read_file", "list_dir", "skill"})
_WRITE = frozenset({"write_file", "edit_file"})


@dataclass(frozen=True, slots=True)
class Role:
    """One kind of subagent.

    description: for the parent agent, in the agent tool's description: when to pick it.
    system: the role's own part of the system prompt; system_prompt() puts it together.
    allowed_tools: tool names, the most it may have. The subagent gets those of its
    parent's tools that are in here, so the session's settings still apply: with --write
    off an executor has no write_file or edit_file.
    max_steps: run_turn's limit for the subagent's one turn.
    background: whether the agent tool may start it in the background. Never for a role
    that can write files: two agents writing one workspace at once could undo each
    other's work (docs/design/subagents.md 6.4).
    """

    name: RoleName
    description: str
    system: str
    allowed_tools: frozenset[str]
    max_steps: int
    background: bool

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if not self.allowed_tools:
            raise ValueError(f"role {self.name} allows no tools")
        if self.background and _WRITE & self.allowed_tools:
            raise ValueError(f"role {self.name} can write files, so it cannot run in background")


ROLES: Mapping[RoleName, Role] = MappingProxyType(
    {
        "planner": Role(
            name="planner",
            description="Reads the workspace and returns a plan; changes nothing.",
            system=PLANNER_PROMPT,
            allowed_tools=_READ,
            max_steps=15,
            background=True,
        ),
        "executor": Role(
            name="executor",
            description=(
                "Does one well-described piece of work: changes files, runs commands, "
                "and may start a planner or reviewer of its own."
            ),
            system=EXECUTOR_PROMPT,
            allowed_tools=_READ | _WRITE | {"bash"} | SPAWN_TOOLS,
            max_steps=30,
            background=False,
        ),
        "reviewer": Role(
            name="reviewer",
            description=(
                "Checks work for bugs and missing tests, may run the tests, and returns "
                "its findings; changes no file."
            ),
            system=REVIEWER_PROMPT,
            allowed_tools=_READ | {"bash"},
            max_steps=15,
            background=True,
        ),
    }
)
"""The built-in roles, by name."""


def system_prompt(role: Role, tail: str = "") -> str:
    """A subagent's whole system prompt: what every subagent is told, then the role's
    part, then `tail`, the same project instructions and memory index the root agent has
    (Memory.render()); left out when empty."""
    parts = [SUBAGENT_PROMPT, role.system]
    if tail:
        parts.append(tail)
    return "\n\n".join(parts)

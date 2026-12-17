"""Subagents: a parent agent hands one prompt to a new agent and gets its last text back.

    roles.py   Role, the built-in ROLES, and a subagent's system prompt

Design: docs/design/subagents.md.
"""

from hare_code.agent.subagents.roles import (
    EXECUTOR_PROMPT,
    PLANNER_PROMPT,
    REVIEWER_PROMPT,
    ROLES,
    SPAWN_TOOLS,
    SUBAGENT_PROMPT,
    Role,
    RoleName,
    system_prompt,
)

__all__ = [
    "EXECUTOR_PROMPT",
    "PLANNER_PROMPT",
    "REVIEWER_PROMPT",
    "ROLES",
    "SPAWN_TOOLS",
    "SUBAGENT_PROMPT",
    "Role",
    "RoleName",
    "system_prompt",
]

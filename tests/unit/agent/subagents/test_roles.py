"""The built-in subagent roles (docs/design/subagents.md 3)."""

from dataclasses import replace
from typing import get_args

import pytest

from hare_code.agent.subagents import (
    ROLES,
    SPAWN_TOOLS,
    SUBAGENT_PROMPT,
    Role,
    RoleName,
    system_prompt,
)
from hare_code.agent.tools import MEMORY_WRITE, Effect, built_in_tools, task_tools

BUILT_IN = {tool.name: tool for tool in built_in_tools()}


def test_every_role_name_has_a_role_of_that_name() -> None:
    assert set(ROLES) == set(get_args(RoleName.__value__))
    for name, role in ROLES.items():
        assert role.name == name


def test_roles_cannot_be_changed() -> None:
    with pytest.raises(TypeError):
        ROLES["planner"] = ROLES["executor"]  # type: ignore[index]


@pytest.mark.parametrize("role", ROLES.values(), ids=lambda role: role.name)
def test_allowed_tools_are_built_in_or_spawn_tools(role: Role) -> None:
    unknown = role.allowed_tools - BUILT_IN.keys() - SPAWN_TOOLS
    assert not unknown


@pytest.mark.parametrize("role", ROLES.values(), ids=lambda role: role.name)
def test_no_role_touches_the_task_list_or_writes_memory(role: Role) -> None:
    session_owned = {tool.name for tool in task_tools()} | {MEMORY_WRITE.name}
    assert not role.allowed_tools & session_owned


def test_the_planner_only_reads() -> None:
    assert all(BUILT_IN[name].effect is Effect.READ for name in ROLES["planner"].allowed_tools)


def test_only_the_executor_writes_files() -> None:
    for tool in ("write_file", "edit_file"):
        writers = {role.name for role in ROLES.values() if tool in role.allowed_tools}
        assert writers == {"executor"}


def test_only_the_executor_starts_subagents() -> None:
    spawners = {role.name for role in ROLES.values() if role.allowed_tools & SPAWN_TOOLS}
    assert spawners == {"executor"}
    assert ROLES["executor"].allowed_tools >= SPAWN_TOOLS


def test_the_reviewer_can_run_tests_but_not_write() -> None:
    assert "bash" in ROLES["reviewer"].allowed_tools
    assert not {"write_file", "edit_file"} & ROLES["reviewer"].allowed_tools


def test_background_roles() -> None:
    assert {role.name for role in ROLES.values() if role.background} == {"planner", "reviewer"}


def test_a_role_needs_a_step() -> None:
    with pytest.raises(ValueError, match="max_steps"):
        replace(ROLES["planner"], max_steps=0)


def test_a_role_needs_a_tool() -> None:
    with pytest.raises(ValueError, match="allows no tools"):
        replace(ROLES["planner"], allowed_tools=frozenset())


def test_a_role_that_writes_cannot_run_in_background() -> None:
    with pytest.raises(ValueError, match="cannot run in background"):
        replace(ROLES["executor"], background=True)


def test_system_prompt_puts_the_parts_in_order() -> None:
    role = ROLES["reviewer"]
    assert system_prompt(role, "# HARE.md\nUse uv.") == (
        f"{SUBAGENT_PROMPT}\n\n{role.system}\n\n# HARE.md\nUse uv."
    )


def test_system_prompt_leaves_out_an_empty_tail() -> None:
    role = ROLES["planner"]
    assert system_prompt(role) == f"{SUBAGENT_PROMPT}\n\n{role.system}"


@pytest.mark.parametrize("role", ROLES.values(), ids=lambda role: role.name)
def test_every_role_may_load_a_skill(role: Role) -> None:
    assert "skill" in role.allowed_tools

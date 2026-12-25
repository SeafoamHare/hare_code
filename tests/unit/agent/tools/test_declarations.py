"""What every built-in tool declares: docs/design/tool-safety.md 3.

A new tool has to be added here, so whoever adds it decides what it can change and
whether running it twice is safe, instead of inheriting the most dangerous defaults.
"""

from typing import Any

import pytest
from pydantic import BaseModel

from hare_code.agent.tools import Effect, Tool, built_in_tools, is_idempotent

# name: (effect, idempotent)
DECLARED: dict[str, tuple[Effect, bool]] = {
    "read_file": (Effect.READ, True),
    "list_dir": (Effect.READ, True),
    "task_get": (Effect.READ, True),
    "task_list": (Effect.READ, True),
    "task_create": (Effect.SESSION, False),
    "task_update": (Effect.SESSION, True),
    "write_file": (Effect.WORKSPACE, False),
    # Not when new_string holds old_string: a second run would find it again.
    "edit_file": (Effect.WORKSPACE, False),
    "bash": (Effect.SYSTEM, False),
    "memory_read": (Effect.READ, True),
    # Files outside the workspace, read by every later session (memory.md 5.4).
    "memory_write": (Effect.SYSTEM, False),
    # Changes nothing itself: its subagent's calls are each decided and approved
    # (subagents.md 4.2).
    "agent": (Effect.SESSION, False),
    # Reads what a subagent already said: the same answer every time.
    "agent_result": (Effect.READ, True),
    # Reads one file into the context; what it says changes no permission (skills.md 5, 7).
    "skill": (Effect.READ, True),
}

# What touches the workspace runs in the session's sandbox, when it has one; what is
# hare-core's own state stays (docs/design/cloud-native-phase5.md 3.1). The skill tool is
# hare-core's; the project skill's file it asks for is read in the sandbox.
IN_SANDBOX = {"read_file", "list_dir", "write_file", "edit_file", "bash"}

BUILT_IN: tuple[Tool[Any], ...] = built_in_tools()


def test_every_built_in_tool_is_in_the_table() -> None:
    assert sorted(tool.name for tool in BUILT_IN) == sorted(DECLARED)


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_tool_declares_what_the_table_says(tool: Tool[Any]) -> None:
    assert (tool.effect, tool.idempotent) == DECLARED[tool.name]


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_tool_has_a_params_model(tool: Tool[Any]) -> None:
    assert issubclass(tool.params_model, BaseModel)
    assert tool.params_model.model_config.get("extra") == "forbid"


def test_only_the_file_writers_bash_and_memory_write_ask_first() -> None:
    asking = sorted(tool.name for tool in BUILT_IN if tool.needs_approval)
    assert asking == ["bash", "edit_file", "memory_write", "write_file"]


def test_only_edit_file_is_judged_as_another_tool() -> None:
    """What the user set for write_file holds for it: rules, --write, "for this session"."""
    judged_as = {tool.name: tool.judged_as for tool in BUILT_IN if tool.judged_as is not None}
    assert judged_as == {"edit_file": "write_file"}


@pytest.mark.parametrize("name", sorted(DECLARED))
def test_is_idempotent_reads_the_tools_own_declaration(name: str) -> None:
    assert is_idempotent(name) is DECLARED[name][1]


def test_a_name_that_is_no_built_in_tool_is_not_idempotent() -> None:
    assert not is_idempotent("plugin_x")


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_every_tool_says_where_it_runs(tool: Tool[Any]) -> None:
    assert tool.runs_in == ("sandbox" if tool.name in IN_SANDBOX else "core")


def test_only_bash_and_skill_are_judged_by_their_input_alone() -> None:
    """A sandbox that was tampered with must not say which command it was asked to run."""
    assert sorted(tool.name for tool in BUILT_IN if tool.input_only) == ["bash", "skill"]

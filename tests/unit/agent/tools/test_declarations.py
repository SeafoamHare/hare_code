"""What every built-in tool declares: docs/design/tool-safety.md 3.

A new tool has to be added here, so whoever adds it decides what it can change and
whether running it twice is safe, instead of inheriting the most dangerous defaults.
"""

from typing import Any

import pytest
from pydantic import BaseModel

from hare_code.agent.tools import (
    Effect,
    Tool,
    bash_tools,
    default_tools,
    task_tools,
    write_tools,
)

# name: (effect, idempotent)
DECLARED: dict[str, tuple[Effect, bool]] = {
    "read_file": (Effect.READ, True),
    "list_dir": (Effect.READ, True),
    "task_get": (Effect.READ, True),
    "task_list": (Effect.READ, True),
    "task_create": (Effect.SESSION, False),
    "task_update": (Effect.SESSION, True),
    "write_file": (Effect.WORKSPACE, False),
    "bash": (Effect.SYSTEM, False),
}

BUILT_IN: tuple[Tool[Any], ...] = (*default_tools(), *task_tools(), *write_tools(), *bash_tools())


def test_every_built_in_tool_is_in_the_table() -> None:
    assert sorted(tool.name for tool in BUILT_IN) == sorted(DECLARED)


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_tool_declares_what_the_table_says(tool: Tool[Any]) -> None:
    assert (tool.effect, tool.idempotent) == DECLARED[tool.name]


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_tool_has_a_params_model(tool: Tool[Any]) -> None:
    assert issubclass(tool.params_model, BaseModel)
    assert tool.params_model.model_config.get("extra") == "forbid"


@pytest.mark.parametrize("tool", BUILT_IN, ids=lambda tool: tool.name)
def test_a_tool_that_changes_files_or_more_asks_first(tool: Tool[Any]) -> None:
    # Until approval follows from effect (tool-safety.md 6), the two must not disagree.
    assert tool.needs_approval is (tool.effect >= Effect.WORKSPACE)

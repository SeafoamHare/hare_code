"""Tools the model can call, and the registry that runs them.

    tools = ToolRegistry(default_tools(), ToolContext(workspace=Path.cwd()))
    result = await tools.run(tool_use_block)

Adding a tool: write its input model and function in a module here (see read_file.py),
wrap them in a Tool, and add it to default_tools.

The task tools (tasks.py) are kept apart: a session offers them only when it has a task
list, that is when its ToolContext has `tasks`. bash (bash.py) likewise needs `shell`.
"""

from typing import Any

from hare_code.agent.tools.base import Tool, ToolContext, ToolError, ToolSpec
from hare_code.agent.tools.bash import BASH
from hare_code.agent.tools.read_file import READ_FILE
from hare_code.agent.tools.registry import MAX_RESULT_CHARS, ToolRegistry
from hare_code.agent.tools.tasks import TASK_CREATE, TASK_GET, TASK_LIST, TASK_UPDATE


def default_tools() -> tuple[Tool[Any], ...]:
    """The built-in tools, in the order the model sees them."""
    return (READ_FILE,)


def task_tools() -> tuple[Tool[Any], ...]:
    """The task list's tools, for a session whose ToolContext has `tasks`."""
    return (TASK_CREATE, TASK_GET, TASK_UPDATE, TASK_LIST)


def bash_tools() -> tuple[Tool[Any], ...]:
    """bash, for a session whose ToolContext has `shell`."""
    return (BASH,)


__all__ = [
    "BASH",
    "MAX_RESULT_CHARS",
    "READ_FILE",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "bash_tools",
    "default_tools",
    "task_tools",
]

"""Tools the model can call, and the registry that runs them.

    tools = ToolRegistry(default_tools(), ToolContext(workspace=Path.cwd()))
    result = await tools.run(tool_use_block)

Adding a tool: write its input model and function in a module here (see read_file.py),
wrap them in a Tool, and add it to default_tools.
"""

from typing import Any

from hare_code.agent.tools.base import Tool, ToolContext, ToolError, ToolSpec
from hare_code.agent.tools.read_file import READ_FILE
from hare_code.agent.tools.registry import MAX_RESULT_CHARS, ToolRegistry


def default_tools() -> tuple[Tool[Any], ...]:
    """The built-in tools, in the order the model sees them."""
    return (READ_FILE,)


__all__ = [
    "MAX_RESULT_CHARS",
    "READ_FILE",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "default_tools",
]

"""Tools the model can call, and the registry that runs them.

    tools = ToolRegistry(default_tools(), ToolContext(workspace=Path.cwd()))
    result = await tools.run(tool_use_block)

Adding a tool: write its params model and function in a module here (see read_file.py),
wrap them in a Tool that declares its effect and whether it is idempotent (a tool that
does not is taken as the most dangerous kind, docs/design/tool-safety.md), add it to
default_tools, and to the table in tests/unit/agent/tools/test_declarations.py.

The task tools (tasks.py) are kept apart: a session offers them only when it has a task
list, that is when its ToolContext has `tasks`. bash (bash.py) likewise needs `shell`, and
write_file and edit_file (write_file.py, edit_file.py) a session whose --write is not off.
All three ask for approval. The memory tools (memory.py) need a memory directory;
memory_write asks too. agent and agent_result (agent.py) need a Spawner, the context's
`subagents`. skill (skills.py) needs at least one skill in the context's `skills`; it only
reads.
"""

from typing import Any

from hare_code.agent.tools.agent import AGENT, AGENT_RESULT
from hare_code.agent.tools.base import (
    ASK_FROM,
    Effect,
    Tool,
    ToolContext,
    ToolError,
    ToolSpec,
    rerun_note,
)
from hare_code.agent.tools.bash import BASH
from hare_code.agent.tools.edit_file import EDIT_FILE
from hare_code.agent.tools.list_dir import LIST_DIR
from hare_code.agent.tools.memory import MEMORY_READ, MEMORY_WRITE
from hare_code.agent.tools.read_file import READ_FILE
from hare_code.agent.tools.registry import MAX_RESULT_CHARS, ToolRegistry
from hare_code.agent.tools.skills import SKILL
from hare_code.agent.tools.tasks import TASK_CREATE, TASK_GET, TASK_LIST, TASK_UPDATE
from hare_code.agent.tools.write_file import WRITE_FILE


def default_tools() -> tuple[Tool[Any], ...]:
    """The built-in tools, in the order the model sees them."""
    return (READ_FILE, LIST_DIR)


def task_tools() -> tuple[Tool[Any], ...]:
    """The task list's tools, for a session whose ToolContext has `tasks`."""
    return (TASK_CREATE, TASK_GET, TASK_UPDATE, TASK_LIST)


def bash_tools() -> tuple[Tool[Any], ...]:
    """bash, for a session whose ToolContext has `shell`."""
    return (BASH,)


def write_tools() -> tuple[Tool[Any], ...]:
    """write_file and edit_file, for a session that may write files (its --write is not off)."""
    return (WRITE_FILE, EDIT_FILE)


def memory_tools() -> tuple[Tool[Any], ...]:
    """memory_read and memory_write, for a session that has a memory directory: its
    ToolContext's memory has a root (docs/design/memory.md 5)."""
    return (MEMORY_READ, MEMORY_WRITE)


def agent_tools() -> tuple[Tool[Any], ...]:
    """agent and agent_result, for an agent whose ToolContext has `subagents`
    (docs/design/subagents.md 4)."""
    return (AGENT, AGENT_RESULT)


def skill_tools() -> tuple[Tool[Any], ...]:
    """skill, for a session whose ToolContext has skills to load (docs/design/skills.md 5)."""
    return (SKILL,)


def built_in_tools() -> tuple[Tool[Any], ...]:
    """Every tool a session can be given: all a session file can hold calls to."""
    return (
        *default_tools(),
        *task_tools(),
        *write_tools(),
        *bash_tools(),
        *memory_tools(),
        *agent_tools(),
        *skill_tools(),
    )


def is_idempotent(name: str) -> bool:
    """Whether the built-in tool `name` is idempotent; False for a name it does not know.

    For where no ToolRegistry is at hand: resuming a session settles the calls a crash
    cut off by it (docs/design/tool-safety.md 7.3).
    """
    return any(tool.name == name and tool.idempotent for tool in built_in_tools())


__all__ = [
    "AGENT",
    "AGENT_RESULT",
    "ASK_FROM",
    "BASH",
    "EDIT_FILE",
    "LIST_DIR",
    "MAX_RESULT_CHARS",
    "MEMORY_READ",
    "MEMORY_WRITE",
    "READ_FILE",
    "SKILL",
    "WRITE_FILE",
    "Effect",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "agent_tools",
    "bash_tools",
    "built_in_tools",
    "default_tools",
    "is_idempotent",
    "memory_tools",
    "rerun_note",
    "skill_tools",
    "task_tools",
    "write_tools",
]

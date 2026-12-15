"""What a session is built from, decided by Config: the LLM by name, its task list, its
shell, its tools and the system prompt.

`hare chat --local` and hare-core build sessions the same way, so this is shared by both
(hare_code.agent itself never reads Config).
"""

import functools
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from hare_code.agent.approval import Approval, ApprovalRequest, Approver, allow_all
from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.events import LLMChoice as LLMChoice
from hare_code.agent.events import SessionSettings
from hare_code.agent.llm import LLM
from hare_code.agent.openai_chat import HttpObserver, OpenAIChatLLM
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools import (
    Tool,
    ToolContext,
    bash_tools,
    default_tools,
    task_tools,
    write_tools,
)
from hare_code.agent.tools.shell import BashGuard, Shell
from hare_code.config import Config, ToolMode

SYSTEM_PROMPT = (
    "You are hare, a coding agent. Use the tools to look at the workspace before you answer."
)

# Added to SYSTEM_PROMPT when the session has a task list (docs/design/tasks.md 4.2).
TASKS_PROMPT = (
    "For work with three or more steps, first break it into tasks with task_create, and "
    "record their order with blocked_by. Mark a task in_progress just before you start it "
    "and completed as soon as it is done; do not batch updates. If you find new work, add a "
    "task. Before you say you are done, call task_list and check nothing is left."
)

# Added when the session has bash (docs/design/bash.md 5).
BASH_PROMPT = (
    "You can run shell commands with bash. Each call is a new shell in the workspace root, "
    "so cd and export do not carry over. Give every command a short description of what it "
    "does and why: the user may have to approve it. If the user denies a command, do not "
    "run it in another form; ask them, or do something else."
)

# Added when the session has write_file (docs/design/files.md 3, 4).
WRITE_PROMPT = (
    "You can write files with write_file. Read a file before you overwrite it. A reply cut "
    "off by the output limit is not run, so write a long file in parts: mode=create with "
    "the first part, then mode=append for the rest. Give every write a short description: "
    "the user may have to approve it. If the user denies a write, do not make it another "
    "way; ask them, or do something else."
)

# Where the guard notes what it killed (agent/tools/bash_guard.py), in config.log_dir.
GUARD_LOG_NAME = "bash-guard.log"


def session_name(label: str) -> str:
    """`<YYYYmmdd-HHMMSS>-<label>`: the name of a new session's file and of its task list.

    label: hare-core's session id, or the pid for `hare chat --local`. Taken once, so the
    two names never differ by the second that passed between them.
    """
    return f"{datetime.now():%Y%m%d-%H%M%S}-{label}"


def task_store(config: Config, name: str) -> TaskStore | None:
    """The task list of one session, in config.task_dir/name; None when task_dir is off.

    name: session_name(...), the session file's name without .jsonl. The directory is
    made by the first task, so a session that never plans leaves nothing behind.
    """
    return None if config.task_dir is None else TaskStore(config.task_dir / name)


def shell(config: Config, mode: ToolMode, label: str) -> Shell | None:
    """What a session runs bash with; None when mode is off.

    label: names the session in HARE_BASH_RUN (hare-core's session id, `local-<pid>`).
    Every session of a process shares its one process guard.
    """
    if mode == "off":
        return None
    log_file = config.log_dir / GUARD_LOG_NAME if config.log_dir is not None else None
    return Shell(_guard(log_file), label, extra_env=config.bash_env)


@functools.cache
def _guard(log_file: Path | None) -> BashGuard:
    return BashGuard(log_file)


def approver(modes: Mapping[str, ToolMode], ask: Approver) -> Approver | None:
    """Who approves each tool's calls: `ask` (a person) for a tool in ask mode, nobody for
    one in allow mode (docs/design/files.md 5.1).

    modes: tool name -> mode, for the tools that need approval ({"bash": ...,
    "write_file": ...}). A tool that is off is not in the session, so it is never asked
    about; None when every tool is off.
    """
    active = {tool: mode for tool, mode in modes.items() if mode != "off"}
    if not active:
        return None
    if all(mode == "allow" for mode in active.values()):
        return allow_all
    if all(mode == "ask" for mode in active.values()):
        return ask

    async def approve(request: ApprovalRequest) -> Approval:
        if active.get(request.tool) == "allow":
            return Approval("allow", by="mode")
        return await ask(request)

    return approve


def session_tools(context: ToolContext, *, write: bool = False) -> tuple[Tool[Any], ...]:
    """The built-in tools, the task tools when the session has a task list, bash when it
    has a shell, and write_file when it may write (its write mode is not off)."""
    tools = default_tools()
    if context.tasks is not None:
        tools += task_tools()
    if context.shell is not None:
        tools += bash_tools()
    if write:
        tools += write_tools()
    return tools


def system_prompt(*, tasks: bool, bash: bool = False, write: bool = False) -> str:
    parts = [SYSTEM_PROMPT]
    if tasks:
        parts.append(TASKS_PROMPT)
    if bash:
        parts.append(BASH_PROMPT)
    if write:
        parts.append(WRITE_PROMPT)
    return "\n\n".join(parts)


def model_name(choice: LLMChoice, model: str | None, config: Config) -> str | None:
    """The model `choice` uses: `model`, else config.nim_model for nim; None for echo."""
    if choice == "echo":
        return None
    return model or config.nim_model


def resumed_settings(
    recorded: SessionSettings,
    config: Config,
    *,
    llm: LLMChoice | None = None,
    model: str | None = None,
    bash: ToolMode | None = None,
    write: ToolMode | None = None,
    max_steps: int | None = None,
) -> SessionSettings:
    """The settings a resumed session goes on with: the recorded ones, but for what the
    person asked for this time (docs/design/session-resume.md 5.5). None: not asked.

    The workspace, the id and the task list are the session's own and never change. A
    model is only kept with its LLM: --llm nim alone on an echo session takes the
    configured model. model "" asks for the configured one.
    """
    choice = llm or recorded.llm
    if model is not None:
        resolved = model_name(choice, model or None, config)
    elif choice == recorded.llm:
        resolved = recorded.model
    else:
        resolved = model_name(choice, None, config)
    return recorded.model_copy(
        update={
            "llm": choice,
            "model": resolved,
            "bash": bash or recorded.bash,
            "write": write or recorded.write,
            "max_steps": max_steps or recorded.max_steps,
        }
    )


def make_llm(
    choice: LLMChoice, model: str | None, config: Config, observe: HttpObserver | None = None
) -> tuple[LLM | None, str]:
    """The LLM `choice` names, and a name to show for it; None when its API key is missing.

    model: for nim, the model to use; None means config.nim_model. echo ignores it.
    observe: hears nim's HTTP attempts (OpenAIChatLLM); echo makes none.
    """
    model = model_name(choice, model, config)
    if model is None:
        return EchoLLM(), "fake LLM"
    if config.nim_api_key is None:
        return None, model
    llm = OpenAIChatLLM(
        api_key=config.nim_api_key.get_secret_value(),
        model=model,
        base_url=config.nim_base_url,
        max_tokens=config.nim_max_tokens,
        observe=observe,
    )
    return llm, f"NIM {model}"

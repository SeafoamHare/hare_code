"""What a session is built from, decided by Config: the LLM by name, its task list, its
shell, its tools and the system prompt.

`hare chat --local` and hare-core build sessions the same way, so this is shared by both
(hare_code.agent itself never reads Config).
"""

import functools
from pathlib import Path
from typing import Any, Literal

from hare_code.agent.approval import Approver, allow_all
from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLM
from hare_code.agent.openai_chat import HttpObserver, OpenAIChatLLM
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools import Tool, ToolContext, bash_tools, default_tools, task_tools
from hare_code.agent.tools.shell import BashGuard, Shell
from hare_code.config import BashMode, Config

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

# Where the guard notes what it killed (agent/tools/bash_guard.py), in config.log_dir.
GUARD_LOG_NAME = "bash-guard.log"

type LLMChoice = Literal["echo", "nim"]


def task_store(config: Config, name: str) -> TaskStore | None:
    """The task list of one session, in config.task_dir/name; None when task_dir is off.

    name: `<YYYYmmdd-HHMMSS>-<session_id>` in hare-core, `<YYYYmmdd-HHMMSS>-<pid>` for
    `hare chat --local`, as session files are named. The directory is made by the first
    task, so a session that never plans leaves nothing behind.
    """
    return None if config.task_dir is None else TaskStore(config.task_dir / name)


def shell(config: Config, mode: BashMode, label: str) -> Shell | None:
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


def approver(mode: BashMode, ask: Approver | None) -> Approver | None:
    """Who approves a command: `ask` (a person) in ask mode, nobody needs to in allow."""
    if mode == "allow":
        return allow_all
    return ask if mode == "ask" else None


def session_tools(context: ToolContext) -> tuple[Tool[Any], ...]:
    """The built-in tools, the task tools when the session has a task list, and bash when
    it has a shell."""
    tools = default_tools()
    if context.tasks is not None:
        tools += task_tools()
    if context.shell is not None:
        tools += bash_tools()
    return tools


def system_prompt(*, tasks: bool, bash: bool = False) -> str:
    parts = [SYSTEM_PROMPT]
    if tasks:
        parts.append(TASKS_PROMPT)
    if bash:
        parts.append(BASH_PROMPT)
    return "\n\n".join(parts)


def make_llm(
    choice: LLMChoice, model: str | None, config: Config, observe: HttpObserver | None = None
) -> tuple[LLM | None, str]:
    """The LLM `choice` names, and a name to show for it; None when its API key is missing.

    model: for nim, the model to use; None means config.nim_model. echo ignores it.
    observe: hears nim's HTTP attempts (OpenAIChatLLM); echo makes none.
    """
    if choice == "echo":
        return EchoLLM(), "fake LLM"
    model = model or config.nim_model
    if config.nim_api_key is None:
        return None, model
    llm = OpenAIChatLLM(
        api_key=config.nim_api_key.get_secret_value(),
        model=model,
        base_url=config.nim_base_url,
        observe=observe,
    )
    return llm, f"NIM {model}"

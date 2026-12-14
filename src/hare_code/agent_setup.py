"""What a session is built from, decided by Config: the LLM by name, its task list, its
tools and the system prompt.

`hare chat --local` and hare-core build sessions the same way, so this is shared by both
(hare_code.agent itself never reads Config).
"""

from typing import Any, Literal

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLM
from hare_code.agent.openai_chat import HttpObserver, OpenAIChatLLM
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools import Tool, ToolContext, default_tools, task_tools
from hare_code.config import Config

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

type LLMChoice = Literal["echo", "nim"]


def task_store(config: Config, name: str) -> TaskStore | None:
    """The task list of one session, in config.task_dir/name; None when task_dir is off.

    name: `<YYYYmmdd-HHMMSS>-<session_id>` in hare-core, `<YYYYmmdd-HHMMSS>-<pid>` for
    `hare chat --local`, as session files are named. The directory is made by the first
    task, so a session that never plans leaves nothing behind.
    """
    return None if config.task_dir is None else TaskStore(config.task_dir / name)


def session_tools(context: ToolContext) -> tuple[Tool[Any], ...]:
    """The built-in tools, and the task tools when the session has a task list."""
    return default_tools() + (task_tools() if context.tasks is not None else ())


def system_prompt(*, tasks: bool) -> str:
    return f"{SYSTEM_PROMPT}\n\n{TASKS_PROMPT}" if tasks else SYSTEM_PROMPT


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

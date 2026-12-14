"""What a session is built from: its task list, its tools and its system prompt."""

from pathlib import Path

from hare_code.agent.tools import ToolContext
from hare_code.agent_setup import (
    SYSTEM_PROMPT,
    TASKS_PROMPT,
    session_tools,
    system_prompt,
    task_store,
)
from hare_code.config import Config


def test_task_store_lives_under_task_dir(tmp_path: Path) -> None:
    store = task_store(Config(task_dir=tmp_path), "20261214-100000-s-1")
    assert store is not None
    assert store.directory == tmp_path / "20261214-100000-s-1"
    assert not store.directory.exists()  # made by the first task, not before


def test_no_task_dir_no_task_store() -> None:
    assert task_store(Config(task_dir=None), "x") is None


def test_task_tools_only_with_a_task_list(tmp_path: Path) -> None:
    store = task_store(Config(task_dir=tmp_path), "x")
    with_tasks = session_tools(ToolContext(tmp_path, tasks=store))
    without = session_tools(ToolContext(tmp_path))
    assert [t.name for t in with_tasks] == [
        "read_file",
        "task_create",
        "task_get",
        "task_update",
        "task_list",
    ]
    assert [t.name for t in without] == ["read_file"]


def test_prompt_mentions_tasks_only_when_they_exist() -> None:
    assert system_prompt(tasks=False) == SYSTEM_PROMPT
    assert system_prompt(tasks=True) == f"{SYSTEM_PROMPT}\n\n{TASKS_PROMPT}"
    assert "task_create" in TASKS_PROMPT

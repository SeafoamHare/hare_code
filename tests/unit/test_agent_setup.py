"""What a session is built from: its task list, its tools and its system prompt."""

from pathlib import Path

import pytest
from pydantic import SecretStr

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.events import SessionSettings
from hare_code.agent.openai_chat import OpenAIChatLLM
from hare_code.agent.tools import ToolContext
from hare_code.agent_setup import (
    SYSTEM_PROMPT,
    TASKS_PROMPT,
    WRITE_PROMPT,
    approver,
    make_llm,
    resumed_settings,
    session_tools,
    system_prompt,
    task_store,
)
from hare_code.config import Config, ToolMode


def test_task_store_lives_under_task_dir(tmp_path: Path) -> None:
    store = task_store(Config(task_dir=tmp_path), "20261214-100000-s-1")
    assert store is not None
    assert store.directory == tmp_path / "20261214-100000-s-1"
    assert not store.directory.exists()  # made by the first task, not before


def test_no_task_dir_no_task_store() -> None:
    assert task_store(Config(task_dir=None), "x") is None


def test_nim_gets_the_configured_max_tokens() -> None:
    config = Config(nim_api_key=SecretStr("nvapi-test-key-not-real"), nim_max_tokens=16384)
    llm, _ = make_llm("nim", None, config)
    assert isinstance(llm, OpenAIChatLLM)
    assert llm._max_tokens == 16384


def test_task_tools_only_with_a_task_list(tmp_path: Path) -> None:
    store = task_store(Config(task_dir=tmp_path), "x")
    with_tasks = session_tools(ToolContext(tmp_path, tasks=store))
    without = session_tools(ToolContext(tmp_path))
    assert [t.name for t in with_tasks] == [
        "read_file",
        "list_dir",
        "task_create",
        "task_get",
        "task_update",
        "task_list",
    ]
    assert [t.name for t in without] == ["read_file", "list_dir"]


def test_prompt_mentions_tasks_only_when_they_exist() -> None:
    assert system_prompt(tasks=False) == SYSTEM_PROMPT
    assert system_prompt(tasks=True) == f"{SYSTEM_PROMPT}\n\n{TASKS_PROMPT}"
    assert "task_create" in TASKS_PROMPT


def test_write_file_only_when_writing_is_on(tmp_path: Path) -> None:
    tools = session_tools(ToolContext(tmp_path), write=True)
    assert [t.name for t in tools] == ["read_file", "list_dir", "write_file"]
    assert system_prompt(tasks=False, write=True) == f"{SYSTEM_PROMPT}\n\n{WRITE_PROMPT}"
    assert "mode=append" in WRITE_PROMPT


# ---- who approves (docs/design/files.md 5.1)


async def person(request: ApprovalRequest) -> Approval:
    return Approval("deny", by="terminal", reason=f"asked about {request.tool}")


def request(tool: str) -> ApprovalRequest:
    return ApprovalRequest(1, "t1", tool, "x", "y")


@pytest.mark.parametrize(
    "modes",
    [
        {"bash": "off", "write_file": "off"},
        {"bash": "ask", "write_file": "off"},
        {"bash": "ask", "write_file": "ask"},
    ],
)
def test_the_person_is_asked_when_no_tool_is_allowed(modes: dict[str, ToolMode]) -> None:
    assert approver(modes, person) is person


@pytest.mark.parametrize(
    "modes",
    [{"bash": "allow", "write_file": "allow"}, {"bash": "allow", "write_file": "off"}],
)
async def test_allow_mode_lets_its_own_tool_run_unasked(modes: dict[str, ToolMode]) -> None:
    approve = approver(modes, person)
    assert await approve(request("bash")) == Approval("allow", by="mode")


@pytest.mark.parametrize(
    "modes",
    [
        {"bash": "allow", "write_file": "allow"},
        {"bash": "off", "write_file": "off"},
        {"bash": "allow", "write_file": "ask"},
    ],
)
async def test_a_tool_with_no_mode_of_its_own_is_asked_about(modes: dict[str, ToolMode]) -> None:
    # Such as one that does not declare its effect (docs/design/tool-safety.md 6.2).
    approve = approver(modes, person)
    assert await approve(request("plugin_x")) == Approval(
        "deny", by="terminal", reason="asked about plugin_x"
    )


async def test_a_tool_that_is_off_is_not_allowed_by_mode() -> None:
    approve = approver({"bash": "off", "write_file": "allow"}, person)
    assert await approve(request("bash")) == Approval(
        "deny", by="terminal", reason="asked about bash"
    )


async def test_each_tool_is_approved_by_its_own_mode() -> None:
    approve = approver({"bash": "allow", "write_file": "ask"}, person)
    assert approve is not None
    assert await approve(request("bash")) == Approval("allow", by="mode")
    assert await approve(request("write_file")) == Approval(
        "deny", by="terminal", reason="asked about write_file"
    )


# ---- the settings a resumed session goes on with ----

RECORDED = SessionSettings(
    session_id="s-1",
    workspace="/work",
    llm="nim",
    model="recorded-model",
    bash="allow",
    write="off",
    max_steps=7,
    task_list="20261216-101530-s-1",
)
CONFIG = Config(nim_model="configured-model", bash="ask", write="ask", max_steps=20)


def test_resuming_keeps_the_recorded_settings_not_the_configured_ones() -> None:
    assert resumed_settings(RECORDED, CONFIG) == RECORDED


def test_what_is_asked_for_changes_them() -> None:
    got = resumed_settings(RECORDED, CONFIG, bash="ask", write="allow", max_steps=3, model="m")
    assert got == RECORDED.model_copy(
        update={"bash": "ask", "write": "allow", "max_steps": 3, "model": "m"}
    )


def test_a_model_is_kept_only_with_its_llm() -> None:
    assert resumed_settings(RECORDED, CONFIG, llm="nim").model == "recorded-model"
    assert resumed_settings(RECORDED, CONFIG, llm="echo").model is None
    echo = RECORDED.model_copy(update={"llm": "echo", "model": None})
    assert resumed_settings(echo, CONFIG, llm="nim").model == "configured-model"
    assert resumed_settings(RECORDED, CONFIG, model="").model == "configured-model"

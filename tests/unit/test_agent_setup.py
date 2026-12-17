"""What a session is built from: its task list, its tools and its system prompt."""

from pathlib import Path

import pytest
from pydantic import BaseModel, SecretStr

from hare_code.agent.events import SessionSettings
from hare_code.agent.memory import Memory
from hare_code.agent.openai_chat import OpenAIChatLLM
from hare_code.agent.policy import DEFAULT_RULES, Policy, Rule, Ruling
from hare_code.agent.tools import Tool, ToolContext
from hare_code.agent_setup import (
    MEMORY_PROMPT,
    SYSTEM_PROMPT,
    TASKS_PROMPT,
    WRITE_PROMPT,
    compactor,
    load_memory,
    load_rules,
    make_llm,
    policy,
    resumed_settings,
    session_tools,
    system_prompt,
    task_store,
)
from hare_code.config import Config, ConfigError, ToolMode


class _NoInput(BaseModel):
    pass


async def _nothing(_: _NoInput, __: ToolContext) -> str:
    return ""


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


def test_memory_follows_the_fixed_prompt(tmp_path: Path) -> None:
    (tmp_path / "HARE.md").write_text("run tests with make verify\n")
    memory = Memory.load(instructions=None, memory_dir=None, workspace=tmp_path)
    assert system_prompt(tasks=True, memory=memory) == (
        f"{SYSTEM_PROMPT}\n\n{TASKS_PROMPT}\n\n{memory.render()}"
    )


def test_nothing_to_remember_leaves_the_prompt_as_it_was(tmp_path: Path) -> None:
    memory = Memory.load(instructions=None, memory_dir=None, workspace=tmp_path)
    assert system_prompt(tasks=False, memory=memory) == SYSTEM_PROMPT


def test_load_memory_reads_the_users_instructions_and_the_workspaces(tmp_path: Path) -> None:
    mine = tmp_path / "mine.md"
    mine.write_text("answer briefly\n")
    workspace = tmp_path / "work"
    workspace.mkdir()
    memory = load_memory(mine, None, workspace, DEFAULT_RULES)
    assert [(s.layer, s.path) for s in memory.sources] == [
        ("global", mine),
        ("project", workspace / "HARE.md"),
    ]
    assert "answer briefly" in memory.render()
    assert memory.root is None  # HARE_MEMORY_DIR is off


def test_load_memory_goes_by_the_rules(tmp_path: Path) -> None:
    (tmp_path / "HARE.md").write_text("from the repo\n")
    rules = (*DEFAULT_RULES, Rule("deny", "read_file", "HARE.md"))
    memory = load_memory(None, None, tmp_path, rules)
    assert memory.render() == ""


def test_memory_tools_and_their_prompt_only_with_a_memory_directory(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    memory = load_memory(None, tmp_path / "memory", workspace, DEFAULT_RULES)
    assert memory.root == tmp_path / "memory"
    with_memory = session_tools(ToolContext(workspace, memory=memory))
    assert [t.name for t in with_memory] == ["read_file", "list_dir", "memory_read", "memory_write"]
    prompt = system_prompt(tasks=False, memory=memory)
    assert prompt == f"{SYSTEM_PROMPT}\n\n{MEMORY_PROMPT}\n\n{memory.render()}"
    assert "memory_write" in MEMORY_PROMPT

    without = load_memory(None, None, workspace, DEFAULT_RULES)
    assert [t.name for t in session_tools(ToolContext(workspace, memory=without))] == [
        "read_file",
        "list_dir",
    ]
    assert MEMORY_PROMPT not in system_prompt(tasks=False, memory=without)


def test_write_file_only_when_writing_is_on(tmp_path: Path) -> None:
    tools = session_tools(ToolContext(tmp_path), write=True)
    assert [t.name for t in tools] == ["read_file", "list_dir", "write_file"]
    assert system_prompt(tasks=False, write=True) == f"{SYSTEM_PROMPT}\n\n{WRITE_PROMPT}"
    assert "mode=append" in WRITE_PROMPT


# ---- what each session's Policy goes by (docs/design/tool-policy.md)


def ruling(policy_: Policy, name: str) -> Ruling:
    tool = Tool(name, "d", _NoInput, _nothing)  # undeclared: needs approval
    return policy_.decide(tool, None, "{}")


@pytest.mark.parametrize(
    "modes",
    [
        {"bash": "off", "write_file": "off"},
        {"bash": "ask", "write_file": "off"},
        {"bash": "ask", "write_file": "ask"},
    ],
)
def test_the_person_is_asked_when_no_tool_is_allowed(modes: dict[str, ToolMode]) -> None:
    built = policy(DEFAULT_RULES, modes)
    assert ruling(built, "bash") == Ruling("ask")
    assert ruling(built, "write_file") == Ruling("ask")


def test_each_tool_is_allowed_by_its_own_mode() -> None:
    built = policy(DEFAULT_RULES, {"bash": "allow", "write_file": "ask"})
    assert ruling(built, "bash") == Ruling("allow", "mode")
    assert ruling(built, "write_file") == Ruling("ask")


@pytest.mark.parametrize(
    "modes",
    [
        {"bash": "allow", "write_file": "allow"},
        {"bash": "off", "write_file": "off"},
    ],
)
def test_a_tool_with_no_mode_of_its_own_is_asked_about(modes: dict[str, ToolMode]) -> None:
    # Such as one that does not declare its effect (docs/design/tool-safety.md 6.2).
    assert ruling(policy(DEFAULT_RULES, modes), "plugin_x") == Ruling("ask")


def test_a_tool_that_is_off_is_not_allowed_by_mode() -> None:
    built = policy(DEFAULT_RULES, {"bash": "off", "write_file": "allow"})
    assert ruling(built, "bash") == Ruling("ask")


def test_each_session_remembers_its_own_allows() -> None:
    first = policy(DEFAULT_RULES, {})
    first.remember("bash", "{}")
    assert ruling(first, "bash") == Ruling("allow", "session")
    assert ruling(policy(DEFAULT_RULES, {}), "bash") == Ruling("ask")


# ---- the rules file (HARE_RULES)


def test_no_rules_file_setting_means_the_built_in_rules() -> None:
    assert load_rules(Config(rules=None)) == DEFAULT_RULES


def test_a_missing_rules_file_means_the_built_in_rules(tmp_path: Path) -> None:
    assert load_rules(Config(rules=tmp_path / "none.toml")) == DEFAULT_RULES


def test_the_rules_file_adds_to_the_built_in_rules(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(
        'deny = ["bash(git push --force*)"]\nallow = ["bash(git status)", "task_create"]\n'
    )
    assert load_rules(Config(rules=path)) == (
        *DEFAULT_RULES,
        Rule("deny", "bash", "git push --force*"),
        Rule("allow", "bash", "git status"),
        Rule("allow", "task_create"),
    )


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (
            'allow = ["bash(git status)", "bash(git diff *"]',
            "allow[1]: 'bash(git diff *': missing \")\"",
        ),
        ('deny = ["bash()"]', "deny[0]: 'bash()': the pattern is empty"),
        ('deny = "bash"', "deny must be a list of strings"),
        ("allow = [1]", "allow must be a list of strings"),
        ('alow = ["bash"]', "unknown keys ['alow']"),
        ("allow = [", "not valid TOML"),
    ],
)
def test_a_wrong_rules_file_names_what_is_wrong(tmp_path: Path, text: str, error: str) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(text)
    with pytest.raises(ConfigError) as caught:
        load_rules(Config(rules=path))
    assert str(caught.value).startswith(f"HARE_RULES={path}: ")
    assert error in str(caught.value)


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


def test_compaction_comes_from_the_context_size() -> None:
    made = compactor(Config(context_tokens=32_000, nim_max_tokens=8192))
    assert made is not None
    assert (made.budget.context_tokens, made.budget.reply_tokens) == (32_000, 8192)
    assert compactor(Config(context_tokens=0)) is None

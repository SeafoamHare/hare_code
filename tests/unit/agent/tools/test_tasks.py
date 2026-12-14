"""The four task tools through the registry: what the model sends, and what it reads back."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools import ToolContext, ToolRegistry, default_tools, task_tools
from hare_code.agent.tools.tasks import TASK_CREATE, TASK_GET, TASK_LIST, TASK_UPDATE

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(tmp_path / "tasks", clock=lambda: NOW)


@pytest.fixture
def registry(tmp_path: Path, store: TaskStore) -> ToolRegistry:
    return ToolRegistry(task_tools(), ToolContext(tmp_path, tasks=store))


async def call(registry: ToolRegistry, name: str, **tool_input: JsonValue) -> ToolResultBlock:
    return await registry.run(ToolUseBlock(id="t1", name=name, input=tool_input))


async def ok(registry: ToolRegistry, name: str, **tool_input: JsonValue) -> str:
    result = await call(registry, name, **tool_input)
    assert not result.is_error, result.content
    return result.content


async def error(registry: ToolRegistry, name: str, **tool_input: JsonValue) -> str:
    result = await call(registry, name, **tool_input)
    assert result.is_error, result.content
    return result.content


async def three_steps(registry: ToolRegistry) -> None:
    await ok(registry, "task_create", subject="Read README")
    await ok(registry, "task_create", subject="Read RUNBOOK")
    await ok(registry, "task_create", subject="Draft the section", blocked_by=[1, 2])


# ---- the set of tools ------------------------------------------------------------------------


def test_task_tools_are_separate_from_the_defaults() -> None:
    assert task_tools() == (TASK_CREATE, TASK_GET, TASK_UPDATE, TASK_LIST)
    assert not set(task_tools()) & set(default_tools())


def test_only_get_and_list_are_read_only() -> None:
    assert [t.read_only for t in task_tools()] == [False, True, False, True]


def test_schemas_have_no_refs() -> None:
    # Some OpenAI-compatible endpoints mishandle $ref; read_file has none either.
    for tool in task_tools():
        assert "$ref" not in json.dumps(tool.spec().input_schema), tool.name


async def test_without_a_store_the_tools_say_so(tmp_path: Path) -> None:
    registry = ToolRegistry(task_tools(), ToolContext(tmp_path))
    assert await error(registry, "task_list") == "the task list is not available in this session"


# ---- task_create -----------------------------------------------------------------------------


async def test_create(registry: ToolRegistry) -> None:
    assert (
        await ok(registry, "task_create", subject="Read README") == "Created task #1: Read README"
    )


async def test_create_names_its_blockers(registry: ToolRegistry) -> None:
    await ok(registry, "task_create", subject="One")
    await ok(registry, "task_create", subject="Two")
    got = await ok(registry, "task_create", subject="Three", blocked_by=["#2", 1])
    assert got == "Created task #3: Three (blocked by #1, #2)"


async def test_create_refused_by_a_rule(registry: ToolRegistry) -> None:
    got = await error(registry, "task_create", subject="One", blocked_by=[7])
    assert got == "task #7 does not exist"


async def test_subject_is_required(registry: ToolRegistry) -> None:
    got = await error(registry, "task_create", subject="")
    assert got.startswith("invalid input for task_create: subject: ")


# ---- ids, as models write them ---------------------------------------------------------------


@pytest.mark.parametrize("written", [1, "1", "#1", " #1 "])
async def test_id_can_be_a_number_or_carry_a_hash(
    registry: ToolRegistry, written: JsonValue
) -> None:
    await ok(registry, "task_create", subject="One")
    assert (await ok(registry, "task_get", id=written)).startswith("#1 One\n")


@pytest.mark.parametrize("written", [0, "x", "#", True, 1.5])
async def test_bad_id_is_invalid_input(registry: ToolRegistry, written: JsonValue) -> None:
    got = await error(registry, "task_get", id=written)
    assert got.startswith("invalid input for task_get: id: ")


# ---- task_get --------------------------------------------------------------------------------


async def test_get_shows_both_directions(registry: ToolRegistry) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=1, status="completed")
    await ok(registry, "task_update", id=2, description="Look for the config section.")
    assert await ok(registry, "task_get", id=2) == (
        "#2 Read RUNBOOK\n"
        "status: pending\n"
        "blocked by: none\n"
        "blocks: #3 (pending)\n"
        "\n"
        "Look for the config section."
    )
    assert await ok(registry, "task_get", id=3) == (
        "#3 Draft the section\n"
        "status: pending\n"
        "blocked by: #1 (completed), #2 (pending)\n"
        "blocks: none"
    )


async def test_get_unknown(registry: ToolRegistry) -> None:
    assert await error(registry, "task_get", id=9) == "task #9 does not exist"


# ---- task_update -----------------------------------------------------------------------------


async def test_update_reports_the_new_state(registry: ToolRegistry) -> None:
    await ok(registry, "task_create", subject="One")
    got = await ok(registry, "task_update", id=1, status="in_progress")
    assert got == "Updated task #1: [in_progress] One"


async def test_update_names_what_it_unblocked(registry: ToolRegistry) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=1, status="completed")
    got = await ok(registry, "task_update", id=2, status="completed")
    assert got == "Updated task #2: [completed] Read RUNBOOK\nNow unblocked: #3 Draft the section"


async def test_update_refused_by_a_rule(registry: ToolRegistry) -> None:
    await three_steps(registry)
    got = await error(registry, "task_update", id=3, status="in_progress")
    assert got == (
        "#3 cannot be started: it is blocked by #1 (pending), #2 (pending)\n"
        "Ready to start: #1 Read README, #2 Read RUNBOOK"
    )


async def test_update_changes_blockers(registry: ToolRegistry, store: TaskStore) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=3, remove_blocked_by=["#2"])
    await ok(registry, "task_update", id=2, add_blocked_by=[1])
    assert [t.blocked_by for t in await store.list_tasks()] == [(), ("1",), ("1",)]


async def test_update_shows_every_removed_blocker(registry: ToolRegistry) -> None:
    await three_steps(registry)
    got = await ok(registry, "task_update", id=3, status="in_progress", remove_blocked_by=[1, 2])
    assert got.splitlines() == [
        "Updated task #3: [in_progress] Draft the section",
        "Removed blocker #1 (pending) from #3",
        "Removed blocker #2 (pending) from #3",
    ]


async def test_removal_comes_before_what_it_unblocked(registry: ToolRegistry) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=1, status="completed")
    got = await ok(registry, "task_update", id=3, remove_blocked_by=[2])
    assert got.splitlines() == [
        "Updated task #3: [pending] Draft the section",
        "Removed blocker #2 (pending) from #3",
        "Now unblocked: #3 Draft the section",
    ]


async def test_update_needs_a_change(registry: ToolRegistry) -> None:
    await ok(registry, "task_create", subject="One")
    got = await error(registry, "task_update", id=1)
    assert got.startswith("nothing to update: give status")


async def test_update_rejects_unknown_status(registry: ToolRegistry) -> None:
    await ok(registry, "task_create", subject="One")
    got = await error(registry, "task_update", id=1, status="done")
    assert got.startswith("invalid input for task_update: status: ")


# ---- task_list -------------------------------------------------------------------------------


async def test_empty_list(registry: ToolRegistry) -> None:
    assert await ok(registry, "task_list") == "(no tasks)"


async def test_list_shows_open_blockers_only(registry: ToolRegistry) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=1, status="completed")
    await ok(registry, "task_update", id=2, status="in_progress")
    assert (await ok(registry, "task_list")).splitlines() == [
        "#1 [completed]   Read README",
        "#2 [in_progress] Read RUNBOOK",
        "#3 [pending]     Draft the section (blocked by #2)",
    ]


async def test_list_by_status(registry: ToolRegistry) -> None:
    await three_steps(registry)
    await ok(registry, "task_update", id=1, status="completed")
    assert await ok(registry, "task_list", status="completed") == "#1 [completed]   Read README"
    assert await ok(registry, "task_list", status="in_progress") == "(no in_progress tasks)"


async def test_broken_file_reaches_the_model(registry: ToolRegistry, store: TaskStore) -> None:
    await ok(registry, "task_create", subject="One")
    (store.directory / "1.json").write_text("{")
    got = await error(registry, "task_list")
    assert got.startswith("cannot read ") and "1.json" in got

"""memory_read and memory_write through the registry (docs/design/memory.md 5)."""

import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.memory import Memory, project_key
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Policy, Rule
from hare_code.agent.tools import ToolContext, ToolRegistry, memory_tools
from hare_code.agent.tools.memory import GLOBAL_WARNING, MEMORY_FILE_MAX_BYTES


class Approver:
    """Answers `decision` to every request and remembers them; `before` runs while the
    person is "deciding", to change the file meanwhile."""

    def __init__(self, before: Callable[[], object] = lambda: None) -> None:
        self.asked: list[ApprovalRequest] = []
        self.decision = Approval("allow", by="terminal")
        self._before = before

    async def __call__(self, request: ApprovalRequest) -> Approval:
        self.asked.append(request)
        self._before()
        return self.decision


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work" / "app"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".hare" / "memory"


@pytest.fixture
def approver() -> Approver:
    return Approver()


def context(
    workspace: Path, root: Path, approver: Approver, policy: Policy | None = None
) -> ToolContext:
    memory = Memory.load(instructions=None, memory_dir=root, workspace=workspace)
    return ToolContext(workspace, approver=approver, memory=memory, policy=policy or Policy())


@pytest.fixture
def registry(workspace: Path, root: Path, approver: Approver) -> ToolRegistry:
    return ToolRegistry(memory_tools(), context(workspace, root, approver))


def project(workspace: Path, root: Path) -> Path:
    return root / "projects" / project_key(workspace)


async def call(registry: ToolRegistry, name: str, **fields: JsonValue) -> ToolResultBlock:
    if name == "memory_write":
        fields.setdefault("description", "remember it")
    return await registry.run(ToolUseBlock(id="t1", name=name, input=fields))


async def create(registry: ToolRegistry, path: str, content: str) -> ToolResultBlock:
    return await call(registry, "memory_write", path=path, command="create", content=content)


def error(result: ToolResultBlock) -> str:
    assert result.is_error, result.content
    return result.content


# ---- paths (memory.md 5.1)


@pytest.mark.parametrize(
    "path",
    [
        "../secrets.md",
        "project/../../x.md",
        "/etc/passwd",
        "other/notes.md",
        "project/notes.txt",
        "project/a/b/c.md",
        "project/Notes.md",
        "project/notes/MEMORY.md",
        "project/my notes.md",
        "project/.hidden.md",
        "project",
    ],
)
async def test_a_path_outside_the_rules_is_refused(registry: ToolRegistry, path: str) -> None:
    message = error(await create(registry, path, "x"))
    assert "global/ or project/" in message


async def test_project_is_this_workspaces_directory(
    registry: ToolRegistry, workspace: Path, root: Path
) -> None:
    result = await create(registry, "project/testing.md", "use make verify\n")
    assert not result.is_error, result.content
    assert (project(workspace, root) / "testing.md").read_text() == "use make verify\n"


async def test_global_is_shared_by_every_project(registry: ToolRegistry, root: Path) -> None:
    await create(registry, "global/preferences.md", "short answers\n")
    assert (root / "global" / "preferences.md").read_text() == "short answers\n"


async def test_files_and_directories_are_private(
    registry: ToolRegistry, workspace: Path, root: Path
) -> None:
    await create(registry, "project/notes/ci.md", "slow on mondays\n")
    made = [root, root / "projects", project(workspace, root), project(workspace, root) / "notes"]
    assert [stat.S_IMODE(d.stat().st_mode) for d in made] == [0o700] * 4
    written = project(workspace, root) / "notes" / "ci.md"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600


async def test_a_memory_root_reached_through_a_link_is_still_made_private(
    workspace: Path, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    root = tmp_path / "linked" / "memory"
    registry = ToolRegistry(memory_tools(), context(workspace, root, Approver()))
    assert not (await create(registry, "global/a.md", "x\n")).is_error
    assert stat.S_IMODE((real / "memory").stat().st_mode) == 0o700


async def test_a_link_out_of_the_memory_directory_is_refused(
    registry: ToolRegistry, workspace: Path, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("not memory\n")
    (root / "global").mkdir(parents=True)
    (root / "global" / "link.md").symlink_to(outside)
    assert "outside the memory directory" in error(
        await call(registry, "memory_read", path="global/link.md")
    )
    assert "outside the memory directory" in error(
        await create(registry, "global/link.md", "overwritten")
    )
    assert outside.read_text() == "not memory\n"


# ---- memory_read


async def test_read_returns_the_file_as_it_is(registry: ToolRegistry) -> None:
    await create(registry, "project/testing.md", "line one\nline two\n")
    result = await call(registry, "memory_read", path="project/testing.md")
    assert result == ToolResultBlock(tool_use_id="t1", content="line one\nline two\n")


async def test_reading_a_directory_lists_its_files(registry: ToolRegistry) -> None:
    await create(registry, "project/MEMORY.md", "- testing.md\n")
    await create(registry, "project/notes/ci.md", "x\n")
    result = await call(registry, "memory_read", path="project")
    assert result.content == "project/MEMORY.md  13 bytes\nproject/notes/ci.md  2 bytes"


async def test_an_empty_layer_says_so(registry: ToolRegistry) -> None:
    result = await call(registry, "memory_read", path="global/")
    assert result.content == "global/ is empty"


async def test_a_missing_file_says_how_to_look(registry: ToolRegistry) -> None:
    assert error(await call(registry, "memory_read", path="project/nope.md")) == (
        "not found: project/nope.md. memory_read project lists what there is"
    )


async def test_reading_asks_no_one(registry: ToolRegistry, approver: Approver) -> None:
    await call(registry, "memory_read", path="global")
    assert approver.asked == []


# ---- memory_write


async def test_create_is_asked_with_a_diff(registry: ToolRegistry, approver: Approver) -> None:
    result = await create(registry, "project/testing.md", "use make verify\n")
    assert result.content == (
        "created project/testing.md: 1 lines. List it in project/MEMORY.md if it is not there"
    )
    (asked,) = approver.asked
    assert (asked.tool, asked.command, asked.description) == (
        "memory_write",
        "create memory project/testing.md",
        "remember it",
    )
    assert asked.diff == ("--- /dev/null\n+++ project/testing.md\n@@ -0,0 +1 @@\n+use make verify")
    assert asked.warnings == ()


async def test_writing_the_index_does_not_ask_to_list_itself(registry: ToolRegistry) -> None:
    result = await create(registry, "project/MEMORY.md", "- testing.md: tests\n")
    assert result.content == "created project/MEMORY.md: 1 lines"


async def test_create_replaces_a_whole_file(registry: ToolRegistry, approver: Approver) -> None:
    await create(registry, "project/testing.md", "old\n")
    result = await create(registry, "project/testing.md", "new\n")
    assert result.content == "replaced project/testing.md: 1 lines -> 1 lines"
    assert approver.asked[1].diff is not None and "-old\n+new" in approver.asked[1].diff


async def test_a_global_write_warns_that_every_project_sees_it(
    registry: ToolRegistry, approver: Approver
) -> None:
    await create(registry, "global/preferences.md", "short answers\n")
    assert approver.asked[0].warnings == (GLOBAL_WARNING,)


async def test_str_replace_changes_exactly_one_occurrence(
    registry: ToolRegistry, workspace: Path, root: Path
) -> None:
    await create(registry, "project/testing.md", "use pytest\nfast\n")
    result = await call(
        registry,
        "memory_write",
        path="project/testing.md",
        command="str_replace",
        old="use pytest",
        new="use make verify",
    )
    assert result.content == "replaced 1 occurrence in project/testing.md"
    assert (project(workspace, root) / "testing.md").read_text() == "use make verify\nfast\n"


@pytest.mark.parametrize(("text", "found"), [("a\nb\n", "not found"), ("x\nx\n", "2 times")])
async def test_str_replace_needs_exactly_one_occurrence(
    registry: ToolRegistry, approver: Approver, text: str, found: str
) -> None:
    await create(registry, "project/testing.md", text)
    message = error(
        await call(
            registry,
            "memory_write",
            path="project/testing.md",
            command="str_replace",
            old="x",
            new="y",
        )
    )
    assert found in message
    assert len(approver.asked) == 1  # only the create: a call that cannot succeed asks no one


async def test_str_replace_on_a_missing_file(registry: ToolRegistry) -> None:
    message = error(
        await call(
            registry, "memory_write", path="project/a.md", command="str_replace", old="x", new="y"
        )
    )
    assert message.startswith("not found: project/a.md")


async def test_delete_removes_the_file(
    registry: ToolRegistry, approver: Approver, workspace: Path, root: Path
) -> None:
    await create(registry, "project/old.md", "stale\n")
    result = await call(registry, "memory_write", path="project/old.md", command="delete")
    assert result.content == (
        "deleted project/old.md. Take it out of project/MEMORY.md if it is listed there"
    )
    assert not (project(workspace, root) / "old.md").exists()
    assert approver.asked[1].command == "delete memory project/old.md"
    assert approver.asked[1].diff == "--- project/old.md\n+++ /dev/null\n@@ -1 +0,0 @@\n-stale"


@pytest.mark.parametrize(
    "fields",
    [
        {"command": "create"},  # no content
        {"command": "str_replace", "old": "x"},  # no new
        {"command": "str_replace", "new": "y"},  # no old
        {"command": "str_replace", "old": "", "new": "y"},
        {"command": "delete", "content": "x"},
        {"command": "move"},
    ],
)
async def test_each_command_takes_its_own_fields(
    registry: ToolRegistry, fields: dict[str, JsonValue]
) -> None:
    assert error(await call(registry, "memory_write", path="project/a.md", **fields))


async def test_a_file_has_a_size_limit(registry: ToolRegistry, approver: Approver) -> None:
    message = error(await create(registry, "project/big.md", "x" * (MEMORY_FILE_MAX_BYTES + 1)))
    assert f"at most {MEMORY_FILE_MAX_BYTES} bytes" in message
    assert approver.asked == []


async def test_a_file_changed_while_waiting_is_not_written(workspace: Path, root: Path) -> None:
    target = project(workspace, root) / "testing.md"
    first = ToolRegistry(memory_tools(), context(workspace, root, Approver()))
    await create(first, "project/testing.md", "one\n")
    meanwhile = Approver(before=lambda: target.write_text("another session wrote this\n"))
    registry = ToolRegistry(memory_tools(), context(workspace, root, meanwhile))
    message = error(await create(registry, "project/testing.md", "two\n"))
    assert "changed while waiting for approval; nothing was written" in message
    assert target.read_text() == "another session wrote this\n"


async def test_a_denied_write_changes_nothing(
    registry: ToolRegistry, approver: Approver, root: Path
) -> None:
    approver.decision = Approval("deny", by="terminal", reason="not that")
    assert "not that" in error(await create(registry, "global/preferences.md", "x\n"))
    assert not (root / "global" / "preferences.md").exists()


# ---- rules (memory.md 5.5)


async def test_rules_match_the_memory_path(workspace: Path, root: Path) -> None:
    approver = Approver()
    policy = Policy(
        (Rule("allow", "memory_write", "project/**"), Rule("deny", "memory_write", "global/**"))
    )
    registry = ToolRegistry(memory_tools(), context(workspace, root, approver, policy))

    allowed = await create(registry, "project/testing.md", "x\n")
    denied = await create(registry, "global/preferences.md", "x\n")

    assert not allowed.is_error
    assert "denied by rule memory_write(global/**)" in denied.content
    assert approver.asked == []  # the allow rule answered; the deny rule refused first
    assert not (root / "global").exists()


# ---- a session without memory


async def test_without_a_memory_directory_the_tools_refuse(workspace: Path) -> None:
    memory = Memory.load(instructions=None, memory_dir=None, workspace=workspace)
    registry = ToolRegistry(memory_tools(), ToolContext(workspace, memory=memory))
    assert error(await call(registry, "memory_read", path="global")) == (
        "this session has no memory"
    )

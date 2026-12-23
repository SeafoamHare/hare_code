"""list_dir through the registry: the line format, order, limits, and every error the model sees."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.messages import ToolUseBlock
from hare_code.agent.policy import Subject
from hare_code.agent.tools import LIST_DIR, ToolContext, ToolRegistry, default_tools
from hare_code.agent.tools.list_dir import MAX_DEPTH, MAX_ENTRIES


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def registry(workspace: Path, placed: Callable[[ToolContext], ToolContext]) -> ToolRegistry:
    return ToolRegistry([LIST_DIR], placed(ToolContext(workspace)))


async def ls(registry: ToolRegistry, **tool_input: JsonValue) -> str:
    result = await registry.run(ToolUseBlock(id="t1", name="list_dir", input=tool_input))
    assert not result.is_error, result.content
    return result.content


async def ls_error(registry: ToolRegistry, **tool_input: JsonValue) -> str:
    result = await registry.run(ToolUseBlock(id="t1", name="list_dir", input=tool_input))
    assert result.is_error, result.content
    return result.content


def make(workspace: Path, *paths: str) -> None:
    """Directories end in "/"; a file's content is its own name, so its size is known."""
    for path in paths:
        full = workspace / path
        if path.endswith("/"):
            full.mkdir(parents=True, exist_ok=True)
        else:
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(path)


def test_is_a_default_read_only_tool_that_needs_no_approval() -> None:
    assert LIST_DIR in default_tools()
    assert LIST_DIR.read_only
    assert not LIST_DIR.needs_approval


async def test_one_level_by_default(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, "b.txt", "a.md", "src/x.py", "docs/")
    assert await ls(registry) == "a.md  4\nb.txt  5\ndocs/\nsrc/"


async def test_paths_are_relative_to_the_workspace(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, "src/pkg/mod.py")
    assert await ls(registry, path="src/pkg") == "src/pkg/mod.py  14"
    assert await ls(registry, path="./src/../src") == "src/pkg/"


async def test_depth_goes_deeper_and_keeps_each_directory_before_its_entries(
    registry: ToolRegistry, workspace: Path
) -> None:
    make(workspace, "src/a/deep/x.py", "src/b.py", "top.py")
    assert (await ls(registry, depth=2)).splitlines() == [
        "src/",
        "src/a/",
        "src/b.py  8",
        "top.py  6",
    ]
    assert (await ls(registry, depth=MAX_DEPTH)).splitlines() == [
        "src/",
        "src/a/",
        "src/a/deep/",
        "src/a/deep/x.py  15",
        "src/b.py  8",
        "top.py  6",
    ]


async def test_listing_twice_gives_the_same_result(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, *(f"d{n}/f{m}.txt" for n in range(5) for m in range(5)))
    assert await ls(registry, depth=2) == await ls(registry, depth=2)


async def test_generated_directories_are_named_not_entered(
    registry: ToolRegistry, workspace: Path
) -> None:
    make(workspace, ".git/HEAD", "node_modules/x/index.js", "src/__pycache__/a.pyc", "src/a.py")
    assert (await ls(registry, depth=3)).splitlines() == [
        ".git/  (not listed)",
        "node_modules/  (not listed)",
        "src/",
        "src/__pycache__/  (not listed)",
        "src/a.py  8",
    ]
    assert await ls(registry, path="node_modules") == "node_modules/x/"  # asked for by name


async def test_hidden_files_are_listed(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, ".env.example", ".github/")
    assert await ls(registry) == ".env.example  12\n.github/"


async def test_symlinks_are_shown_not_followed(
    registry: ToolRegistry, workspace: Path, tmp_path: Path
) -> None:
    make(workspace, "docs/x.md")
    (workspace / "inside").symlink_to("docs")
    (workspace / "outside").symlink_to(tmp_path)
    assert (await ls(registry, depth=2)).splitlines() == [
        "docs/",
        "docs/x.md  9",
        "inside -> docs",
        f"outside -> {tmp_path} (outside the workspace)",
    ]


async def test_too_many_entries_says_how_many_more(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, *(f"f{n:04}" for n in range(MAX_ENTRIES + 37)))
    lines = (await ls(registry)).splitlines()
    assert len(lines) == MAX_ENTRIES + 1
    assert lines[-2] == f"f{MAX_ENTRIES - 1:04}  5"
    assert lines[-1] == (
        f"[{MAX_ENTRIES} entries shown; 37 more not shown. "
        "List a subdirectory, or use a smaller depth.]"
    )


async def test_an_empty_directory(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, "empty/")
    assert await ls(registry, path="empty") == "(empty directory)"


async def test_a_special_file_is_named(registry: ToolRegistry, workspace: Path) -> None:
    os.mkfifo(workspace / "pipe")
    assert await ls(registry) == "pipe  (not a regular file)"


async def test_an_unreadable_subdirectory_is_named(registry: ToolRegistry, workspace: Path) -> None:
    make(workspace, "locked/secret.txt")
    (workspace / "locked").chmod(0)
    try:
        assert await ls(registry, depth=2) == "locked/  (cannot read: permission denied)"
        assert await ls_error(registry, path="locked") == "cannot read locked: permission denied"
    finally:
        (workspace / "locked").chmod(0o755)


@pytest.mark.parametrize(
    ("tool_input", "error"),
    [
        ({"path": "missing"}, "directory not found: missing"),
        ({"path": "a.txt"}, "a.txt is a file, not a directory: read it with read_file"),
        ({"path": "../"}, "path is outside the workspace: ../"),
    ],
)
async def test_errors(
    registry: ToolRegistry, workspace: Path, tool_input: dict[str, JsonValue], error: str
) -> None:
    make(workspace, "a.txt")
    assert await ls_error(registry, **tool_input) == error


@pytest.mark.parametrize("depth", [0, MAX_DEPTH + 1])
async def test_depth_out_of_range_is_invalid_input(registry: ToolRegistry, depth: int) -> None:
    assert "invalid input for list_dir: depth" in await ls_error(registry, depth=depth)


@pytest.mark.parametrize(("given", "subject"), [(".", "."), ("src/..", "."), ("./src", "src")])
async def test_the_subject_is_the_directory_relative_to_the_workspace(
    tmp_path: Path, given: str, subject: str
) -> None:
    (tmp_path / "src").mkdir()
    assert LIST_DIR.subject is not None
    args = LIST_DIR.params_model.model_validate({"path": given})
    assert await LIST_DIR.subject(args, ToolContext(tmp_path)) == Subject(subject, "path")

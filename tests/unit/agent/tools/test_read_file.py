"""read_file through the registry: the page format, paging, and every error the model can see."""

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Subject
from hare_code.agent.tools import (
    MAX_RESULT_CHARS,
    READ_FILE,
    ToolContext,
    ToolRegistry,
    default_tools,
)
from hare_code.agent.tools.read_file import MAX_LINE_CHARS


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def registry(workspace: Path, placed: Callable[[ToolContext], ToolContext]) -> ToolRegistry:
    return ToolRegistry([READ_FILE], placed(ToolContext(workspace)))


async def read(registry: ToolRegistry, **tool_input: JsonValue) -> ToolResultBlock:
    block = ToolUseBlock(id="t1", name="read_file", input=tool_input)
    return await registry.run(block)


def write_lines(path: Path, count: int) -> None:
    path.write_text("".join(f"line {n}\n" for n in range(1, count + 1)))


def test_is_a_default_read_only_tool() -> None:
    assert READ_FILE in default_tools()
    assert READ_FILE.read_only


async def test_small_file_is_numbered(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.txt").write_text("first\n\nthird")  # no newline at the end
    got = await read(registry, path="a.txt")
    assert got == ToolResultBlock(
        tool_use_id="t1", content="     1\tfirst\n     2\t\n     3\tthird"
    )


async def test_page_ends_with_how_to_continue(registry: ToolRegistry, workspace: Path) -> None:
    write_lines(workspace / "a.txt", 10)
    got = await read(registry, path="a.txt", limit=3)
    assert got.content.splitlines() == [
        "     1\tline 1",
        "     2\tline 2",
        "     3\tline 3",
        "[lines 1-3 shown; more follow. Call read_file with offset=4 to continue.]",
    ]


async def test_offset_continues_from_the_hint(registry: ToolRegistry, workspace: Path) -> None:
    write_lines(workspace / "a.txt", 10)
    got = await read(registry, path="a.txt", offset=8, limit=3)
    assert got.content.splitlines() == ["     8\tline 8", "     9\tline 9", "    10\tline 10"]


async def test_last_page_that_exactly_fits_has_no_hint(
    registry: ToolRegistry, workspace: Path
) -> None:
    write_lines(workspace / "a.txt", 3)
    got = await read(registry, path="a.txt", limit=3)
    assert "more follow" not in got.content


def write_wide(path: Path, count: int, width: int = 80) -> None:
    """count lines of `width` characters, each ending in its own number."""
    path.write_text("".join(f"{'x' * (width - 10)}{n:>10}\n" for n in range(1, count + 1)))


async def test_a_page_stops_at_a_whole_line_within_the_registrys_cap(
    registry: ToolRegistry, workspace: Path
) -> None:
    # 3000 lines of 80 characters: 2000 of them would be far past MAX_RESULT_CHARS, and the
    # registry would cut the page mid-line and drop its hint. read_file stops first.
    write_wide(workspace / "big.py", 3000)
    got = await read(registry, path="big.py")
    assert not got.is_error
    assert len(got.content) <= MAX_RESULT_CHARS
    assert "output truncated" not in got.content
    *lines, hint = got.content.splitlines()
    last = len(lines)
    assert 1 < last < 2000
    assert lines[-1] == f"{last:>6}\t{'x' * 70}{last:>10}"  # whole
    assert hint == (
        f"[lines 1-{last} shown; more follow. Call read_file with offset={last + 1} to continue.]"
    )


async def test_the_next_page_goes_on_from_the_hint(registry: ToolRegistry, workspace: Path) -> None:
    write_wide(workspace / "big.py", 3000)
    first = (await read(registry, path="big.py")).content
    offset = int(first.rsplit("offset=", 1)[1].split()[0])
    second = await read(registry, path="big.py", offset=offset)
    assert second.content.startswith(f"{offset:>6}\t")


async def test_even_the_widest_page_never_reaches_the_cap(
    registry: ToolRegistry, workspace: Path
) -> None:
    write_wide(workspace / "wide.txt", 2000, width=MAX_LINE_CHARS)
    got = await read(registry, path="wide.txt")
    assert len(got.content) <= MAX_RESULT_CHARS
    assert "output truncated" not in got.content
    assert got.content.endswith("to continue.]")


async def test_long_line_is_truncated(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "min.js").write_text("x" * (MAX_LINE_CHARS + 50) + "\n")
    got = await read(registry, path="min.js")
    assert got.content == f"     1\t{'x' * MAX_LINE_CHARS}...[line truncated]"


async def test_windows_line_endings(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    assert (await read(registry, path="a.txt")).content == "     1\tone\n     2\ttwo"


async def test_utf8_text(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "zh.md").write_text("以學習為目的\n", encoding="utf-8")
    assert (await read(registry, path="zh.md")).content == "     1\t以學習為目的"


async def test_empty_file(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "empty.txt").touch()
    got = await read(registry, path="empty.txt")
    assert got == ToolResultBlock(tool_use_id="t1", content="(empty file)")


async def test_nested_path(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "src").mkdir()
    (workspace / "src" / "app.py").write_text("print('hi')\n")
    assert (await read(registry, path="src/app.py")).content == "     1\tprint('hi')"


# ---- errors


def error(content: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id="t1", content=content, is_error=True)


async def test_missing_file(registry: ToolRegistry) -> None:
    assert await read(registry, path="nope.py") == error("file not found: nope.py")


async def test_directory(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "src").mkdir()
    assert await read(registry, path="src") == error("src is a directory, not a file")


async def test_outside_the_workspace(registry: ToolRegistry) -> None:
    got = await read(registry, path="../../.ssh/id_rsa")
    assert got == error("path is outside the workspace: ../../.ssh/id_rsa")


async def test_binary_with_nul_bytes(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    assert await read(registry, path="logo.png") == error("binary file, not shown: logo.png")


async def test_invalid_utf8(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "latin1.txt").write_bytes("café\n".encode("latin-1"))
    assert await read(registry, path="latin1.txt") == error("binary file, not shown: latin1.txt")


async def test_offset_past_the_end(registry: ToolRegistry, workspace: Path) -> None:
    write_lines(workspace / "a.txt", 120)
    got = await read(registry, path="a.txt", offset=500)
    assert got == error("offset 500 is past the end of the file (120 lines): a.txt")


@pytest.mark.parametrize(
    ("tool_input", "problem"),
    [
        ({"path": ""}, "path: String should have at least 1 character"),
        ({"path": "a.txt", "offset": 0}, "offset: Input should be greater than or equal to 1"),
        ({"path": "a.txt", "limit": 2001}, "limit: Input should be less than or equal to 2000"),
        ({"path": "a.txt", "encoding": "latin-1"}, "encoding: Extra inputs are not permitted"),
    ],
)
async def test_invalid_input(
    registry: ToolRegistry, tool_input: dict[str, JsonValue], problem: str
) -> None:
    got = await read(registry, **tool_input)
    assert got == error(f"invalid input for read_file: {problem}")


@pytest.mark.parametrize(
    ("given", "subject"), [("README.md", "README.md"), ("src/../.env", ".env"), ("./.env", ".env")]
)
async def test_the_subject_is_where_the_file_really_is(
    tmp_path: Path, given: str, subject: str
) -> None:
    assert READ_FILE.subject is not None
    args = READ_FILE.params_model.model_validate({"path": given})
    assert await READ_FILE.subject(args, ToolContext(tmp_path)) == Subject(subject, "path")


async def test_dot_env_is_refused_by_the_built_in_rule_whatever_the_path(
    tmp_path: Path, placed: Callable[[ToolContext], ToolContext]
) -> None:
    (tmp_path / ".env").write_text("NVIDIA_API_KEY=not-real\n")
    (tmp_path / "settings").symlink_to(tmp_path / ".env")
    tools = ToolRegistry(default_tools(), placed(ToolContext(tmp_path)))
    for given in (".env", "src/../.env", "settings"):
        call = ToolUseBlock(id="t1", name="read_file", input={"path": given})
        result = await tools.run(call)
        assert result.is_error
        assert "denied by rule read_file(**/.env)" in result.content
        assert "not-real" not in result.content

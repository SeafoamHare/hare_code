"""write_file through the registry, with an approver: what is asked, what is written, what is refused."""

import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Policy, Subject
from hare_code.agent.tools import (
    WRITE_FILE,
    ToolContext,
    ToolRegistry,
    default_tools,
    write_tools,
)
from hare_code.agent.tools.registry import DENIED_BY_RULE_HINT
from hare_code.agent.tools.write_file import (
    HIDDEN_BREAKS,
    MAX_CONTENT_CHARS,
    MAX_EXISTING_BYTES,
    OVERWRITES,
    unified_diff,
)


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
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def approver() -> Approver:
    return Approver()


@pytest.fixture
def registry(
    workspace: Path, approver: Approver, placed: Callable[[ToolContext], ToolContext]
) -> ToolRegistry:
    return ToolRegistry([WRITE_FILE], placed(ToolContext(workspace, approver=approver)))


async def write(
    registry: ToolRegistry, path: str, content: str, mode: str = "create", id: str = "t1"
) -> ToolResultBlock:
    tool_input: dict[str, JsonValue] = {
        "path": path,
        "mode": mode,
        "description": "change it",
        "content": content,
    }
    return await registry.run(ToolUseBlock(id=id, name="write_file", input=tool_input))


def ok(content: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id="t1", content=content)


def refused(content: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id="t1", content=content, is_error=True)


def leftovers(directory: Path) -> list[str]:
    return [p.name for p in directory.rglob(".*.hare-*")]


def test_needs_approval_and_is_not_a_default_tool() -> None:
    assert WRITE_FILE.needs_approval
    assert not WRITE_FILE.read_only
    assert WRITE_FILE not in default_tools()
    assert WRITE_FILE in write_tools()


# ---- create


async def test_create_writes_a_new_file_exactly(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    assert await write(registry, "a.py", "x = 1\ny = 2") == ok("created a.py: 2 lines, 11 bytes")
    assert (workspace / "a.py").read_bytes() == b"x = 1\ny = 2"  # no newline added
    (request,) = approver.asked
    assert (request.command, request.description, request.warnings) == (
        "write a.py",
        "change it",
        (),
    )
    assert request.diff == "--- /dev/null\n+++ a.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2"


async def test_create_makes_the_directories_it_needs_and_says_so(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    assert await write(registry, "src/new/a.py", "x\n") == ok(
        "created src/new/a.py: 1 lines, 2 bytes"
    )
    assert approver.asked[0].warnings == ("creates directories: src/, src/new/",)
    assert (workspace / "src" / "new" / "a.py").read_text() == "x\n"


async def test_a_new_file_gets_the_usual_permissions(
    registry: ToolRegistry, workspace: Path
) -> None:
    await write(registry, "a.py", "x")
    mask = os.umask(0)
    os.umask(mask)
    assert stat.S_IMODE((workspace / "a.py").stat().st_mode) == 0o666 & ~mask


async def test_create_on_an_existing_file_is_refused_before_anyone_is_asked(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "a.py").write_text("mine")
    assert await write(registry, "a.py", "x") == refused(
        "a.py already exists: read it, then write it with mode=overwrite"
    )
    assert approver.asked == []
    assert (workspace / "a.py").read_text() == "mine"


# ---- overwrite and append


async def test_overwrite_replaces_and_keeps_the_files_permissions(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    script = workspace / "run.sh"
    script.write_text("echo a\necho b\necho c\n")
    script.chmod(0o750)
    result = await write(registry, "run.sh", "echo a\necho B\necho c\n", mode="overwrite")
    assert result == ok("overwrote run.sh: 3 lines -> 3 lines")
    assert script.read_text() == "echo a\necho B\necho c\n"
    assert stat.S_IMODE(script.stat().st_mode) == 0o750
    (request,) = approver.asked
    assert request.warnings == (OVERWRITES,)
    assert request.diff == (
        "--- run.sh\n+++ run.sh\n@@ -1,3 +1,3 @@\n echo a\n-echo b\n+echo B\n echo c"
    )


async def test_overwriting_with_the_same_text_says_there_is_no_change(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "a.py").write_text("same\n")
    await write(registry, "a.py", "same\n", mode="overwrite")
    assert approver.asked[0].diff == "(no change to a.py)"


async def test_append_adds_to_the_end(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "log.md").write_text("one\ntwo\n")
    assert await write(registry, "log.md", "three\nfour\n", mode="append") == ok(
        "appended 2 lines to log.md: now 4 lines"
    )
    assert (workspace / "log.md").read_text() == "one\ntwo\nthree\nfour\n"
    assert approver.asked[0].diff == (
        "--- log.md\n+++ log.md\n@@ -1,2 +1,4 @@\n one\n two\n+three\n+four"
    )


@pytest.mark.parametrize("mode", ["overwrite", "append"])
async def test_overwrite_and_append_need_the_file(
    registry: ToolRegistry, approver: Approver, mode: str
) -> None:
    assert await write(registry, "a.py", "x", mode=mode) == refused(
        "file not found: a.py (use mode=create)"
    )
    assert approver.asked == []


# ---- what it refuses


def binary(workspace: Path) -> None:
    (workspace / "img.png").write_bytes(b"\x89PNG\x00\x00")


def latin1(workspace: Path) -> None:
    (workspace / "latin.txt").write_bytes(b"caf\xe9")


def a_directory(workspace: Path) -> None:
    (workspace / "d").mkdir()


def a_git_dir(workspace: Path) -> None:
    (workspace / ".git").mkdir()


def a_file_named_f(workspace: Path) -> None:
    (workspace / "f").write_text("")


def nothing(_: Path) -> None:
    pass


@pytest.mark.parametrize(
    ("setup", "path", "mode", "error"),
    [
        (binary, "img.png", "overwrite", "binary file, not written: img.png"),
        (latin1, "latin.txt", "overwrite", "binary file, not written: latin.txt"),
        (a_directory, "d", "create", "d is a directory, not a file"),
        (
            a_git_dir,
            ".git/config",
            "create",
            "write_file was not run: denied by rule write_file(.git/**). " + DENIED_BY_RULE_HINT,
        ),
        (
            nothing,
            "config/.env",
            "create",
            "write_file was not run: denied by rule write_file(**/.env). " + DENIED_BY_RULE_HINT,
        ),
        (nothing, "../x.py", "create", "path is outside the workspace: ../x.py"),
        (a_file_named_f, "f/x.py", "create", "cannot create f/x.py: f is a file"),
    ],
)
async def test_refused_before_anyone_is_asked(
    registry: ToolRegistry,
    workspace: Path,
    approver: Approver,
    setup: Callable[[Path], None],
    path: str,
    mode: str,
    error: str,
) -> None:
    setup(workspace)
    assert await write(registry, path, "x", mode=mode) == refused(error)
    assert approver.asked == []


async def test_git_s_own_files_are_refused_even_without_the_built_in_rule(
    workspace: Path, approver: Approver, placed: Callable[[ToolContext], ToolContext]
) -> None:
    # The tool's own check stays, under the rule (docs/design/tool-policy.md 3.4).
    a_git_dir(workspace)
    context = ToolContext(workspace, approver=approver, policy=Policy(rules=()))
    result = await write(ToolRegistry([WRITE_FILE], placed(context)), ".git/config", "x")
    assert result == refused(
        ".git/config is inside .git: write_file does not change git's own files"
    )
    assert approver.asked == []


async def test_the_subject_is_where_the_file_really_is(workspace: Path) -> None:
    (workspace / "src").mkdir()
    (workspace / "real.txt").write_text("x")
    (workspace / "link.txt").symlink_to(workspace / "real.txt")
    context = ToolContext(workspace)
    assert WRITE_FILE.subject is not None
    for given, subject in [
        ("src/../a.py", "a.py"),
        ("./src/b.py", "src/b.py"),
        ("link.txt", "real.txt"),
    ]:
        args = WRITE_FILE.params_model.model_validate(
            {"path": given, "content": "x", "description": "d"}
        )
        assert await WRITE_FILE.subject(args, context) == Subject(subject, "path")


async def test_a_file_too_large_to_show_is_not_overwritten(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "big.txt").write_text("x" * (MAX_EXISTING_BYTES + 1))
    result = await write(registry, "big.txt", "small", mode="overwrite")
    assert result.is_error
    assert result.content.startswith(f"big.txt is {MAX_EXISTING_BYTES + 1} bytes, too large")
    assert approver.asked == []


async def test_content_longer_than_the_limit_is_invalid_input(registry: ToolRegistry) -> None:
    result = await write(registry, "a.py", "x" * (MAX_CONTENT_CHARS + 1))
    assert result.is_error
    assert result.content.startswith("invalid input for write_file: content")


async def test_a_denied_write_writes_nothing(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    approver.decision = Approval("deny", by="terminal", reason="the user denied it: not now")
    assert await write(registry, "a.py", "x") == refused(
        "write_file was not run: the user denied it: not now"
    )
    assert not (workspace / "a.py").exists()


# ---- writing safely


async def test_a_file_changed_while_waiting_is_not_overwritten(
    workspace: Path, placed: Callable[[ToolContext], ToolContext]
) -> None:
    target = workspace / "a.py"
    target.write_text("old\n")
    approver = Approver(before=lambda: target.write_text("edited by the user\n"))
    registry = ToolRegistry([WRITE_FILE], placed(ToolContext(workspace, approver=approver)))
    assert await write(registry, "a.py", "new\n", mode="overwrite") == refused(
        "a.py changed while waiting for approval; nothing was written. "
        "Read it again before writing."
    )
    assert target.read_text() == "edited by the user\n"


async def test_a_file_created_while_waiting_is_not_overwritten(
    workspace: Path, placed: Callable[[ToolContext], ToolContext]
) -> None:
    target = workspace / "a.py"
    approver = Approver(before=lambda: target.write_text("made by the user\n"))
    registry = ToolRegistry([WRITE_FILE], placed(ToolContext(workspace, approver=approver)))
    assert (await write(registry, "a.py", "new\n")).is_error
    assert target.read_text() == "made by the user\n"


async def test_a_symlink_is_written_through_not_replaced(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "real.txt").write_text("old")
    (workspace / "link.txt").symlink_to("real.txt")
    assert await write(registry, "link.txt", "new", mode="overwrite") == ok(
        "overwrote real.txt: 1 lines -> 1 lines"
    )
    assert (workspace / "link.txt").is_symlink()
    assert (workspace / "real.txt").read_text() == "new"
    assert approver.asked[0].command == "write real.txt"


async def test_no_temporary_file_is_left_behind(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await write(registry, "a.py", "x")
    assert leftovers(workspace) == []

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    result = await write(registry, "a.py", "y", mode="overwrite", id="t2")
    assert result.is_error
    assert leftovers(workspace) == []
    assert (workspace / "a.py").read_text() == "x"


async def test_allow_session_covers_writes_to_the_same_path_only(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    approver.decision = Approval("allow_session", by="terminal")
    await write(registry, "a.py", "1")
    await write(registry, "./a.py", "2", mode="overwrite", id="t2")  # the same file
    await write(registry, "b.py", "3", id="t3")
    assert [request.command for request in approver.asked] == ["write a.py", "write b.py"]
    assert (workspace / "a.py").read_text() == "2"


@pytest.mark.parametrize(
    ("old", "new", "noted"),
    [
        ("a\r\nb\r\n", "a\nB\n", True),  # `a` is shown as unchanged
        ("a\r\n", "b\n", True),
        ("a\n", "a\nb\r\n", True),
        ("a\r\nb\r\n", "a\r\nB\r\n", False),
        ("a", "a\nb\n", False),
        ("a\nb\n", "a", False),
        (None, "a\r\nb\n", False),
    ],
)
def test_the_diff_says_when_line_breaks_change_too(old: str | None, new: str, noted: bool) -> None:
    diff = unified_diff("a.txt", old, new)
    assert diff.startswith("--- ")
    assert diff.endswith(f"\n{HIDDEN_BREAKS}") == noted


@pytest.mark.parametrize("path", [".GIT/config", "sub/.Git/hooks/x"])
async def test_git_is_refused_whatever_its_case(
    workspace: Path, placed: Callable[[ToolContext], ToolContext], path: str
) -> None:
    context = ToolContext(workspace, approver=Approver(), policy=Policy(rules=()))
    result = await write(ToolRegistry([WRITE_FILE], placed(context)), path, "x")
    assert "is inside .git" in result.content

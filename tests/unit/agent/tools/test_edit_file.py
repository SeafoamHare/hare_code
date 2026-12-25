"""edit_file through the registry, with an approver: what is found, asked, written and refused.

What it shares with write_file (the diff, the check before writing, the atomic write) is
tested here too: a person approves an edit on the same terms.
"""

import os
import random
import stat
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import JsonValue
from tests.unit.agent.tools.test_write_file import Approver, leftovers, ok, refused

from hare_code.agent.approval import Approval
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Policy, Subject, parse_rules
from hare_code.agent.tools import EDIT_FILE, WRITE_FILE, ToolContext, ToolRegistry, write_tools
from hare_code.agent.tools.edit_file import MAX_DIFF_BYTES, MAX_FILE_BYTES
from hare_code.agent.tools.registry import DENIED_BY_RULE_HINT
from hare_code.agent.tools.write_file import HIDDEN_BREAKS, MAX_CONTENT_CHARS, MAX_EXISTING_BYTES

type Placed = Callable[[ToolContext], ToolContext]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def approver() -> Approver:
    return Approver()


@pytest.fixture
def registry(workspace: Path, approver: Approver, placed: Placed) -> ToolRegistry:
    return ToolRegistry(write_tools(), placed(ToolContext(workspace, approver=approver)))


async def edit(
    registry: ToolRegistry, path: str, old: str, new: str, id: str = "t1", **more: JsonValue
) -> ToolResultBlock:
    tool_input: dict[str, JsonValue] = {
        "path": path,
        "description": "change it",
        "old_string": old,
        "new_string": new,
        **more,
    }
    return await registry.run(ToolUseBlock(id=id, name="edit_file", input=tool_input))


def test_needs_approval_and_comes_with_write_file() -> None:
    assert EDIT_FILE.needs_approval
    assert write_tools() == (WRITE_FILE, EDIT_FILE)


# ---- the edit


async def test_replaces_the_one_place_and_leaves_the_rest_as_it_was(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    script = workspace / "run.sh"
    script.write_text("echo a\necho b\necho c")  # no newline at the end: none is added
    script.chmod(0o750)
    result = await edit(registry, "run.sh", "echo b\n", "echo B\necho B2\n")
    assert result == ok("edited run.sh: 1 replacement, 3 lines -> 4 lines")
    assert script.read_bytes() == b"echo a\necho B\necho B2\necho c"
    assert stat.S_IMODE(script.stat().st_mode) == 0o750
    (request,) = approver.asked
    assert (request.tool, request.command, request.description, request.warnings) == (
        "edit_file",
        "edit run.sh",
        "change it",
        (),
    )
    assert request.diff == (
        "--- run.sh\n+++ run.sh\n@@ -1,3 +1,4 @@\n echo a\n-echo b\n+echo B\n+echo B2\n echo c"
    )


async def test_an_empty_new_string_deletes(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.py").write_text("a\nb\nc\n")
    assert await edit(registry, "a.py", "b\n", "") == ok(
        "edited a.py: 1 replacement, 3 lines -> 2 lines"
    )
    assert (workspace / "a.py").read_text() == "a\nc\n"


async def test_the_strings_are_text_not_patterns(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.py").write_text("x = f(.*)\n")
    await edit(registry, "a.py", "f(.*)", r"g(\1)")
    assert (workspace / "a.py").read_text() == "x = g(\\1)\n"


async def test_replace_all_changes_every_place_and_says_how_many(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "a.py").write_text("old = 1\nprint(old)\n")
    assert await edit(registry, "a.py", "old", "new", replace_all=True) == ok(
        "edited a.py: 2 replacements, 2 lines -> 2 lines"
    )
    assert (workspace / "a.py").read_text() == "new = 1\nprint(new)\n"
    assert approver.asked[0].warnings == ("changes 2 places",)


async def test_a_file_too_large_for_write_file_can_be_edited(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    lines = [f"line {n}\n" for n in range(20_000)]
    big = workspace / "big.txt"
    big.write_text("".join(lines))
    assert big.stat().st_size > MAX_EXISTING_BYTES
    result = await edit(registry, "big.txt", "line 9000\n", "line nine thousand\n")
    assert not result.is_error, result.content
    lines[9000] = "line nine thousand\n"
    assert big.read_text() == "".join(lines)
    diff = approver.asked[0].diff
    assert diff is not None
    assert len(diff.splitlines()) == 2 + 1 + 3 + 2 + 3  # the change and its context only


# ---- line breaks: read_file shows \r\n as \n


async def test_a_file_with_crlf_line_breaks_is_matched_and_keeps_them(
    registry: ToolRegistry, workspace: Path
) -> None:
    target = workspace / "dos.txt"
    target.write_bytes(b"a\r\nb\r\nc\r\n")
    assert not (await edit(registry, "dos.txt", "a\nb\n", "a\nx\ny\n")).is_error
    assert target.read_bytes() == b"a\r\nx\r\ny\r\nc\r\n"
    assert not (await edit(registry, "dos.txt", "c", "c\nd", id="t2")).is_error
    assert target.read_bytes() == b"a\r\nx\r\ny\r\nc\r\nd\r\n"


@pytest.mark.parametrize(
    ("data", "old", "new", "after"),
    [
        (b"a\r\nb\nc\n", "b\nc", "b\nC", b"a\r\nb\nC\n"),
        (b"a\r\nb\r\nc\n", "a\nb", "x\ny", b"x\r\ny\r\nc\n"),
        (b"a\r\nb\nc\n", "a\nb\nc", "A\nB\nC\nD", b"A\r\nB\nC\nD\n"),
        (b"a\r\nb\r\nc\n", "b", "b\nb2", b"a\r\nb\r\nb2\r\nc\n"),
        (b"a\nb\r\nc", "c", "c\nd", b"a\nb\r\nc\r\nd"),
        (b"a\rb\rc\n", "a\nb", "a\nB", b"a\rB\rc\n"),
    ],
)
async def test_a_file_with_mixed_line_breaks_keeps_them(
    registry: ToolRegistry, workspace: Path, data: bytes, old: str, new: str, after: bytes
) -> None:
    target = workspace / "mixed.txt"
    target.write_bytes(data)
    result = await edit(registry, "mixed.txt", old, new)
    assert not result.is_error, result.content
    assert target.read_bytes() == after


async def test_places_in_a_file_with_lone_cr_have_the_lines_read_file_shows(
    registry: ToolRegistry, workspace: Path
) -> None:
    (workspace / "a.txt").write_bytes(b"x\ry\r\nx\n")
    result = await edit(registry, "a.txt", "x", "z")
    assert result.content.startswith("old_string is in a.txt 2 times (lines 1, 3)")


@pytest.mark.parametrize("seed", range(30))
async def test_the_diff_makes_the_new_file_from_the_old_one(
    registry: ToolRegistry, workspace: Path, approver: Approver, seed: int
) -> None:
    """Whatever the edit joins, splits or removes."""
    pick = random.Random(seed)
    for n in range(20):
        text = "".join(pick.choices(["a", "b", "\n", "\r\n", "\r"], [4, 4, 5, 2, n % 2], k=40))
        shown = text.replace("\r\n", "\n").replace("\r", "\n")
        at = pick.randrange(len(shown))
        old = shown[at : at + pick.randint(1, 5)]
        new = "".join(pick.choices("abc\n", k=pick.randint(0, 5)))
        if old == new:
            continue
        target = workspace / f"{n}.txt"
        target.write_bytes(text.encode())
        result = await edit(registry, target.name, old, new, replace_all=True)
        assert not result.is_error, result.content
        diff = approver.asked[-1].diff
        after = target.read_bytes().decode()
        # A lone \r that ends up before a \n makes one line break with it.
        if "\r" not in text.replace("\r\n", ""):
            assert after.replace("\r\n", "\n") == shown.replace(old, new)
        assert diff is not None
        if not diff.startswith("("):
            assert patched(text.splitlines(), diff) == after.splitlines(), (text, old, new, diff)


def patched(lines: list[str], diff: str) -> list[str]:
    """`lines` with a unified diff applied, checking every line it shows."""
    result: list[str] = []
    at = 0
    for line in diff.splitlines()[2:]:
        if line == HIDDEN_BREAKS:
            continue
        if line.startswith("@@"):
            start, _, count = line.split()[1][1:].partition(",")
            first = int(start) - (count != "0")
            result += lines[at:first]
            at = first
            continue
        if line[0] in " -":
            assert lines[at] == line[1:]
            at += 1
        if line[0] in " +":
            result.append(line[1:])
    return result + lines[at:]


@pytest.mark.parametrize("new", ["z\n", "", "y\nz\n"])
async def test_a_large_file_of_repeated_lines_is_compared_quickly(
    registry: ToolRegistry, workspace: Path, approver: Approver, new: str
) -> None:
    """Comparing the whole file took over a minute."""
    (workspace / "big.txt").write_text("".join(f"k{n % 150}\n" for n in range(40_000)))
    started = time.monotonic()
    result = await edit(registry, "big.txt", "k7\n", new, replace_all=True)
    assert not result.is_error, result.content
    assert time.monotonic() - started < 10
    diff = approver.asked[0].diff
    assert diff is not None
    assert diff.count("\n-k7\n") == 267


async def test_very_many_changes_side_by_side_are_refused_quickly(
    registry: ToolRegistry, workspace: Path
) -> None:
    (workspace / "big.txt").write_text("x\n" * 200_000)
    started = time.monotonic()
    result = await edit(registry, "big.txt", "x", "y", replace_all=True)
    assert "could not be shown whole" in result.content
    assert time.monotonic() - started < 10


async def test_a_change_the_diff_cannot_show_is_not_called_no_change(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "a.py").write_text("end")
    await edit(registry, "a.py", "end", "end\n")
    assert approver.asked[0].diff == "(only line breaks change in a.py)"


# ---- what it refuses, before anyone is asked


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            "nope",
            "x",
            "old_string is not in a.py: read the file again and copy the text exactly, "
            "indentation included, without read_file's line numbers",
        ),
        (
            "x = 1",
            "x = 2",
            "old_string is in a.py 3 times (lines 1, 3, 4): add the lines around the one "
            "you mean, or set replace_all to change them all",
        ),
        ("y = 1", "y = 1", "old_string and new_string are the same: nothing would change"),
    ],
)
async def test_an_edit_that_cannot_be_placed(
    registry: ToolRegistry, workspace: Path, approver: Approver, old: str, new: str, error: str
) -> None:
    text = "x = 1\ny = 1\nx = 1\nx = 1\n"
    (workspace / "a.py").write_text(text)
    assert await edit(registry, "a.py", old, new) == refused(error)
    assert approver.asked == []
    assert (workspace / "a.py").read_text() == text


async def test_only_the_first_few_places_are_named(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.py").write_text("x\n" * 9)
    result = await edit(registry, "a.py", "x", "y")
    assert result.content.startswith("old_string is in a.py 9 times (lines 1, 2, 3, 4, 5, ...)")


async def test_places_that_overlap_are_two_places(registry: ToolRegistry, workspace: Path) -> None:
    (workspace / "a.c").write_text("}\n}\n}\n")
    result = await edit(registry, "a.c", "}\n}", "}\nx();\n}")
    assert result.content.startswith("old_string is in a.c 2 times (lines 1, 2)")


@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        ("gone.py", None, "file not found: gone.py (write_file makes a new file)"),
        ("img.png", b"\x89PNG\x00\x00", "binary file, not written: img.png"),
        ("latin.txt", b"caf\xe9", "binary file, not written: latin.txt"),
        ("../out.py", None, "path is outside the workspace: ../out.py"),
        (".", None, ". is a directory, not a file"),
    ],
)
async def test_files_it_does_not_edit(
    registry: ToolRegistry,
    workspace: Path,
    approver: Approver,
    name: str,
    data: bytes | None,
    error: str,
) -> None:
    if data is not None:
        (workspace / name).write_bytes(data)
    assert await edit(registry, name, "a", "b") == refused(error)
    assert approver.asked == []


async def test_a_file_over_the_limit_is_not_read(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "big.txt").write_text("x" * (MAX_FILE_BYTES + 1))
    result = await edit(registry, "big.txt", "x", "y")
    assert result == refused(
        f"big.txt is {MAX_FILE_BYTES + 1} bytes, too large for edit_file "
        f"(at most {MAX_FILE_BYTES}). Change it with bash"
    )
    assert approver.asked == []


async def test_a_file_that_would_grow_over_the_limit_is_refused_before_it_is_built(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    (workspace / "a.txt").write_text("x" * 100_000)  # would become 6.4 GB
    result = await edit(registry, "a.txt", "x", "y" * MAX_CONTENT_CHARS, replace_all=True)
    assert result.is_error
    assert result.content.startswith("a.txt would become 6400000000 bytes, too large")
    assert approver.asked == []


async def test_a_change_too_large_to_show_whole_is_refused(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    text = "".join(f"value number {n}\n" for n in range(20_000))
    (workspace / "a.txt").write_text(text)
    result = await edit(registry, "a.txt", "value", "VALUE", replace_all=True)
    assert result.is_error
    assert f"at most {MAX_DIFF_BYTES}" in result.content
    assert approver.asked == []
    assert (workspace / "a.txt").read_text() == text


@pytest.mark.parametrize(
    "bad", [{"old_string": ""}, {"new_string": "x" * (MAX_CONTENT_CHARS + 1)}, {"mode": "append"}]
)
async def test_invalid_input(
    registry: ToolRegistry, workspace: Path, bad: dict[str, JsonValue]
) -> None:
    (workspace / "a.py").write_text("a")
    given: dict[str, JsonValue] = {
        "path": "a.py",
        "description": "d",
        "old_string": "a",
        "new_string": "b",
    }
    result = await registry.run(ToolUseBlock(id="t1", name="edit_file", input={**given, **bad}))
    assert result.is_error
    assert result.content.startswith(f"invalid input for edit_file: {next(iter(bad))}")


# ---- the rules, the mode and "for this session" are write_file's


@pytest.mark.parametrize(
    ("path", "rule"),
    [(".git/config", ".git/**"), ("config/.env", "**/.env"), ("keys/a", "keys/**")],
)
async def test_what_write_file_is_denied_edit_file_is_too(
    workspace: Path, approver: Approver, placed: Placed, path: str, rule: str
) -> None:
    target = workspace / path
    target.parent.mkdir()
    target.write_text("a")
    policy = Policy(parse_rules(deny=["write_file(keys/**)"]))
    context = placed(ToolContext(workspace, approver=approver, policy=policy))
    assert await edit(ToolRegistry([EDIT_FILE], context), path, "a", "b") == refused(
        f"edit_file was not run: denied by rule write_file({rule}). {DENIED_BY_RULE_HINT}"
    )
    assert approver.asked == []
    assert target.read_text() == "a"


async def test_git_s_own_files_are_refused_even_without_the_built_in_rule(
    workspace: Path, approver: Approver, placed: Placed
) -> None:
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("a")
    context = placed(ToolContext(workspace, approver=approver, policy=Policy(rules=())))
    assert await edit(ToolRegistry([EDIT_FILE], context), ".git/config", "a", "b") == refused(
        ".git/config is inside .git: edit_file does not change git's own files"
    )
    assert approver.asked == []


async def test_allowing_a_file_for_the_session_covers_both_tools(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    approver.decision = Approval("allow_session", by="terminal")
    (workspace / "a.py").write_text("one\n")
    (workspace / "b.py").write_text("one\n")
    await edit(registry, "a.py", "one", "two")
    await edit(registry, "./a.py", "two", "three", id="t2")
    overwrite: dict[str, JsonValue] = {
        "path": "a.py",
        "mode": "overwrite",
        "description": "d",
        "content": "four\n",
    }
    await registry.run(ToolUseBlock(id="t3", name="write_file", input=overwrite))
    await edit(registry, "b.py", "one", "two", id="t4")
    assert [request.command for request in approver.asked] == ["edit a.py", "edit b.py"]
    assert (workspace / "a.py").read_text() == "four\n"


async def test_the_subject_is_where_the_file_really_is(workspace: Path) -> None:
    (workspace / "real.txt").write_text("x")
    (workspace / "link.txt").symlink_to("real.txt")
    assert EDIT_FILE.subject is not None
    args = EDIT_FILE.params_model.model_validate(
        {"path": "link.txt", "old_string": "x", "new_string": "y", "description": "d"}
    )
    assert await EDIT_FILE.subject(args, ToolContext(workspace)) == Subject("real.txt", "path")


# ---- writing safely


async def test_a_denied_edit_changes_nothing(
    registry: ToolRegistry, workspace: Path, approver: Approver
) -> None:
    approver.decision = Approval("deny", by="terminal", reason="the user denied it: not now")
    (workspace / "a.py").write_text("a")
    assert await edit(registry, "a.py", "a", "b") == refused(
        "edit_file was not run: the user denied it: not now"
    )
    assert (workspace / "a.py").read_text() == "a"


@pytest.mark.parametrize("meanwhile", ["old\nand a line more\n", "nothing of it is left\n"])
async def test_a_file_changed_while_waiting_is_not_edited(
    workspace: Path, placed: Placed, meanwhile: str
) -> None:
    """Even when the edit would still fit: the person approved another diff."""
    target = workspace / "a.py"
    target.write_text("old\n")
    approver = Approver(before=lambda: target.write_text(meanwhile))
    registry = ToolRegistry([EDIT_FILE], placed(ToolContext(workspace, approver=approver)))
    assert await edit(registry, "a.py", "old", "new") == refused(
        "a.py changed while waiting for approval; nothing was written. "
        "Read it again before writing."
    )
    assert target.read_text() == meanwhile


async def test_a_symlink_is_edited_through_not_replaced(
    registry: ToolRegistry, workspace: Path
) -> None:
    (workspace / "real.txt").write_text("old")
    (workspace / "link.txt").symlink_to("real.txt")
    assert await edit(registry, "link.txt", "old", "new") == ok(
        "edited real.txt: 1 replacement, 1 lines -> 1 lines"
    )
    assert (workspace / "link.txt").is_symlink()
    assert (workspace / "real.txt").read_text() == "new"


async def test_no_temporary_file_is_left_behind(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (workspace / "a.py").write_text("a")

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    assert (await edit(registry, "a.py", "a", "b")).is_error
    assert leftovers(workspace) == []
    assert (workspace / "a.py").read_text() == "a"

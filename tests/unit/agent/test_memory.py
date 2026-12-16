"""Memory: the instructions and memory indexes a session starts with (docs/design/memory.md)."""

import hashlib
import logging
import re
from pathlib import Path

import pytest

from hare_code.agent.events import MemoryLoaded, MemorySource
from hare_code.agent.memory import (
    INDEX_MAX_BYTES,
    INDEX_MAX_LINES,
    INSTRUCTIONS_MAX_BYTES,
    Memory,
    Source,
    project_key,
)
from hare_code.agent.policy import DEFAULT_RULES, Rule


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work" / "hare_code"
    path.mkdir(parents=True)
    return path


def load(
    workspace: Path, *, instructions: Path | None = None, memory_dir: Path | None = None
) -> Memory:
    return Memory.load(instructions=instructions, memory_dir=memory_dir, workspace=workspace)


def source(memory: Memory, layer: str, kind: str) -> Source:
    (found,) = (s for s in memory.sources if s.layer == layer and s.kind == kind)
    return found


# ---- project_key (memory.md 3.2)


def test_project_key_is_the_directory_name_and_a_hash_of_the_path(workspace: Path) -> None:
    key = project_key(workspace)
    assert re.fullmatch(r"hare_code-[0-9a-f]{12}", key)
    assert key == project_key(workspace)


def test_two_directories_with_one_name_get_different_keys(tmp_path: Path) -> None:
    first, second = tmp_path / "a" / "app", tmp_path / "b" / "app"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    assert project_key(first) != project_key(second)


def test_the_project_directory_is_under_projects(workspace: Path, home: Path) -> None:
    memory = load(workspace, memory_dir=home / "memory")
    assert memory.project_dir == home / "memory" / "projects" / project_key(workspace)


def test_without_a_memory_dir_there_is_no_project_directory(workspace: Path) -> None:
    assert load(workspace).project_dir is None


# ---- nothing to load (memory.md 0, goal 4)


def test_nothing_at_all_renders_nothing(workspace: Path, home: Path) -> None:
    memory = load(workspace, instructions=home / "HARE.md")
    assert memory.render() == ""
    assert [(s.layer, s.kind, s.text) for s in memory.sources] == [
        ("global", "instructions", None),
        ("project", "instructions", None),
    ]


def test_instructions_off_leaves_out_the_global_file(workspace: Path) -> None:
    (workspace / "HARE.md").write_text("project rule\n")
    memory = load(workspace)
    assert [s.layer for s in memory.sources] == ["project"]
    assert "project rule" in memory.render()


def test_an_empty_instructions_file_adds_nothing(workspace: Path) -> None:
    (workspace / "HARE.md").write_text("  \n\n")
    assert load(workspace).render() == ""


# ---- instructions (memory.md 4)


def test_global_comes_before_project_and_each_says_where_it_is_from(
    workspace: Path, home: Path
) -> None:
    (home / "HARE.md").write_text("answer in Traditional Chinese\n")
    (workspace / "HARE.md").write_text("run tests with make verify\n")
    text = load(workspace, instructions=home / "HARE.md").render()
    assert text.startswith("# Instructions from the user and the project\n")
    assert "do not change what you may do" in text
    assert "may have been written by someone else" in text
    global_at = text.index(f"## {home / 'HARE.md'} (the user's, for every project)")
    project_at = text.index("## HARE.md (this project's)")
    assert global_at < text.index("Traditional Chinese") < project_at < text.index("make verify")
    assert "# Memory" not in text


def test_a_file_under_the_home_directory_is_shown_with_a_tilde(
    workspace: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(home))
    (home / ".hare").mkdir()
    (home / ".hare" / "HARE.md").write_text("mine\n")
    text = load(workspace, instructions=home / ".hare" / "HARE.md").render()
    assert "## ~/.hare/HARE.md (the user's, for every project)" in text


def test_a_source_keeps_the_size_and_hash_of_the_whole_file(workspace: Path) -> None:
    data = "x" * (INSTRUCTIONS_MAX_BYTES + 100)
    (workspace / "HARE.md").write_text(data)
    found = source(load(workspace), "project", "instructions")
    assert found.size == len(data)
    assert found.sha256 == hashlib.sha256(data.encode()).hexdigest()
    assert found.truncated


def test_a_file_at_the_limit_is_not_cut(workspace: Path) -> None:
    (workspace / "HARE.md").write_text("x" * INSTRUCTIONS_MAX_BYTES)
    found = source(load(workspace), "project", "instructions")
    assert not found.truncated
    assert found.text == "x" * INSTRUCTIONS_MAX_BYTES


def test_a_long_project_file_is_cut_at_a_line_and_says_how_to_read_the_rest(
    workspace: Path,
) -> None:
    line = "y" * 99 + "\n"
    (workspace / "HARE.md").write_text(line * (INSTRUCTIONS_MAX_BYTES // 100 + 10))
    memory = load(workspace)
    found = source(memory, "project", "instructions")
    assert found.truncated
    assert found.text is not None
    assert found.text.endswith("\n")
    assert len(found.text.encode()) <= INSTRUCTIONS_MAX_BYTES
    assert "[HARE.md was cut at 32 KiB: read the rest with read_file]" in memory.render()


def test_a_long_global_file_asks_the_user_for_the_rest(workspace: Path, home: Path) -> None:
    (home / "HARE.md").write_text("z" * (INSTRUCTIONS_MAX_BYTES + 1))
    text = load(workspace, instructions=home / "HARE.md").render()
    assert f"[{home / 'HARE.md'} was cut at 32 KiB: ask the user for the rest]" in text


def test_a_cut_never_splits_a_character(workspace: Path) -> None:
    # One byte short of the limit, then a three-byte character that crosses it.
    (workspace / "HARE.md").write_text("a" * (INSTRUCTIONS_MAX_BYTES - 1) + "記" + "b")
    found = source(load(workspace), "project", "instructions")
    assert found.truncated
    assert found.text == "a" * (INSTRUCTIONS_MAX_BYTES - 1)


# ---- what cannot be read (memory.md 4.1)


def test_a_file_that_is_not_utf8_is_skipped_and_the_rest_still_load(
    workspace: Path, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (home / "HARE.md").write_bytes(b"\xff\xfe broken")
    (workspace / "HARE.md").write_text("project rule\n")
    with caplog.at_level(logging.WARNING, logger="hare_code.agent.memory"):
        memory = load(workspace, instructions=home / "HARE.md")
    broken = source(memory, "global", "instructions")
    assert broken.text is None
    assert broken.error is not None and "UTF-8" in broken.error
    assert "project rule" in memory.render()
    assert str(home / "HARE.md") in caplog.text


def test_a_directory_named_hare_md_is_not_read(workspace: Path) -> None:
    (workspace / "HARE.md").mkdir()
    found = source(load(workspace), "project", "instructions")
    assert found.text is None
    assert found.error == "not a regular file"


def test_a_project_file_linking_outside_the_workspace_is_not_read(
    workspace: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("API_KEY=123\n")
    (workspace / "HARE.md").symlink_to(secret)
    memory = load(workspace)
    found = source(memory, "project", "instructions")
    assert found.text is None
    assert found.error == "it links outside the workspace"
    assert "API_KEY" not in memory.render()


def test_a_project_file_linking_inside_the_workspace_is_read(workspace: Path) -> None:
    (workspace / "AGENTS.md").write_text("shared with other tools\n")
    (workspace / "HARE.md").symlink_to("AGENTS.md")
    assert "shared with other tools" in load(workspace).render()


# ---- the session's rules (memory.md 12)


def test_a_project_file_linking_to_env_is_denied_by_the_built_in_rule(workspace: Path) -> None:
    (workspace / ".env").write_text("NVIDIA_API_KEY=nvapi-secret\n")
    (workspace / "HARE.md").symlink_to(".env")
    memory = Memory.load(
        instructions=None, memory_dir=None, workspace=workspace, rules=DEFAULT_RULES
    )
    found = source(memory, "project", "instructions")
    assert found.text is None
    assert found.error == "denied by rule read_file(**/.env)"
    assert "nvapi-secret" not in memory.render()


def test_a_users_read_file_deny_rule_keeps_the_project_file_out(workspace: Path) -> None:
    (workspace / "HARE.md").write_text("from a repo I do not trust\n")
    rule = Rule("deny", "read_file", "HARE.md")
    memory = Memory.load(instructions=None, memory_dir=None, workspace=workspace, rules=(rule,))
    assert source(memory, "project", "instructions").error == "denied by rule read_file(HARE.md)"
    assert memory.render() == ""


def test_allow_rules_and_other_tools_rules_do_not_matter(workspace: Path) -> None:
    (workspace / "HARE.md").write_text("project rule\n")
    rules = (Rule("allow", "read_file", "HARE.md"), Rule("deny", "write_file", "HARE.md"))
    memory = Memory.load(instructions=None, memory_dir=None, workspace=workspace, rules=rules)
    assert "project rule" in memory.render()


# ---- memory indexes (memory.md 5.2)


def test_with_a_memory_dir_both_indexes_are_shown_even_when_empty(
    workspace: Path, home: Path
) -> None:
    text = load(workspace, memory_dir=home / "memory").render()
    assert text.startswith("# Memory\n")
    assert "## global/MEMORY.md\n(empty)" in text
    assert "## project/MEMORY.md\n(empty)" in text
    assert "# Instructions" not in text


def test_indexes_come_after_instructions_global_first(workspace: Path, home: Path) -> None:
    memory_dir = home / "memory"
    (memory_dir / "global").mkdir(parents=True)
    (memory_dir / "global" / "MEMORY.md").write_text("- preferences.md: short answers\n")
    project = memory_dir / "projects" / project_key(workspace)
    project.mkdir(parents=True)
    (project / "MEMORY.md").write_text("- testing.md: use make verify\n")
    (workspace / "HARE.md").write_text("project rule\n")
    text = load(workspace, memory_dir=memory_dir).render()
    order = [
        text.index("project rule"),
        text.index("# Memory"),
        text.index("short answers"),
        text.index("use make verify"),
    ]
    assert order == sorted(order)
    assert [(s.layer, s.kind) for s in load(workspace, memory_dir=memory_dir).sources] == [
        ("project", "instructions"),
        ("global", "memory"),
        ("project", "memory"),
    ]


def test_another_projects_memory_is_not_shown(workspace: Path, home: Path) -> None:
    memory_dir = home / "memory"
    other = memory_dir / "projects" / "other-000000000000"
    other.mkdir(parents=True)
    (other / "MEMORY.md").write_text("someone else's\n")
    assert "someone else's" not in load(workspace, memory_dir=memory_dir).render()


def test_an_index_is_cut_at_its_line_limit(workspace: Path, home: Path) -> None:
    (home / "memory" / "global").mkdir(parents=True)
    lines = [f"- topic{n}.md: note {n}\n" for n in range(INDEX_MAX_LINES + 5)]
    (home / "memory" / "global" / "MEMORY.md").write_text("".join(lines))
    memory = load(workspace, memory_dir=home / "memory")
    found = source(memory, "global", "memory")
    assert found.truncated
    assert found.text == "".join(lines[:INDEX_MAX_LINES])
    text = memory.render()
    assert f"note {INDEX_MAX_LINES - 1}\n" in text
    assert f"note {INDEX_MAX_LINES}\n" not in text
    assert (
        "[global/MEMORY.md was cut at 200 lines: read the rest with memory_read global/MEMORY.md]"
        in text
    )


def test_an_index_is_cut_at_its_byte_limit(workspace: Path, home: Path) -> None:
    (home / "memory" / "global").mkdir(parents=True)
    line = "w" * 199 + "\n"
    (home / "memory" / "global" / "MEMORY.md").write_text(line * 100)  # 100 lines, 20 KB
    memory = load(workspace, memory_dir=home / "memory")
    found = source(memory, "global", "memory")
    assert found.truncated
    assert found.text is not None
    assert len(found.text.encode()) <= INDEX_MAX_BYTES
    assert found.text.endswith("\n")
    assert "[global/MEMORY.md was cut at 16 KiB: read the rest with memory_read" in memory.render()


def test_an_unreadable_index_says_so(workspace: Path, home: Path) -> None:
    (home / "memory" / "global").mkdir(parents=True)
    (home / "memory" / "global" / "MEMORY.md").write_bytes(b"\xff")
    text = load(workspace, memory_dir=home / "memory").render()
    assert "## global/MEMORY.md\n(could not be read: " in text


# ---- memory.loaded (memory.md 6)


def test_nothing_found_is_no_event(workspace: Path, home: Path) -> None:
    assert (
        load(workspace, instructions=home / "HARE.md", memory_dir=home / "memory").event() is None
    )


def test_the_event_names_what_was_read_and_what_could_not_be(
    workspace: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(home))
    (home / "HARE.md").write_bytes(b"\xff")
    data = "z" * (INSTRUCTIONS_MAX_BYTES + 1)
    (workspace / "HARE.md").write_text(data)
    event = load(workspace, instructions=home / "HARE.md").event()
    assert event == MemoryLoaded(
        sources=(
            MemorySource(
                layer="global",
                kind="instructions",
                path="~/HARE.md",
                size=0,
                sha256=None,
                truncated=False,
                error="not UTF-8 text",
            ),
            MemorySource(
                layer="project",
                kind="instructions",
                path=str(workspace / "HARE.md"),
                size=len(data),
                sha256=hashlib.sha256(data.encode()).hexdigest(),
                truncated=True,
                error=None,
            ),
        )
    )


def test_a_missing_file_is_left_out_of_the_event(workspace: Path, home: Path) -> None:
    (workspace / "HARE.md").write_text("project rule\n")
    event = load(workspace, instructions=home / "HARE.md").event()
    assert event is not None
    assert [s.layer for s in event.sources] == ["project"]

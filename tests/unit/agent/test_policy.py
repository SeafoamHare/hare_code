"""Policy: allow, deny or ask, and the rules it goes by (docs/design/tool-policy.md)."""

from typing import Any

import pytest
from pydantic import BaseModel

from hare_code.agent.policy import (
    DEFAULT_RULES,
    Kind,
    Policy,
    Rule,
    Ruling,
    Subject,
    call_key,
    parse_rules,
)
from hare_code.agent.tools import BASH, EDIT_FILE, READ_FILE, WRITE_FILE, Tool, ToolContext
from hare_code.agent.tools.tasks import TASK_CREATE


class NoInput(BaseModel):
    pass


async def nothing(_: NoInput, __: ToolContext) -> str:
    return ""


PLUGIN = Tool("plugin_x", "Declares nothing", NoInput, nothing)


def path(text: str) -> Subject:
    return Subject(text, "path")


def command(text: str) -> Subject:
    return Subject(text, "command")


def decide(policy: Policy, tool: Tool[Any], subject: Subject | None) -> Ruling:
    return policy.decide(tool, subject, call_key(subject, {}))


# ---- the order (tool-policy.md 2)

DENY_GIT_PUSH = Rule("deny", "bash", "git push*")
ALLOW_GIT = Rule("allow", "bash", "git *")


def test_a_deny_rule_beats_everything() -> None:
    policy = Policy((DENY_GIT_PUSH, ALLOW_GIT), allowed_tools=frozenset({"bash"}))
    policy.remember("bash", "git push")
    assert decide(policy, BASH, command("git push")) == Ruling("deny", "rule", DENY_GIT_PUSH)


def test_a_deny_rule_refuses_a_tool_that_needs_no_approval() -> None:
    rule = Rule("deny", "read_file", "secrets/**")
    assert decide(Policy((rule,)), READ_FILE, path("secrets/key.pem")) == Ruling(
        "deny", "rule", rule
    )


def test_read_and_session_effects_need_no_approval() -> None:
    assert decide(Policy(), READ_FILE, path("src/app.py")) == Ruling("allow")
    assert decide(Policy(), TASK_CREATE, None) == Ruling("allow")


def test_allowed_earlier_in_the_session_comes_before_rules_and_modes() -> None:
    policy = Policy()
    policy.remember("bash", "make")
    assert decide(policy, BASH, command("make")) == Ruling("allow", "session")
    assert decide(policy, BASH, command("make clean")) == Ruling("ask")


def test_an_allow_rule_comes_before_the_mode() -> None:
    policy = Policy((ALLOW_GIT,), allowed_tools=frozenset({"bash"}))
    assert decide(policy, BASH, command("git status")) == Ruling("allow", "rule", ALLOW_GIT)
    assert decide(policy, BASH, command("make")) == Ruling("allow", "mode")


def test_anything_else_is_asked_about() -> None:
    assert decide(Policy(), BASH, command("make")) == Ruling("ask")
    assert decide(Policy(), WRITE_FILE, path("src/a.py")) == Ruling("ask")
    assert decide(Policy(), PLUGIN, None) == Ruling("ask")


def test_a_rule_without_a_pattern_covers_every_call() -> None:
    rule = Rule("allow", "plugin_x")
    assert decide(Policy((rule,)), PLUGIN, None) == Ruling("allow", "rule", rule)


def test_a_rule_with_a_pattern_never_matches_a_call_without_a_subject() -> None:
    assert decide(Policy((Rule("allow", "plugin_x", "*"),)), PLUGIN, None) == Ruling("ask")


def test_a_rule_only_covers_its_own_tool() -> None:
    rule = Rule("deny", "write_file", "src/**")
    assert decide(Policy((rule,)), READ_FILE, path("src/a.py")) == Ruling("allow")


# ---- writing rules (3.1)


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("bash", Rule("allow", "bash")),
        ("bash(git diff *)", Rule("allow", "bash", "git diff *")),
        ("bash(echo (a) b)", Rule("allow", "bash", "echo (a) b")),
        ("read_file(**/.env)", Rule("allow", "read_file", "**/.env")),
    ],
)
def test_parse(text: str, rule: Rule) -> None:
    assert Rule.parse("allow", text) == rule
    assert Rule.parse("allow", f"  {text}  ") == rule
    assert str(rule) == text


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("bash(git diff *", 'missing ")"'),
        ("bash()", "the pattern is empty"),
        ("bash(  )", "the pattern is empty"),
        ("", "a rule starts with a tool name"),
        ("read file(x)", "a rule starts with a tool name"),
        ("(x)", "a rule starts with a tool name"),
    ],
)
def test_parse_says_what_is_wrong(text: str, error: str) -> None:
    with pytest.raises(ValueError) as caught:
        Rule.parse("deny", text)
    assert error in str(caught.value)


def test_parse_rules_puts_the_built_in_rules_first_and_names_a_wrong_one() -> None:
    assert parse_rules() == DEFAULT_RULES
    assert parse_rules(deny=["bash(rm *)"], allow=["bash(ls)"])[len(DEFAULT_RULES) :] == (
        Rule("deny", "bash", "rm *"),
        Rule("allow", "bash", "ls"),
    )
    with pytest.raises(ValueError, match=r"^allow\[1\]: "):
        parse_rules(allow=["bash(ls)", "bash("])


# ---- paths (3.2)


@pytest.mark.parametrize(
    ("pattern", "subject", "matches"),
    [
        ("**/.env", ".env", True),
        ("**/.env", "config/.env", True),
        ("**/.env", "a/b/.env", True),
        ("**/.env", ".env.example", False),
        ("**/.env", "x.env", False),
        (".git/**", ".git", True),
        (".git/**", ".git/config", True),
        (".git/**", ".git/refs/heads/main", True),
        (".git/**", ".github/workflows/ci.yml", False),
        ("src/*.py", "src/a.py", True),
        ("src/*.py", "src/sub/a.py", False),
        ("src/**/*.py", "src/sub/a.py", True),
        ("src/**/*.py", "src/a.py", True),
        ("?.txt", "a.txt", True),
        ("?.txt", "ab.txt", False),
        ("docs/a.md", "docs/a.md", True),
        ("docs/a.md", "docs/a+md", False),
    ],
)
def test_path_glob(pattern: str, subject: str, matches: bool) -> None:
    assert Rule("deny", "read_file", pattern).matches("read_file", path(subject)) is matches


@pytest.mark.parametrize(
    ("pattern", "subject", "matches"),
    [
        ("project/**", "project/testing.md", True),
        ("project/**", "project/notes/ci.md", True),
        ("project/**", "global/preferences.md", False),
        ("global/*.md", "global/preferences.md", True),
        ("global/*.md", "global/notes/a.md", False),
    ],
)
def test_memory_paths_match_as_paths_do(pattern: str, subject: str, matches: bool) -> None:
    rule = Rule("allow", "memory_write", pattern)
    assert rule.matches("memory_write", Subject(subject, "memory")) is matches


@pytest.mark.parametrize(
    ("pattern", "subject", "matches"),
    [
        ("db-migration", "db-migration", True),
        (" db-migration ", "db-migration", True),
        ("db-migration", "db-migrations", False),
        ("db-*", "db-migration", False),  # a name, not a glob (skills.md 7)
    ],
)
def test_skill_names_match_as_they_are(pattern: str, subject: str, matches: bool) -> None:
    rule = Rule("deny", "skill", pattern)
    assert rule.matches("skill", Subject(subject, "skill")) is matches


# ---- bash (3.3)


@pytest.mark.parametrize(
    "text",
    [
        "git status; rm -rf ~",
        "git status && rm -rf ~",
        "git status || true",
        "git status | sh",
        "git status &",
        "git status `rm -rf ~`",
        "git status $(rm -rf ~)",
        "git status > out",
        "git status < in",
        "git status\nrm -rf ~",
    ],
)
def test_an_allow_rule_never_matches_a_command_that_is_not_simple(text: str) -> None:
    assert not Rule("allow", "bash", "git status*").matches("bash", command(text))


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("git diff --stat", True),
        ("git diff src/a.py", True),
        ("git diff", False),
        ("git difftool", False),
    ],
)
def test_star_in_a_command_is_anything(text: str, matches: bool) -> None:
    assert Rule("allow", "bash", "git diff *").matches("bash", command(text)) is matches


@pytest.mark.parametrize(
    "text",
    [
        "git push --force",
        "make && git push --force origin main",
        "make; git push --force",
        "make || git push --force",
        "echo hi | git push --force",
        "sleep 1 & git push --force",
        "make\n  git push --force",
    ],
)
def test_a_deny_rule_matches_each_part_of_a_command(text: str) -> None:
    assert Rule("deny", "bash", "git push --force*").matches("bash", command(text))


def test_a_deny_rule_does_not_see_inside_substitutions() -> None:
    # A guard rail, not a sandbox (tool-policy.md 1): approval is what stops this one.
    assert not Rule("deny", "bash", "git push --force*").matches(
        "bash", command("echo $(git push --force)")
    )


# ---- the built-in rules (3.4)


@pytest.mark.parametrize(
    ("tool", "subject"),
    [
        (READ_FILE, ".env"),
        (READ_FILE, "config/.env"),
        (WRITE_FILE, ".env"),
        (WRITE_FILE, ".git/config"),
        (EDIT_FILE, ".env"),
        (EDIT_FILE, ".git/config"),
    ],
)
def test_the_built_in_rules_refuse(tool: Tool[Any], subject: str) -> None:
    assert decide(Policy(), tool, path(subject)).verdict == "deny"


def test_a_users_allow_rule_does_not_override_a_built_in_deny() -> None:
    rules = parse_rules(allow=["read_file(.env)", "write_file(.git/**)"])
    policy = Policy(rules, allowed_tools=frozenset({"write_file"}))
    assert decide(policy, READ_FILE, path(".env")).verdict == "deny"
    assert decide(policy, WRITE_FILE, path(".git/config")).verdict == "deny"


def test_the_built_in_rules_let_the_rest_through() -> None:
    assert decide(Policy(), READ_FILE, path(".env.example")) == Ruling("allow")
    assert decide(Policy(), WRITE_FILE, path(".github/ci.yml")) == Ruling("ask")


# ---- edit_file is judged as write_file (Tool.judged_as)


@pytest.mark.parametrize("kind", ["deny", "allow"])
def test_a_rule_for_write_file_is_one_for_edit_file_not_the_reverse(kind: Kind) -> None:
    for_writes, for_edits = Rule(kind, "write_file", "src/**"), Rule(kind, "edit_file", "src/**")
    a_file = path("src/a.py")
    assert decide(Policy((for_writes,)), EDIT_FILE, a_file) == Ruling(kind, "rule", for_writes)
    assert decide(Policy((for_edits,)), EDIT_FILE, a_file) == Ruling(kind, "rule", for_edits)
    assert decide(Policy((for_edits,)), WRITE_FILE, a_file) == Ruling("ask")


def test_edit_file_follows_the_mode_of_write_file() -> None:
    policy = Policy(allowed_tools=frozenset({"write_file"}))
    assert decide(policy, EDIT_FILE, path("src/a.py")) == Ruling("allow", "mode")
    assert decide(Policy(), EDIT_FILE, path("src/a.py")) == Ruling("ask")


# ---- the examples of tool-policy.md 5

RULES = parse_rules(
    deny=["bash(git push --force*)", "read_file(**/*.pem)"],
    allow=["bash(git status)", "bash(git diff *)", "bash(uv run pytest*)"],
)


@pytest.mark.parametrize(
    ("tool", "subject", "verdict", "by"),
    [
        (READ_FILE, path("src/app.py"), "allow", None),
        (READ_FILE, path(".env"), "deny", "rule"),
        (READ_FILE, path("certs/server.pem"), "deny", "rule"),
        (TASK_CREATE, None, "allow", None),
        (BASH, command("git status"), "allow", "rule"),
        (BASH, command("git status && rm -rf build"), "ask", None),
        (BASH, command("make && git push --force origin main"), "deny", "rule"),
        (WRITE_FILE, path(".git/config"), "deny", "rule"),
        (PLUGIN, None, "ask", None),
    ],
)
def test_the_designs_examples(
    tool: Tool[Any], subject: Subject | None, verdict: str, by: str | None
) -> None:
    ruling = decide(Policy(RULES), tool, subject)
    assert (ruling.verdict, ruling.by) == (verdict, by)


def test_with_bash_allowed_only_deny_rules_stand_guard() -> None:
    policy = Policy(RULES, allowed_tools=frozenset({"bash"}))
    assert decide(policy, BASH, command("git status && rm -rf build")) == Ruling("allow", "mode")
    assert decide(policy, BASH, command("git push --force")).verdict == "deny"


# ---- what allow_session remembers


def test_a_call_is_remembered_by_its_subject_or_else_its_input() -> None:
    assert call_key(path("src/a.py"), {"path": "./src/a.py"}) == "src/a.py"
    assert call_key(None, {"b": 1, "a": "é"}) == '{"a": "é", "b": 1}'


def test_a_deny_rule_for_a_path_ignores_case_and_an_allow_rule_does_not() -> None:
    """On a disk that ignores case, .ENV is .env."""
    for tool in (READ_FILE, WRITE_FILE, EDIT_FILE):
        assert decide(Policy(), tool, path("config/.ENV")).verdict == "deny"
    policy = Policy(rules=parse_rules(allow=["write_file(src/**)"]))
    assert decide(policy, WRITE_FILE, path("src/a.py")).verdict == "allow"
    assert decide(policy, WRITE_FILE, path("SRC/a.py")).verdict == "ask"

"""Policy: whether a tool call runs, is refused, or waits for a person (docs/design/tool-policy.md).

One session's Policy holds its rules, the tools the user set to allow, and what the person
allowed for the rest of the session. `decide` answers in this order; the first that holds
is the answer:

    1  a deny rule matches                deny    by rule
    2  the tool needs no approval         allow   (READ and SESSION effects)
    3  allowed earlier in this session    allow   by session
    4  an allow rule matches              allow   by rule
    5  the tool's mode is allow           allow   by mode
    6  anything else                      ask     a person

    policy = Policy(parse_rules(deny=["bash(git push --force*)"], allow=["bash(git status)"]))
    policy.decide(READ_FILE, Subject(".env", "path"), ".env")
    # Ruling(verdict="deny", by="rule", rule=Rule("deny", "read_file", "**/.env"))

A rule is `tool` (every call of it) or `tool(pattern)`, matched against the call's subject
(Tool.subject): for a path, a glob where * stays within a directory, ** spans any number
of them and ? is one character; for a bash command, a glob where * is anything at all.
An allow rule only ever matches a simple command (no ; & | ` $( > < or line break), and a
deny rule also matches each part of a command split at ; && || | & and line breaks. That
is a guard rail, not a sandbox: bash can always hide a command from a text match.

A tool may be judged as another (Tool.judged_as): what 3, 4 and 5 allow the other, and what
1 denies it, holds for it too. edit_file is judged as write_file, so `write_file(src/**)`
is about both, and `edit_file(src/**)` about edit_file only.

DEFAULT_RULES are always there; a user's allow rule cannot override them, as no allow
rule overrides a deny.
"""

import functools
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

if TYPE_CHECKING:
    from hare_code.agent.tools.base import Tool

type Kind = Literal["allow", "deny"]
type Verdict = Literal["allow", "deny", "ask"]
type SubjectKind = Literal["path", "command", "memory", "role", "skill"]

# The tool-name rule of the Anthropic API, as Tool checks it.
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
# What makes a bash command not simple: an allow rule never matches it.
_NOT_SIMPLE = re.compile(r"[;&|`<>\n]|\$\(")
# Where a bash command is split for deny rules.
_PARTS = re.compile(r"&&|\|\||[;|&\n]")


@dataclass(frozen=True, slots=True)
class Subject:
    """What a call acts on, for rules and allow_session (Tool.subject).

    path: relative to the workspace, "/"-separated, after symlinks and ".." are resolved
      ("." is the workspace itself). command: a bash command, as it will run. memory: a
      memory file as the model names it (project/testing.md, docs/design/memory.md 5.5).
      role: the role of a subagent the agent tool starts (executor), matched whole.
    """

    text: str
    kind: SubjectKind


@dataclass(frozen=True, slots=True)
class Rule:
    kind: Kind
    tool: str
    pattern: str | None = None  # None: every call of the tool

    @classmethod
    def parse(cls, kind: Kind, text: str) -> "Rule":
        """`tool` or `tool(pattern)`; ValueError saying what is wrong."""
        text = text.strip()
        name, paren, rest = text.partition("(")
        name = name.strip()
        if not _NAME.fullmatch(name):
            raise ValueError(f"{text!r}: a rule starts with a tool name, such as bash")
        if not paren:
            return cls(kind, name)
        if not rest.endswith(")"):
            raise ValueError(f'{text!r}: missing ")"')
        pattern = rest[:-1]
        if not pattern.strip():
            raise ValueError(f"{text!r}: the pattern is empty; leave out the () for every call")
        return cls(kind, name, pattern)

    def __str__(self) -> str:
        return self.tool if self.pattern is None else f"{self.tool}({self.pattern})"

    def matches(self, tool: str, subject: Subject | None) -> bool:
        if tool != self.tool:
            return False
        if self.pattern is None:
            return True
        if subject is None:
            return False
        if subject.kind in ("path", "memory"):  # memory paths match as file paths do
            # On a disk that ignores case, .ENV is .env: a deny rule holds for both.
            pattern = _path_glob(self.pattern, ignore_case=self.kind == "deny")
            return pattern.fullmatch(subject.text) is not None
        if subject.kind in ("role", "skill"):  # a name, matched as it is
            return self.pattern.strip() == subject.text
        if self.kind == "allow":
            return _simple(subject.text) and _matches_command(self.pattern, subject.text)
        parts = [subject.text, *(part.strip() for part in _PARTS.split(subject.text))]
        return any(_matches_command(self.pattern, part) for part in parts if part)


DEFAULT_RULES: Final[tuple[Rule, ...]] = (
    # API keys: read_file would send them to the LLM's provider as they are.
    Rule("deny", "read_file", "**/.env"),
    Rule("deny", "write_file", "**/.env"),
    # A broken .git breaks the whole repository.
    Rule("deny", "write_file", ".git/**"),
)


def parse_rules(*, deny: Iterable[str] = (), allow: Iterable[str] = ()) -> tuple[Rule, ...]:
    """DEFAULT_RULES, then these. ValueError names the one that is wrong:
    `allow[1]: 'bash(git diff *': missing ")"`."""
    rules = list(DEFAULT_RULES)
    groups: tuple[tuple[Kind, Iterable[str]], ...] = (("deny", deny), ("allow", allow))
    for kind, texts in groups:
        for i, text in enumerate(texts):
            try:
                rules.append(Rule.parse(kind, text))
            except ValueError as exc:
                raise ValueError(f"{kind}[{i}]: {exc}") from None
    return tuple(rules)


@dataclass(frozen=True, slots=True)
class Ruling:
    verdict: Verdict
    by: str | None = None  # rule, session, mode; None: ask, or a call that needs no approval
    rule: Rule | None = None  # the rule, when by is "rule"


@dataclass(slots=True)
class Policy:
    """One session's: its rules, the tools its user set to allow (their mode is allow),
    and the (tool, key) pairs allowed for the rest of the session; a tool judged as another
    is remembered under the other's name."""

    rules: Sequence[Rule] = DEFAULT_RULES
    allowed_tools: frozenset[str] = frozenset()
    _remembered: set[tuple[str, str]] = field(default_factory=set)

    def decide(self, tool: "Tool[Any]", subject: Subject | None, key: str) -> Ruling:
        """key: what allow_session remembers the call by (call_key)."""
        judged_as = tool.judged_as or tool.name
        names = {tool.name, judged_as}
        for rule in self.rules:
            if rule.kind == "deny" and any(rule.matches(name, subject) for name in names):
                return Ruling("deny", "rule", rule)
        if not tool.needs_approval:
            return Ruling("allow")
        if (judged_as, key) in self._remembered:
            return Ruling("allow", "session")
        for rule in self.rules:
            if rule.kind == "allow" and any(rule.matches(name, subject) for name in names):
                return Ruling("allow", "rule", rule)
        if names & self.allowed_tools:
            return Ruling("allow", "mode")
        return Ruling("ask")

    def remember(self, tool: str, key: str) -> None:
        """allow_session: the same call of this tool (the one it is judged as, if any) runs
        without asking from now on."""
        self._remembered.add((tool, key))


def call_key(subject: Subject | None, tool_input: dict[str, Any]) -> str:
    """What allow_session remembers a call by: its subject, or without one its input as
    the person saw it."""
    if subject is not None:
        return subject.text
    return json.dumps(tool_input, ensure_ascii=False, sort_keys=True)


def _simple(command: str) -> bool:
    return _NOT_SIMPLE.search(command) is None


def _matches_command(pattern: str, command: str) -> bool:
    return _command_glob(pattern).fullmatch(command) is not None


@functools.cache
def _command_glob(pattern: str) -> re.Pattern[str]:
    parts = []
    for char in pattern:
        if char == "*":
            parts.append(".*")
        elif char == "?":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.compile("".join(parts), re.DOTALL)


@functools.cache
def _path_glob(pattern: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    parts = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            parts.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(parts), re.DOTALL | (re.IGNORECASE if ignore_case else 0))

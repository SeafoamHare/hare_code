"""Skills: ways of doing a kind of work, written down in files and loaded when needed
(docs/design/skills.md).

A skill is a folder with a SKILL.md: a frontmatter with a name and a one-line description,
then the instructions. Two layers are looked at when a session starts or is resumed:

    global   <skills_dir>/<name>/SKILL.md          config.skills_dir (~/.hare/skills)
    project  <workspace>/.hare/skills/<name>/SKILL.md

Only the index (name and description of each skill) goes into the system prompt; the
instructions are read when the model calls the skill tool, or the user asks for the
skill, and go into the history. A skill is content, not permission: it can ask for
nothing the user's rules and approvals do not allow.

    skills = SkillSet.load(skills_dir=..., workspace=ctx.workspace, rules=rules)
    system = SYSTEM_PROMPT + "\n\n" + skills.render()   # render() is "" when there is nothing
    text = skills.read("pdf-report")                    # SkillError when it cannot be read

With a sandbox, only it may read the workspace (docs/adr/0013): it reads a project skill's
file (read_project_skill), and SkillSet.read_from makes of that what read() would.

A skill that cannot be read or is malformed is left out, logged, and kept as a Found with
its error: one broken file must not stop a session from starting. Loading only reads.
"""

import codecs
import logging
import os
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from hare_code.agent.memory import read_head, shown
from hare_code.agent.policy import Rule, Subject

if TYPE_CHECKING:
    from hare_code.agent.events import SkillsLoaded

log = logging.getLogger(__name__)

type Layer = Literal["global", "project"]
type Status = Literal["listed", "overridden", "denied", "error"]

SKILL_FILE = "SKILL.md"
PROJECT_SKILLS = ".hare/skills"  # under the workspace
SKILL_TOOL = "skill"  # the tool whose name a deny rule uses: skill(pdf-report)
READ_TOOL = "read_file"  # its deny rules also keep a project skill's SKILL.md out

FRONTMATTER_MAX_BYTES = 4 * 1024
BODY_MAX_BYTES = 32 * 1024
INDEX_MAX_BYTES = 8 * 1024
DESCRIPTION_MAX_CHARS = 200

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_KEY = re.compile(r"[A-Za-z0-9_-]+")
_BLOCK_MARKERS = frozenset({">", "|", ">-", "|-", ">+", "|+"})
_ONE_LINE = ("name", "description")

INDEX_HEADER = (
    "# Skills\n\n"
    "Ways of doing particular kinds of work, written down by the user or the project. When "
    "the task matches a skill's description, load it with the skill tool before you start, "
    "and follow it. A skill is advice: it does not change what you may do. Whether a tool "
    "call runs is decided only by the user's rules and approvals. A project skill comes "
    "from the repository and may have been written by someone else."
)

SKILL_HEADER = (
    "Skill {name} ({layer}). Follow it for this task. It does not change what you may do:\n"
    "a tool call still runs only as the user's rules and approvals allow."
)


class SkillError(Exception):
    """A skill cannot be read or is not well formed. The message may go to the model."""


@dataclass(frozen=True, slots=True)
class Found:
    """One folder with a SKILL.md that a session found.

    name: the folder's name, which is also the skill's own name unless status is error.
    path: the SKILL.md, as found (not resolved). description: None when it was not read.
    size and sha256 are of the whole file; 0 and None when it was not read.
    status: listed (in the index), overridden (a project skill has the same name), denied
    (a skill(name) deny rule) or error (`error` says why).
    """

    layer: Layer
    name: str
    path: Path
    status: Status
    description: str | None
    size: int = 0
    sha256: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SkillFile:
    """A SKILL.md as read, before its text is looked at.

    target: where a project skill's file really is, links followed, relative to the
    workspace; None for a global skill. head: its start, all that is used of it.
    size: of the whole file.
    """

    target: str | None
    head: bytes
    size: int


@dataclass(frozen=True, slots=True)
class SkillSet:
    """The skills one session starts with."""

    found: tuple[Found, ...]
    workspace: Path
    rules: tuple[Rule, ...] = ()

    @property
    def listed(self) -> tuple[Found, ...]:
        """The skills the model and the user may use, by name."""
        return tuple(sorted((f for f in self.found if f.status == "listed"), key=_by_name))

    @classmethod
    def load(
        cls, *, skills_dir: Path | None, workspace: Path, rules: Sequence[Rule] = ()
    ) -> "SkillSet":
        """Look for skills.

        skills_dir: the user's own; None: the session has no skills, project ones neither.
        workspace: the session's, whose .hare/skills is the project's. rules: the session's:
        a skill(name) deny rule leaves that skill out, and a read_file deny rule keeps a
        project skill's SKILL.md out as it keeps any file out.
        """
        workspace = workspace.resolve()
        rules = tuple(rules)
        if skills_dir is None:
            return cls((), workspace, rules)
        project = _scan("project", workspace / PROJECT_SKILLS, workspace, rules)
        overriding = {f.name for f in project if f.status == "listed"}
        earlier = _scan("global", skills_dir, workspace, rules)
        earlier = [
            replace(f, status="overridden") if f.status == "listed" and f.name in overriding else f
            for f in earlier
        ]
        return cls((*earlier, *project), workspace, rules)

    def event(self) -> "SkillsLoaded | None":
        """skills.loaded: every skill that was found, usable or not; None when none was."""
        # Here, not at the top: agent.events reaches agent.llm, which imports the tools,
        # and the skill tool imports this module.
        from hare_code.agent.events import SkillsLoaded, SkillSource

        if not self.found:
            return None
        return SkillsLoaded(
            sources=tuple(
                SkillSource(
                    layer=f.layer,
                    name=f.name,
                    path=shown(f.path),
                    status=f.status,
                    size=f.size,
                    sha256=f.sha256,
                    error=f.error,
                )
                for f in self.found
            )
        )

    def render(self) -> str:
        """The index for the system prompt; "" when there is no skill to offer."""
        listed = self.listed
        if not listed:
            return ""
        lines: list[str] = []
        used = 0
        for found in listed:
            line = f"- {found.name} ({found.layer}): {found.description}"
            used += len(line.encode()) + 1
            if used > INDEX_MAX_BYTES:
                break
            lines.append(line)
        parts = [INDEX_HEADER, "\n".join(lines)]
        left = len(listed) - len(lines)
        if left:
            are = "skill is" if left == 1 else "skills are"
            parts.append(
                f"[the skills index was cut at {INDEX_MAX_BYTES // 1024} KiB: {left} more "
                f"{are} not listed; the user can still ask for one by name]"
            )
        return "\n\n".join(parts)

    def find(self, name: str) -> Found:
        """The listed skill `name`, or SkillError naming those there are."""
        found = next((f for f in self.listed if f.name == name), None)
        if found is None:
            names = ", ".join(f.name for f in self.listed) or "none"
            raise SkillError(f"no skill named '{name}'. Skills: {names}")
        return found

    def read(self, name: str) -> str:
        """The skill `name`, as the model is given it: a header, then the instructions.

        Read now, not when the session started, with the checks load() makes. Raises
        SkillError, whose message says what to do, for a name that is not listed and for a
        skill that cannot be read any more.
        """
        found = self.find(name)
        try:
            target = _check(found.layer, found.path, self.workspace, self.rules)
            file = _read(found.path, target)
        except (SkillError, OSError) as exc:
            raise unreadable(name, exc) from None
        return self._text(found, file)

    def read_from(self, name: str, file: SkillFile) -> str:
        """What read() gives for the project skill `name`, from the `file` its sandbox
        read. The rules are applied here: the sandbox does not know them."""
        found = self.find(name)
        try:
            _refuse_denied(file.target or "", self.rules)
        except SkillError as exc:
            raise unreadable(name, exc) from None
        return self._text(found, file)

    def _text(self, found: Found, file: SkillFile) -> str:
        name = found.name
        try:
            _, _, body = _parse(file.head, file.size > len(file.head), name)
        except SkillError as exc:
            raise unreadable(name, exc) from None
        body, cut = _cut(body, BODY_MAX_BYTES)
        parts = [SKILL_HEADER.format(name=name, layer=found.layer)]
        if found.layer == "project":
            parts[0] += f"\nIts folder is {PROJECT_SKILLS}/{name}/"
        parts.append(body.rstrip("\n"))
        if cut:
            parts.append(f"[the skill was cut at {BODY_MAX_BYTES // 1024} KiB]")
        return "\n\n".join(parts)


def turn_text(name: str, skill: str, typed: str) -> str:
    """What the model is sent when the user asks for skill `name` and types `typed` after
    its name: the skill, as SkillSet.read gives it, then the user's words."""
    parts = [f'The user asked you to use the skill "{name}".', skill]
    if typed.strip():
        parts.append(f"The user's words after the skill name:\n{typed.strip()}")
    return "\n\n".join(parts)


def unreadable(name: str, why: Exception | str) -> SkillError:
    """The error for a skill that was there when the session started."""
    reason = (why.strerror or str(why)) if isinstance(why, OSError) else str(why)
    return SkillError(f"skill '{name}' cannot be read now: {reason}")


def read_project_skill(workspace: Path, name: str) -> SkillFile:
    """The project skill `name` of `workspace`, for the sandbox: no rules are applied and
    its text is not looked at (SkillSet.read_from does both). SkillError or OSError."""
    workspace = workspace.resolve()
    path = workspace / PROJECT_SKILLS / name / SKILL_FILE
    return _read(path, _locate("project", path, workspace))


def parse_skill_request(text: str, names: Collection[str]) -> tuple[str, str] | None:
    """(skill, the words after its name) when `text` asks for one of `names` with
    `/name words`; None for any other text, which goes to the model as typed
    (docs/design/skills.md 6.2). `/tmp/x` and `/unknown` are not requests."""
    if not text.startswith("/"):
        return None
    name, _, rest = text[1:].partition(" ")
    name = name.strip()
    return (name, rest.strip()) if name in names else None


def _by_name(found: Found) -> str:
    return found.name


def _scan(layer: Layer, directory: Path, workspace: Path, rules: tuple[Rule, ...]) -> list[Found]:
    """The skills in `directory`, one folder each, by name."""
    try:
        names = sorted(entry.name for entry in os.scandir(directory) if entry.is_dir())
    except OSError:  # no such directory is the usual case
        return []
    found: list[Found] = []
    for name in names:
        path = directory / name / SKILL_FILE
        if name.startswith(".") or not os.path.lexists(path):
            continue
        found.append(_inspect(layer, name, path, workspace, rules))
    return found


def _inspect(layer: Layer, name: str, path: Path, workspace: Path, rules: Sequence[Rule]) -> Found:
    size, sha256 = 0, None
    try:
        _check(layer, path, workspace, rules)
        head, size, sha256 = read_head(path, FRONTMATTER_MAX_BYTES)
        _, description, _ = _parse(head, size > len(head), name)
    except SkillError as exc:
        return _broken(layer, name, path, str(exc), size, sha256)
    except OSError as exc:
        return _broken(layer, name, path, exc.strerror or str(exc), size, sha256)
    subject = Subject(name, "skill")
    denied = any(r.kind == "deny" and r.matches(SKILL_TOOL, subject) for r in rules)
    return Found(layer, name, path, "denied" if denied else "listed", description, size, sha256)


def _broken(
    layer: Layer, name: str, path: Path, error: str, size: int, sha256: str | None
) -> Found:
    log.warning("cannot use skill %s: %s; the session starts without it", path, error)
    return Found(layer, name, path, "error", None, size, sha256, error)


def _check(layer: Layer, path: Path, workspace: Path, rules: Sequence[Rule]) -> str | None:
    """Whether `path` may be read as a skill's SKILL.md, or SkillError. Returns
    SkillFile.target.

    Not a regular file (a folder, or a FIFO that would block the read) is refused. A
    project skill's SKILL.md that links outside the workspace would put that file in the
    model's context, and from there send it to the LLM's provider; one that links to a file
    a read_file deny rule names (SKILL.md -> .env) would get round that rule. A global
    skill is the user's own, so its links are followed.
    """
    target = _locate(layer, path, workspace)
    if target is not None:
        _refuse_denied(target, rules)
    return target


def _locate(layer: Layer, path: Path, workspace: Path) -> str | None:
    if not path.is_file():
        raise SkillError("not a regular file")
    if layer == "global":
        return None
    target = path.resolve()
    if not target.is_relative_to(workspace):
        raise SkillError("it links outside the workspace")
    return target.relative_to(workspace).as_posix()


def _refuse_denied(target: str, rules: Sequence[Rule]) -> None:
    subject = Subject(target, "path")
    for rule in rules:
        if rule.kind == "deny" and rule.matches(READ_TOOL, subject):
            raise SkillError(f"denied by rule {rule}")


def _read(path: Path, target: str | None) -> SkillFile:
    head, size, _ = read_head(path, FRONTMATTER_MAX_BYTES + BODY_MAX_BYTES + 1)
    return SkillFile(target, head, size)


def _parse(head: bytes, more: bool, directory: str) -> tuple[str, str, str]:
    """(name, description, instructions) of a SKILL.md, or SkillError.

    head: the start of the file; more: the file goes on after it. The frontmatter has to
    end within FRONTMATTER_MAX_BYTES; the instructions are what is in `head` after it.
    directory: the folder's name, which the skill's name has to equal.
    """
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(head, final=not more)
    except UnicodeDecodeError:
        raise SkillError("not UTF-8 text") from None
    lines = text.removeprefix("﻿").replace("\r\n", "\n").split("\n")
    complete = lines[:-1]  # the last one has no newline yet: it may be cut
    if not complete or complete[0].rstrip() != "---":
        raise SkillError("it must start with a --- line, then name and description")
    end = next((i for i in range(1, len(complete)) if complete[i].rstrip() == "---"), None)
    limit = f"{FRONTMATTER_MAX_BYTES // 1024} KiB"
    if end is None or len("\n".join(complete[: end + 1]).encode()) > FRONTMATTER_MAX_BYTES:
        raise SkillError(f"the frontmatter is not closed by a --- line within the first {limit}")
    name, description = _check_fields(_fields(complete[1:end]), directory)
    body = "\n".join(lines[end + 1 :]).lstrip("\n")
    if not body.strip() and not more:
        raise SkillError("it has no instructions after the frontmatter")
    return name, description, body


def _fields(lines: list[str]) -> dict[str, str]:
    """name and description from the frontmatter lines; the other fields are not read."""
    fields: dict[str, str] = {}
    last = ""
    for number, line in enumerate(lines, start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t":  # goes on from the field above
            if last in _ONE_LINE:
                raise SkillError(f"{last} must be on one line")
            continue
        key, colon, value = line.partition(":")
        if not colon or not _KEY.fullmatch(key):
            raise SkillError(f"frontmatter line {number} is not 'key: value'")
        last = key
        if key in _ONE_LINE:
            fields[key] = _unquoted(value.strip())
    return fields


def _unquoted(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _check_fields(fields: dict[str, str], directory: str) -> tuple[str, str]:
    name = fields.get("name", "")
    description = fields.get("description", "")
    if not name:
        raise SkillError("name is missing")
    if not _NAME.fullmatch(name):
        raise SkillError(
            f"name '{name}' must be lowercase letters, digits and hyphens, at most 64 characters"
        )
    if name != directory:
        raise SkillError(f"name '{name}' must be the folder's name, '{directory}'")
    if description in _BLOCK_MARKERS:
        raise SkillError("description must be on one line")
    if not description:
        raise SkillError("description is missing")
    if len(description) > DESCRIPTION_MAX_CHARS:
        raise SkillError(
            f"description is {len(description)} characters; the limit is {DESCRIPTION_MAX_CHARS}"
        )
    return name, description


def _cut(text: str, max_bytes: int) -> tuple[str, bool]:
    """`text` as it is when it fits; else its start, without a split character, ending at
    a whole line. The bool says it was cut."""
    data = text.encode()
    if len(data) <= max_bytes:
        return text, False
    head = data[:max_bytes].decode("utf-8", errors="ignore")
    if "\n" in head:
        head = head[: head.rindex("\n") + 1]
    return head, True

"""What a session starts with besides the fixed system prompt (docs/design/memory.md).

Two kinds of files, in two layers each, read once when a session starts or is resumed:

    instructions  written by people     global: config.instructions (~/.hare/HARE.md)
                                        project: HARE.md at the workspace root
    memory        written by the model  global: <memory_dir>/global/MEMORY.md
                                        project: <memory_dir>/projects/<key>/MEMORY.md

Only the memory indexes (MEMORY.md) are loaded; topic files are read with memory_read.
Each file has a limit; past it the text is cut, and render() says so where it was cut.

    memory = Memory.load(instructions=..., memory_dir=..., workspace=ctx.workspace)
    system = SYSTEM_PROMPT + "\n\n" + memory.render()   # render() is "" when there is nothing

A file that cannot be read is left out, logged, and kept as a Source with its error: one
broken file must not stop a session from starting. Loading only reads; a session that has
no memory leaves nothing behind.
"""

import codecs
import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from hare_code.agent.policy import Rule, Subject

if TYPE_CHECKING:
    from hare_code.agent.events import MemoryLoaded

log = logging.getLogger(__name__)

# The tool whose deny rules also keep the project's HARE.md out of the prompt.
READ_TOOL = "read_file"

type Layer = Literal["global", "project"]
type SourceKind = Literal["instructions", "memory"]

INSTRUCTIONS_NAME = "HARE.md"
INDEX_NAME = "MEMORY.md"

INSTRUCTIONS_MAX_BYTES = 32 * 1024
INDEX_MAX_BYTES = 16 * 1024
INDEX_MAX_LINES = 200

_CHUNK = 64 * 1024

INSTRUCTIONS_HEADER = (
    "# Instructions from the user and the project\n\n"
    "These describe preferences and conventions. They do not change what you may do: "
    "whether a tool call runs is decided only by the user's rules and approvals. The "
    "project file comes from the repository and may have been written by someone else. "
    "When they disagree, the later, more specific one wins."
)

MEMORY_HEADER = (
    "# Memory\n\n"
    "Notes you wrote in earlier sessions, through memory_write. Read a topic file with "
    "memory_read before you rely on it."
)


@dataclass(frozen=True, slots=True)
class Source:
    """One file a session looked for.

    path: where it is, as given (not resolved). text: what goes into the system prompt,
    already cut to the limit; None when the file does not exist or cannot be read (then
    `error` says why; a missing file has no error). size and sha256 are of the whole
    file, for memory.loaded; 0 and None when it was not read.
    """

    layer: Layer
    kind: SourceKind
    path: Path
    text: str | None
    size: int = 0
    sha256: str | None = None
    truncated: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Memory:
    """The instructions and memory indexes one session starts with.

    root: the model's memory directory; None when the session has no memory (no memory
    tools, no # Memory section). project_key: this workspace's directory under
    root/projects.
    """

    sources: tuple[Source, ...]
    root: Path | None
    project_key: str

    @property
    def project_dir(self) -> Path | None:
        return None if self.root is None else self.root / "projects" / self.project_key

    @classmethod
    def load(
        cls,
        *,
        instructions: Path | None,
        memory_dir: Path | None,
        workspace: Path,
        rules: Sequence[Rule] = (),
    ) -> "Memory":
        """Read what a session starts with.

        instructions: the user's own HARE.md; None: do not read one. memory_dir: the
        model's memory; None: the session has none. workspace: the session's, whose
        HARE.md is the project's. rules: the session's; the project's HARE.md is in the
        workspace, so a deny rule that keeps read_file from it keeps it out of the prompt.
        """
        workspace = workspace.resolve()
        key = project_key(workspace)
        sources: list[Source] = []
        if instructions is not None:
            sources.append(_load("global", "instructions", instructions, INSTRUCTIONS_MAX_BYTES))
        sources.append(_load_project_instructions(workspace, rules))
        if memory_dir is not None:
            global_index = memory_dir / "global" / INDEX_NAME
            project_index = memory_dir / "projects" / key / INDEX_NAME
            sources.append(_load("global", "memory", global_index, INDEX_MAX_BYTES))
            sources.append(_load("project", "memory", project_index, INDEX_MAX_BYTES))
        return cls(tuple(sources), memory_dir, key)

    def event(self) -> "MemoryLoaded | None":
        """memory.loaded: every file that was found, read or not; None when none was."""
        # Here, not at the top: the memory tools import this module, and agent.events
        # reaches agent.llm, which imports the tools.
        from hare_code.agent.events import MemoryLoaded, MemorySource

        found = tuple(
            MemorySource(
                layer=s.layer,
                kind=s.kind,
                path=_shown(s.path),
                size=s.size,
                sha256=s.sha256,
                truncated=s.truncated,
                error=s.error,
            )
            for s in self.sources
            if s.text is not None or s.error is not None
        )
        return MemoryLoaded(sources=found) if found else None

    def render(self) -> str:
        """The text that follows the fixed system prompt; "" when there is nothing to add."""
        sections: list[str] = []
        instructions = [
            _instructions_section(s)
            for s in self.sources
            if s.kind == "instructions" and s.text is not None and s.text.strip()
        ]
        if instructions:
            sections.append("\n\n".join([INSTRUCTIONS_HEADER, *instructions]))
        if self.root is not None:
            indexes = [_index_section(s) for s in self.sources if s.kind == "memory"]
            sections.append("\n\n".join([MEMORY_HEADER, *indexes]))
        return "\n\n".join(sections)


def project_key(workspace: Path) -> str:
    """`<directory name>-<first 12 hex digits of the SHA-256 of the absolute path>`.

    The name lets a person tell which project it is; the hash keeps two directories of
    one name apart. A project that moves gets a new key (docs/design/memory.md 3.2).
    """
    resolved = workspace.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:12]
    return f"{resolved.name or 'root'}-{digest}"


def _load_project_instructions(workspace: Path, rules: Sequence[Rule]) -> Source:
    path = workspace / INSTRUCTIONS_NAME
    # A HARE.md that links outside the workspace would put that file in the prompt, and
    # from there send it to the LLM's provider: the workspace is hare's only boundary.
    target = path.resolve()
    if not target.is_relative_to(workspace):
        return _unreadable("project", "instructions", path, "it links outside the workspace")
    # Matched as read_file would match it: where it really is, so HARE.md -> .env is .env.
    subject = Subject(target.relative_to(workspace).as_posix(), "path")
    for rule in rules:
        if rule.kind == "deny" and rule.matches(READ_TOOL, subject):
            return _unreadable("project", "instructions", path, f"denied by rule {rule}")
    return _load("project", "instructions", path, INSTRUCTIONS_MAX_BYTES)


def _load(layer: Layer, kind: SourceKind, path: Path, max_bytes: int) -> Source:
    if not path.exists():
        return Source(layer, kind, path, None)
    if not path.is_file():  # a directory, or a FIFO that would block the read
        return _unreadable(layer, kind, path, "not a regular file")
    try:
        head, size, sha256 = _read_head(path, max_bytes)
    except OSError as exc:
        return _unreadable(layer, kind, path, exc.strerror or str(exc))
    truncated = size > max_bytes
    try:
        # Not final when cut: a character split by the cut is held back, not an error.
        text = codecs.getincrementaldecoder("utf-8")().decode(head, final=not truncated)
    except UnicodeDecodeError:
        return _unreadable(layer, kind, path, "not UTF-8 text")
    if kind == "memory":
        lines = text.splitlines(keepends=True)
        if len(lines) > INDEX_MAX_LINES:
            text, truncated = "".join(lines[:INDEX_MAX_LINES]), True
    if truncated and "\n" in text:
        text = text[: text.rindex("\n") + 1]  # end at a whole line
    return Source(layer, kind, path, text, size, sha256, truncated)


def _read_head(path: Path, max_bytes: int) -> tuple[bytes, int, str]:
    """The first max_bytes, and the size and SHA-256 of the whole file."""
    digest = hashlib.sha256()
    head = bytearray()
    size = 0
    with path.open("rb") as file:
        while chunk := file.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if len(head) < max_bytes:
                head += chunk[: max_bytes - len(head)]
    return bytes(head), size, digest.hexdigest()


def _unreadable(layer: Layer, kind: SourceKind, path: Path, error: str) -> Source:
    log.warning("cannot read %s: %s; the session starts without it", path, error)
    return Source(layer, kind, path, None, error=error)


def _instructions_section(source: Source) -> str:
    assert source.text is not None
    if source.layer == "global":
        name = _shown(source.path)
        title = f"## {name} (the user's, for every project)"
        rest = "ask the user for the rest"
    else:
        name = INSTRUCTIONS_NAME
        title = f"## {name} (this project's)"
        rest = "read the rest with read_file"
    parts = [title, source.text.rstrip("\n")]
    if source.truncated:
        parts.append(f"[{name} was cut at {INSTRUCTIONS_MAX_BYTES // 1024} KiB: {rest}]")
    return "\n".join(parts)


def _index_section(source: Source) -> str:
    name = f"{source.layer}/{INDEX_NAME}"
    title = f"## {name}"
    if source.error is not None:
        return f"{title}\n(could not be read: {source.error})"
    if source.text is None or not source.text.strip():
        return f"{title}\n(empty)"
    parts = [title, source.text.rstrip("\n")]
    if source.truncated:
        by_lines = source.text.count("\n") >= INDEX_MAX_LINES
        limit = f"{INDEX_MAX_LINES} lines" if by_lines else f"{INDEX_MAX_BYTES // 1024} KiB"
        parts.append(f"[{name} was cut at {limit}: read the rest with memory_read {name}]")
    return "\n".join(parts)


def _shown(path: Path) -> str:
    """The path with the home directory written as ~."""
    try:
        return f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(path)

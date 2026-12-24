"""memory_read and memory_write: the model's notes between sessions (docs/design/memory.md 5).

    memory_read   path="project"                       -> project/MEMORY.md  120 bytes ...
    memory_read   path="project/testing.md"            -> the file as it is
    memory_write  path="project/testing.md"  command="create"  content="..."
    memory_write  path="project/testing.md"  command="str_replace"  old="..."  new="..."
    memory_write  path="project/old.md"      command="delete"

Paths start with global/ (the user's, every project's sessions read it) or project/ (this
workspace's only), then at most two lowercase names, the last a .md file. Under the
session's memory root they are global/... and projects/<key>/...; the model never sees
the root or the key, and cannot reach another project's memory.

Reading asks no one. Every write is shown to the user as a diff first, like write_file:
a note in global/ reaches every later session of every project, so a write prompted by
something the model read must never get there unseen. As in write_file, the file's
SHA-256 is taken when the user is asked, and the write refused if it changed meanwhile
(another session wrote the same note). Writes are atomic; directories are 0700 and files
0600, as the session files are: the notes are the user's.
"""

import asyncio
import difflib
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hare_code.agent.approval import Shown
from hare_code.agent.memory import INDEX_NAME
from hare_code.agent.policy import Subject
from hare_code.agent.tools.base import (
    CURRENT_CALL_ID,
    CURRENT_SHOWN,
    Effect,
    Tool,
    ToolContext,
    ToolError,
)
from hare_code.agent.tools.write_file import replace_file

log = logging.getLogger(__name__)

MEMORY_FILE_MAX_BYTES = 16 * 1024
GLOBAL_WARNING = "global memory: every later session of every project starts with it"

_LAYERS = ("global", "project")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
_MAX_DEPTH = 2  # names under the layer: project/testing.md, project/notes/ci.md
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_PATH_RULE = (
    "memory paths are global/ or project/, then MEMORY.md or at most two lowercase names "
    "([a-z0-9._-], not starting with a dot), the last one a .md file"
)


@dataclass(frozen=True, slots=True)
class _Where:
    shown: str  # as the model writes it, normalized: project/notes/ci.md
    layer: Literal["global", "project"]
    names: tuple[str, ...]  # under the layer
    target: Path  # under the root, symlinks resolved


def _where(path: str, ctx: ToolContext, *, file: bool) -> _Where:
    """Where `path` is, or ToolError saying what memory paths may be."""
    memory = ctx.memory
    if memory is None or memory.root is None or memory.project_dir is None:
        raise ToolError("this session has no memory")
    layer, *names = path.strip().rstrip("/").split("/")
    is_index = names == [INDEX_NAME]  # the one name that is not lowercase
    bad = (
        layer not in _LAYERS
        or len(names) > _MAX_DEPTH
        or not (is_index or all(_NAME.fullmatch(name) for name in names))
        or (file and (not names or not names[-1].endswith(".md")))
    )
    if bad:
        raise ToolError(f"{path}: {_PATH_RULE}")
    base = memory.root / "global" if layer == "global" else memory.project_dir
    target = base.joinpath(*names).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ToolError(f"{path} links outside the memory directory")
    shown = "/".join([layer, *names])
    return _Where(shown, "global" if layer == "global" else "project", tuple(names), target)


# ---- memory_read


class MemoryReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1,
        max_length=200,
        description="A file (project/testing.md) or a directory to list (global, project)",
    )


async def memory_read(args: MemoryReadInput, ctx: ToolContext) -> str:
    where = _where(args.path, ctx, file=False)
    return await asyncio.to_thread(_read, where)


def _read(where: _Where) -> str:
    target = where.target
    if target.is_dir() or (not where.names and not target.exists()):
        return _list(where)
    if not where.names[-1].endswith(".md"):
        raise ToolError(f"{where.shown}: {_PATH_RULE}")
    if not target.exists():
        directory = where.shown.rsplit("/", 1)[0]
        raise ToolError(f"not found: {where.shown}. memory_read {directory} lists what there is")
    if not target.is_file():
        raise ToolError(f"{where.shown} is not a regular file")
    return _text(target, where.shown)


def _list(where: _Where) -> str:
    target = where.target
    files = sorted(p for p in target.rglob("*.md") if p.is_file()) if target.is_dir() else []
    if not files:
        return f"{where.shown}/ is empty"
    return "\n".join(
        f"{where.shown}/{p.relative_to(target).as_posix()}  {p.stat().st_size} bytes" for p in files
    )


def _text(target: Path, shown: str) -> str:
    raw = target.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError(f"{shown} is not UTF-8 text") from None


async def read_subject(args: MemoryReadInput, ctx: ToolContext) -> Subject:
    return Subject(_where(args.path, ctx, file=False).shown, "memory")


MEMORY_READ = Tool(
    name="memory_read",
    description=(
        "Read your memory: notes you wrote in earlier sessions. path is a file "
        "(project/testing.md) or a directory to list (global, project). global/ holds the "
        "user's own preferences, for every project; project/ holds what you learned about "
        "this project. Each starts from its MEMORY.md, an index you already see."
    ),
    params_model=MemoryReadInput,
    func=memory_read,
    effect=Effect.READ,
    idempotent=True,
    subject=read_subject,
    runs_in="core",
)


# ---- memory_write


class MemoryWriteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1, max_length=200, description="The file: global/<name>.md or project/<name>.md"
    )
    command: Literal["create", "str_replace", "delete"] = Field(
        description=(
            "create: write the whole file, new or replacing it. str_replace: change `old`, "
            "which must occur exactly once, to `new`. delete: remove the file"
        )
    )
    description: str = Field(
        min_length=1,
        max_length=200,
        description="What this note is for, in a few words; shown to the user who approves it",
    )
    content: str | None = Field(None, description="For create: the whole file")
    old: str | None = Field(None, min_length=1, description="For str_replace: the text to change")
    new: str | None = Field(None, description="For str_replace: what it becomes")

    @model_validator(mode="after")
    def _fields_of_the_command(self) -> Self:
        given = {name for name in ("content", "old", "new") if getattr(self, name) is not None}
        wanted = {"create": {"content"}, "str_replace": {"old", "new"}, "delete": set[str]()}
        if given != wanted[self.command]:
            needs = ", ".join(sorted(wanted[self.command])) or "nothing else"
            raise ValueError(f"{self.command} takes {needs}")
        return self


@dataclass(frozen=True, slots=True)
class _Plan:
    where: _Where
    old: str | None  # None: the file does not exist
    base: str | None  # SHA-256 of its bytes; None: it does not exist
    new: str | None  # None: delete


async def describe(args: MemoryWriteInput, ctx: ToolContext) -> Shown:
    plan = await asyncio.to_thread(_plan, args, ctx)
    return Shown(
        command=f"{args.command} memory {plan.where.shown}",
        description=args.description,
        warnings=(GLOBAL_WARNING,) if plan.where.layer == "global" else (),
        diff=_diff(plan),
        base=plan.base,
    )


async def memory_write(args: MemoryWriteInput, ctx: ToolContext) -> str:
    approved = CURRENT_SHOWN.get()
    # A cancel does not stop the thread, so the write still finishes whole, or fails whole.
    return await asyncio.to_thread(_write, args, ctx, approved)


def _write(args: MemoryWriteInput, ctx: ToolContext, approved: Shown | None) -> str:
    plan = _plan(args, ctx)
    shown, target = plan.where.shown, plan.where.target
    if approved is not None and approved.base != plan.base:
        raise ToolError(
            f"{shown} changed while waiting for approval; nothing was written. "
            "Read it again before writing."
        )
    if plan.new is None:
        target.unlink()
    else:
        assert ctx.memory is not None and ctx.memory.root is not None  # _where checked
        # Resolved, as target is: a root reached through a symlink must still be found.
        _make_dirs(target.parent, ctx.memory.root.resolve())
        replace_file(target, plan.new, _FILE_MODE)
    log.info(
        "memory write",
        extra={"id": CURRENT_CALL_ID.get(), "path": shown, "command": args.command},
    )
    return _done(args, plan)


def _plan(args: MemoryWriteInput, ctx: ToolContext) -> _Plan:
    where = _where(args.path, ctx, file=True)
    target = where.target
    if target.is_dir():
        raise ToolError(f"{where.shown} is a directory, not a file")
    exists = target.exists()
    if exists and not target.is_file():
        raise ToolError(f"{where.shown} is not a regular file")
    old = _text(target, where.shown) if exists else None
    base = hashlib.sha256(target.read_bytes()).hexdigest() if exists else None
    match args.command:
        case "create":
            assert args.content is not None
            new: str | None = args.content
        case "str_replace":
            assert args.old is not None and args.new is not None
            if old is None:
                raise ToolError(f"not found: {where.shown} (use command=create)")
            count = old.count(args.old)
            if count != 1:
                found = "not found" if count == 0 else f"found {count} times"
                raise ToolError(
                    f"old is {found} in {where.shown}; it must occur exactly once. "
                    "Read the file, then give old as it is there, with enough around it"
                )
            new = old.replace(args.old, args.new)
        case "delete":
            if old is None:
                raise ToolError(f"not found: {where.shown}")
            new = None
    if new is not None and len(new.encode()) > MEMORY_FILE_MAX_BYTES:
        raise ToolError(
            f"{where.shown} would be {len(new.encode())} bytes; a memory file is at most "
            f"{MEMORY_FILE_MAX_BYTES} bytes. Keep notes short, or split them by topic"
        )
    return _Plan(where, old, base, new)


def _make_dirs(directory: Path, root: Path) -> None:
    """Make `directory` and what is missing above it, 0700 from the root down."""
    missing: list[Path] = []
    while not directory.exists():
        missing.append(directory)
        if directory == root:
            break
        directory = directory.parent
    if root in missing:
        root.parent.mkdir(parents=True, exist_ok=True)  # ~/.hare: not the memory's own
    for path in reversed(missing):
        path.mkdir(mode=_DIR_MODE, exist_ok=True)


def _diff(plan: _Plan) -> str:
    shown = plan.where.shown
    lines = difflib.unified_diff(
        (plan.old or "").splitlines(),
        (plan.new or "").splitlines(),
        fromfile="/dev/null" if plan.old is None else shown,
        tofile="/dev/null" if plan.new is None else shown,
        lineterm="",
    )
    return "\n".join(lines) or f"(no change to {shown})"


def _done(args: MemoryWriteInput, plan: _Plan) -> str:
    shown = plan.where.shown
    index = f"{plan.where.layer}/{INDEX_NAME}"
    is_index = plan.where.names == (INDEX_NAME,)
    match args.command:
        case "delete":
            note = "" if is_index else f". Take it out of {index} if it is listed there"
            return f"deleted {shown}{note}"
        case "str_replace":
            return f"replaced 1 occurrence in {shown}"
        case _:
            assert plan.new is not None
            lines = len(plan.new.splitlines())
            if plan.old is not None:
                return f"replaced {shown}: {len(plan.old.splitlines())} lines -> {lines} lines"
            note = "" if is_index else f". List it in {index} if it is not there"
            return f"created {shown}: {lines} lines{note}"


async def write_subject(args: MemoryWriteInput, ctx: ToolContext) -> Subject:
    return Subject(_where(args.path, ctx, file=True).shown, "memory")


MEMORY_WRITE = Tool(
    name="memory_write",
    description=(
        "Write your memory, for later sessions: global/<name>.md for the user's own "
        "preferences (every project), project/<name>.md for what you learned about this "
        "project that the code does not show. Keep <layer>/MEMORY.md as a short index, one "
        "line per file. create writes a whole file; str_replace changes text that occurs "
        "exactly once; delete removes a file. The user approves each write and sees it as a "
        "diff, so give a short description. Never write secrets."
    ),
    params_model=MemoryWriteInput,
    func=memory_write,
    effect=Effect.SYSTEM,
    describe=describe,
    subject=write_subject,
    runs_in="core",
)

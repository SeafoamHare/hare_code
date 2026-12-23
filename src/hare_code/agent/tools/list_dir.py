"""list_dir: what is in a directory of the workspace, one entry per line (docs/design/files.md 2).

    src/hare_code/__init__.py  52
    src/hare_code/__pycache__/  (not listed)
    src/hare_code/agent/
    src/hare_code/agent/link.py -> ../../docs/x.md
    [500 entries shown; 37 more not shown. List a subdirectory, or use a smaller depth.]

Every line is a path relative to the workspace root, so it can go to read_file as it is.
Directories end in "/", files show their size in bytes, and the order is always the same
(by path), so listing an unchanged directory twice gives the same result.

Large generated directories (SKIPPED) are named, not entered: the model knows they exist
and can list one by giving its path. Symlinks are shown, never followed.
"""

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.policy import Subject
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError

MAX_DEPTH = 5
MAX_ENTRIES = 500
MAX_COUNTED = 10_000  # entries counted past the shown ones, so a huge tree still ends fast
SKIPPED = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "node_modules",
        "venv",
    }
)


class ListDirInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(".", min_length=1, description="Directory, relative to the workspace root")
    depth: int = Field(
        1, ge=1, le=MAX_DEPTH, description="1 lists only this directory; 2 adds one level"
    )


async def list_dir(args: ListDirInput, ctx: ToolContext) -> str:
    root = ctx.resolve(args.path)
    # Directory I/O blocks: keep it off the event loop, which hare-core shares.
    return await asyncio.to_thread(_list, root, args, ctx.workspace)


def _list(root: Path, args: ListDirInput, workspace: Path) -> str:
    if not root.exists():
        raise ToolError(f"directory not found: {args.path}")
    if not root.is_dir():
        raise ToolError(f"{args.path} is a file, not a directory: read it with read_file")
    try:
        os.scandir(root).close()
    except PermissionError:
        raise ToolError(f"cannot read {args.path}: permission denied") from None

    lines: list[str] = []
    more = 0
    for line in _walk(root, args.depth, workspace):
        if len(lines) < MAX_ENTRIES:
            lines.append(line)
        else:
            more += 1
            if len(lines) + more >= MAX_COUNTED:
                break
    if not lines:
        return "(empty directory)"
    if more:
        count = f"at least {more}" if len(lines) + more >= MAX_COUNTED else str(more)
        lines.append(
            f"[{len(lines)} entries shown; {count} more not shown. "
            "List a subdirectory, or use a smaller depth.]"
        )
    return "\n".join(lines)


def _walk(directory: Path, depth: int, workspace: Path) -> Iterator[str]:
    """The lines for `directory`'s entries, each directory followed by its own."""
    try:
        with os.scandir(directory) as found:
            entries = sorted(found, key=lambda entry: entry.name)
    except PermissionError:
        return  # the caller already said it cannot be read
    for entry in entries:
        path = directory / entry.name
        shown = path.relative_to(workspace).as_posix()
        if entry.is_symlink():
            yield _link(path, shown, workspace)
        elif entry.is_dir(follow_symlinks=False):
            if entry.name in SKIPPED:
                yield f"{shown}/  (not listed)"
            elif not os.access(path, os.R_OK | os.X_OK):
                yield f"{shown}/  (cannot read: permission denied)"
            else:
                yield f"{shown}/"
                if depth > 1:
                    yield from _walk(path, depth - 1, workspace)
        elif entry.is_file(follow_symlinks=False):
            yield f"{shown}  {entry.stat(follow_symlinks=False).st_size}"
        else:
            yield f"{shown}  (not a regular file)"  # a FIFO, a socket


def _link(path: Path, shown: str, workspace: Path) -> str:
    target = os.readlink(path)
    if not path.resolve().is_relative_to(workspace):
        return f"{shown} -> {target} (outside the workspace)"
    return f"{shown} -> {target}"


async def subject(args: ListDirInput, ctx: ToolContext) -> Subject:
    return ctx.path_subject(args.path)


LIST_DIR = Tool(
    name="list_dir",
    description=(
        "List a directory in the workspace. One entry per line: paths relative to the "
        "workspace root (give them to read_file as they are), directories ending in /, files "
        f"with their size in bytes. depth=1 lists only this directory, up to {MAX_DEPTH}. "
        f"At most {MAX_ENTRIES} entries. Large generated directories (.git, node_modules, "
        "__pycache__, ...) are named but not listed; give one as path to list it."
    ),
    params_model=ListDirInput,
    func=list_dir,
    effect=Effect.READ,
    idempotent=True,
    subject=subject,
    runs_in="sandbox",
)

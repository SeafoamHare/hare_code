"""write_file: create, overwrite or append to a text file in the workspace (docs/design/files.md 3).

    write_file  path="src/a.py"  mode="overwrite"  description="Fix the off-by-one"  content="..."
    -> overwrote src/a.py: 40 lines -> 42 lines

Every call needs approval. `describe` reads the file before anyone is asked: a call that
cannot succeed (the file exists for create, is missing for overwrite, is binary or too
large) is refused at once, and the person approving sees the change as a unified diff.
It also records the file's SHA-256; if the file is different when the write comes, the
person approved a change to something else, so nothing is written.

Writes are atomic: the text goes to a temporary file beside the target, which then
replaces it, so a reader never sees half a file and a failure leaves the old one.

edit_file (edit_file.py) goes by the same rules, with the functions here that are public.
"""

import asyncio
import difflib
import hashlib
import logging
import os
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.tools.base import (
    CURRENT_CALL_ID,
    CURRENT_SHOWN,
    Effect,
    Tool,
    ToolContext,
    ToolError,
)

log = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 64_000
MAX_EXISTING_BYTES = 128 * 1024  # a larger file's diff could not be shown whole
_SNIFF_BYTES = 8192  # a NUL byte in the first 8 KiB means binary, as read_file decides it
OVERWRITES = "overwrites an existing file"
HIDDEN_BREAKS = "(line breaks change too, which this diff does not show)"


def _read_umask() -> int:
    mask = os.umask(0)  # the only way to read it; done once, before any thread runs
    os.umask(mask)
    return mask


_NEW_FILE_MODE = 0o666 & ~_read_umask()


class WriteFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1, max_length=1000, description="File path, relative to the workspace root"
    )
    mode: Literal["create", "overwrite", "append"] = Field(
        "create",
        description=(
            "create: a new file (fails if it exists). overwrite: replace an existing file; "
            "read it first. append: add to the end of an existing file"
        ),
    )
    description: str = Field(
        min_length=1,
        max_length=200,
        description="What this change is for, in a few words; shown to the user who approves it",
    )
    content: str = Field(
        max_length=MAX_CONTENT_CHARS, description="The text to write, exactly as it should be"
    )


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a call would do, worked out before asking and again before writing."""

    target: Path  # resolved: a symlink's target, never the link itself
    shown: str  # the target relative to the workspace, as the person and the model see it
    old: str | None  # None: the file does not exist yet
    base: str | None  # SHA-256 of the file's bytes; None: it does not exist
    new: str
    new_dirs: tuple[str, ...]  # directories create has to make, outermost first


async def describe(args: WriteFileInput, ctx: ToolContext) -> Shown:
    plan = await asyncio.to_thread(_plan, args, ctx)
    warnings: list[str] = []
    if args.mode == "overwrite":
        warnings.append(OVERWRITES)
    if plan.new_dirs:
        warnings.append(f"creates directories: {', '.join(d + '/' for d in plan.new_dirs)}")
    return Shown(
        command=f"write {plan.shown}",  # also what allow_session remembers: this path
        description=args.description,
        warnings=tuple(warnings),
        diff=unified_diff(plan.shown, plan.old, plan.new),
        base=plan.base,
    )


async def write_file(args: WriteFileInput, ctx: ToolContext) -> str:
    approved = CURRENT_SHOWN.get()
    # File I/O blocks: keep it off the event loop. A cancel does not stop the thread, so
    # the write still finishes whole, or fails whole.
    return await asyncio.to_thread(_write, args, ctx, approved)


def _write(args: WriteFileInput, ctx: ToolContext, approved: Shown | None) -> str:
    plan = _plan(args, ctx)
    check_unchanged(approved, plan.base, plan.shown)
    plan.target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(plan.target.stat().st_mode) if plan.old is not None else _NEW_FILE_MODE
    replace_file(plan.target, plan.new, mode)
    log.info(
        "file write",
        extra={
            "id": CURRENT_CALL_ID.get(),
            "path": plan.shown,
            "mode": args.mode,
            "bytes": len(plan.new.encode()),
        },
    )
    return _done(args, plan)


def _plan(args: WriteFileInput, ctx: ToolContext) -> _Plan:
    """What the call would write, or ToolError saying why it cannot."""
    target, shown = find_target(args.path, ctx, tool="write_file")
    exists = target.exists()
    if args.mode == "create" and exists:
        raise ToolError(f"{shown} already exists: read it, then write it with mode=overwrite")
    if args.mode != "create" and not exists:
        raise ToolError(f"file not found: {shown} (use mode=create)")

    old: str | None = None
    base: str | None = None
    if exists:
        old, base = read_text(
            target,
            shown,
            max_bytes=MAX_EXISTING_BYTES,
            too_large=(
                f"too large for write_file (at most {MAX_EXISTING_BYTES}): its change could not "
                "be shown whole for approval. Change part of it with edit_file, or use bash"
            ),
        )
    new = old + args.content if args.mode == "append" and old is not None else args.content
    return _Plan(target, shown, old, base, new, _new_dirs(target, ctx.workspace, args.path))


def find_target(path: str, ctx: ToolContext, *, tool: str) -> tuple[Path, str]:
    """The file `path` names, symlinks followed, and how it is shown: relative to the
    workspace. It may not exist. ToolError for what `tool` never writes: a path outside the
    workspace or inside .git, a directory, a device."""
    target = ctx.resolve(path)
    inside = target.relative_to(ctx.workspace)
    # Whatever its case: on a disk that ignores case, .GIT is .git.
    if any(part.lower() == ".git" for part in inside.parts):
        raise ToolError(f"{path} is inside .git: {tool} does not change git's own files")
    if target.is_dir():
        raise ToolError(f"{path} is a directory, not a file")
    if target.exists() and not target.is_file():
        raise ToolError(f"{path} is not a regular file")
    return target, inside.as_posix()


def read_text(target: Path, shown: str, *, max_bytes: int, too_large: str) -> tuple[str, str]:
    """The file's text and the SHA-256 of its bytes (Shown.base). ToolError when it is not
    UTF-8 text, or over max_bytes: `<shown> is <size> bytes, <too_large>`."""
    size = target.stat().st_size
    if size > max_bytes:
        raise ToolError(f"{shown} is {size} bytes, {too_large}")
    raw = target.read_bytes()
    if b"\x00" in raw[:_SNIFF_BYTES]:
        raise ToolError(f"binary file, not written: {shown}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError(f"binary file, not written: {shown}") from None
    return text, hashlib.sha256(raw).hexdigest()


def check_unchanged(approved: Shown | None, base: str | None, shown: str) -> None:
    """ToolError unless the file is still the one the approved change was made from."""
    if approved is not None and approved.base != base:
        raise ToolError(
            f"{shown} changed while waiting for approval; nothing was written. "
            "Read it again before writing."
        )


def _new_dirs(target: Path, workspace: Path, given: str) -> tuple[str, ...]:
    missing: list[str] = []
    parent = target.parent
    while not parent.exists():
        missing.append(parent.relative_to(workspace).as_posix())
        parent = parent.parent
    if not parent.is_dir():
        raise ToolError(f"cannot create {given}: {parent.relative_to(workspace)} is a file")
    return tuple(reversed(missing))


type Opcode = tuple[Literal["replace", "delete", "insert", "equal"], int, int, int, int]
"""As difflib's: these lines of the old text became these of the new."""


def unified_diff(
    shown: str, old: str | None, new: str, opcodes: Sequence[Opcode] | None = None
) -> str:
    """What the person approves: the change to the file `shown`; old None: a new file.
    opcodes: what changes, by splitlines(), when the caller knows it. Finding it out is slow
    for a large file whose lines repeat."""
    before, after = (old or "").splitlines(), new.splitlines()
    if opcodes is None:
        opcodes = difflib.SequenceMatcher(None, before, after).get_opcodes()
    lines: list[str] = []
    for group in _Known(opcodes).get_grouped_opcodes():
        first, last = group[0], group[-1]
        ranges = f"-{_range(first[1], last[2])} +{_range(first[3], last[4])}"
        lines.append(f"@@ {ranges} @@")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [f" {line}" for line in before[i1:i2]]
                continue
            lines += [f"-{line}" for line in before[i1:i2]]
            lines += [f"+{line}" for line in after[j1:j2]]
    if lines:
        header = [f"--- {'/dev/null' if old is None else shown}", f"+++ {shown}"]
        note = [HIDDEN_BREAKS] if _breaks_change(old or "", new, opcodes) else []
        return "\n".join([*header, *lines, *note])
    if (old or "") == new:
        return f"(no change to {shown})"
    return f"(only line breaks change in {shown})"


class _Known(difflib.SequenceMatcher[str]):
    """For get_grouped_opcodes, with the opcodes known already."""

    def __init__(self, opcodes: Sequence[Opcode]) -> None:
        super().__init__()
        self._known = list(opcodes)

    def get_opcodes(self) -> list[Opcode]:
        return self._known


def _range(start: int, stop: int) -> str:
    """Lines start to stop, 0-based, as a unified diff's @@ line has them."""
    count = stop - start
    if count == 1:
        return str(start + 1)
    return f"{start + 1 if count else start},{count}"


def _breaks_change(old: str, new: str, opcodes: Sequence[Opcode]) -> bool:
    """Whether a line shown as unchanged gets another line break, or a kind of line break
    comes in that the file did not have. One added or taken at the end does not count."""
    before, after = _breaks(old), _breaks(new)
    if any(before) and not set(after) <= {*before, ""}:
        return True
    return any(
        was != now and was and now
        for tag, i1, i2, j1, j2 in opcodes
        if tag == "equal"
        for was, now in zip(before[i1:i2], after[j1:j2], strict=True)
    )


def _breaks(text: str) -> list[str]:
    """What ends each line of splitlines(): "\\n", "\\r\\n", ..., "" for a last line without."""
    kept = text.splitlines(keepends=True)
    return [line[len(bare) :] for line, bare in zip(kept, text.splitlines(), strict=True)]


def replace_file(target: Path, text: str, mode: int) -> None:
    """Write `text` to `target` atomically, with permissions `mode` (memory_write too)."""
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.hare-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _done(args: WriteFileInput, plan: _Plan) -> str:
    lines = len(plan.new.splitlines())
    if plan.old is None:
        return f"created {plan.shown}: {lines} lines, {len(plan.new.encode())} bytes"
    if args.mode == "overwrite":
        return f"overwrote {plan.shown}: {len(plan.old.splitlines())} lines -> {lines} lines"
    added = len(args.content.splitlines())
    return f"appended {added} lines to {plan.shown}: now {lines} lines"


async def subject(args: WriteFileInput, ctx: ToolContext) -> Subject:
    return ctx.path_subject(args.path)


WRITE_FILE = Tool(
    name="write_file",
    description=(
        "Write a text file in the workspace. mode=create (the default) makes a new file and "
        "fails if it exists; mode=overwrite replaces an existing file, so read it first; "
        "mode=append adds to its end. A reply cut off by the output limit is not run, so "
        "write a long file in parts: create it with the first part, then append the rest. "
        "The user may have to approve each write and sees it as a diff, so give a short "
        "description of the change."
    ),
    params_model=WriteFileInput,
    func=write_file,
    effect=Effect.WORKSPACE,
    describe=describe,
    subject=subject,
    runs_in="sandbox",
)

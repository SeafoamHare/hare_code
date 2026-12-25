"""edit_file: replace a piece of a text file in the workspace (docs/design/files.md 11).

    edit_file  path="src/a.py"  description="Fix the off-by-one"
               old_string="return n"  new_string="return n + 1"
    -> edited src/a.py: 1 replacement, 40 lines -> 40 lines

The model sends only what changes, so a file longer than one reply can still be changed.
old_string has to be in the file exactly once, unless replace_all is set: a text found
nowhere or in several places is refused, saying which, before anyone is asked.

Everything else is write_file's: the person approves a unified diff, nothing is written
when the file changed meanwhile, and the write is atomic. So is what the user set for it
(Tool.judged_as): its rules, --write, and "for this session".

read_file shows every line break as \\n, so the model cannot know of a \\r\\n: its \\n match any
line break, and what it writes gets the line breaks of the text it replaces.
"""

import asyncio
import json
import logging
import re
import stat
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import accumulate
from pathlib import Path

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
from hare_code.agent.tools.write_file import (
    MAX_CONTENT_CHARS,
    WRITE_FILE,
    Opcode,
    check_unchanged,
    find_target,
    read_text,
    replace_file,
    unified_diff,
)

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 1024 * 1024  # before and after the edit
# As JSON, which is how it travels: well under a line (MAX_LINE_BYTES), so the person who
# approves it always gets it whole.
MAX_DIFF_BYTES = 256 * 1024
_PLACES_NAMED = 5
# Lines before times lines after: past it, a changed stretch is shown replaced as a whole,
# since looking for lines in it that stay takes too long.
_MAX_COMPARED = 4_000_000
_BREAK = re.compile(r"\r\n|\r|\n")  # what read_file shows as \n


class EditFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1, max_length=1000, description="File path, relative to the workspace root"
    )
    description: str = Field(
        min_length=1,
        max_length=200,
        description="What this change is for, in a few words; shown to the user who approves it",
    )
    old_string: str = Field(
        min_length=1,
        max_length=MAX_CONTENT_CHARS,
        description=(
            "The text to replace, exactly as it is in the file, indentation included and "
            "without read_file's line numbers. Take enough lines for it to be there only once"
        ),
    )
    new_string: str = Field(
        max_length=MAX_CONTENT_CHARS, description="The text to put in its place; empty deletes it"
    )
    replace_all: bool = Field(
        False, description="Replace every occurrence of old_string, such as to rename something"
    )


@dataclass(frozen=True, slots=True)
class _File:
    target: Path  # resolved: a symlink's target, never the link itself
    shown: str  # relative to the workspace, as the person and the model see it
    text: str
    base: str  # SHA-256 of its bytes


@dataclass(frozen=True, slots=True)
class _Change:
    """One place: text[start:stop] becomes `new`."""

    start: int
    stop: int
    new: str


@dataclass(frozen=True, slots=True)
class _Edit:
    new: str  # the whole file, after
    changes: Sequence[_Change]  # in order, never overlapping


async def describe(args: EditFileInput, ctx: ToolContext) -> Shown:
    return await asyncio.to_thread(_describe, args, ctx)


async def edit_file(args: EditFileInput, ctx: ToolContext) -> str:
    approved = CURRENT_SHOWN.get()
    # In a thread, as write_file: a cancel leaves the write whole, or not done.
    return await asyncio.to_thread(_edit, args, ctx, approved)


def _describe(args: EditFileInput, ctx: ToolContext) -> Shown:
    file = _read(args, ctx)
    edit = _plan(args, file)
    diff = unified_diff(file.shown, file.text, edit.new, _opcodes(file.text, edit))
    size = len(json.dumps(diff, ensure_ascii=False).encode())
    if size > MAX_DIFF_BYTES:
        raise ToolError(
            f"this change to {file.shown} is {size} bytes as a diff (at most {MAX_DIFF_BYTES}): "
            "it could not be shown whole for approval. Make it in smaller edits, or with bash"
        )
    count = len(edit.changes)
    return Shown(
        command=f"edit {file.shown}",
        description=args.description,
        warnings=(f"changes {count} places",) if count > 1 else (),
        diff=diff,
        base=file.base,
    )


def _edit(args: EditFileInput, ctx: ToolContext, approved: Shown | None) -> str:
    file = _read(args, ctx)
    # Before looking for old_string: in a changed file, whether it is there says nothing.
    check_unchanged(approved, file.base, file.shown)
    edit = _plan(args, file)
    replace_file(file.target, edit.new, stat.S_IMODE(file.target.stat().st_mode))
    log.info(
        "file write",
        extra={
            "id": CURRENT_CALL_ID.get(),
            "path": file.shown,
            "mode": "edit",
            "bytes": len(edit.new.encode()),
        },
    )
    count = len(edit.changes)
    places = "1 replacement" if count == 1 else f"{count} replacements"
    before, after = len(file.text.splitlines()), len(edit.new.splitlines())
    return f"edited {file.shown}: {places}, {before} lines -> {after} lines"


def _read(args: EditFileInput, ctx: ToolContext) -> _File:
    target, shown = find_target(args.path, ctx, tool="edit_file")
    if not target.exists():
        raise ToolError(f"file not found: {shown} (write_file makes a new file)")
    text, base = read_text(
        target,
        shown,
        max_bytes=MAX_FILE_BYTES,
        too_large=f"too large for edit_file (at most {MAX_FILE_BYTES}). Change it with bash",
    )
    return _File(target, shown, text, base)


def _plan(args: EditFileInput, file: _File) -> _Edit:
    """The edit, or ToolError saying why old_string cannot be replaced."""
    old, new, text = args.old_string, args.new_string, file.text
    if "\r" in text:  # as read_file shows it
        old, new, text = (_BREAK.sub("\n", each) for each in (old, new, text))
    if old == new:
        raise ToolError("old_string and new_string are the same: nothing would change")
    places = _first_places(text, old)
    if not places:
        raise ToolError(
            f"old_string is not in {file.shown}: read the file again and copy the text exactly, "
            "indentation included, without read_file's line numbers"
        )
    count = text.count(old)
    if len(places) > 1 and not args.replace_all:
        lines = [str(text.count("\n", 0, place) + 1) for place in places[:_PLACES_NAMED]]
        more = ", ..." if len(places) > _PLACES_NAMED else ""
        raise ToolError(
            f"old_string is in {file.shown} {max(count, len(places))} times "
            f"(lines {', '.join(lines)}{more}): add the lines around the one you mean, or set "
            "replace_all to change them all"
        )
    # Worked out first: many places times a long new_string may not fit in memory.
    _check_size(len(text.encode()) + count * (len(new.encode()) - len(old.encode())), file)
    changes = _changes(file.text, text, old, new)
    result = _apply(file.text, 0, len(file.text), changes)
    _check_size(len(result.encode()), file)  # \r\n made it longer than \n did
    return _Edit(result, changes)


def _check_size(size: int, file: _File) -> None:
    if size > MAX_FILE_BYTES:
        raise ToolError(
            f"{file.shown} would become {size} bytes, too large for edit_file "
            f"(at most {MAX_FILE_BYTES})"
        )


def _first_places(text: str, old: str) -> list[int]:
    """Where `old` starts, one more than are named at most. Overlapping ones count too: in
    `}\\n}\\n}`, `}\\n}` is in two places, and which one is meant matters."""
    places: list[int] = []
    at = text.find(old)
    while at != -1 and len(places) <= _PLACES_NAMED:
        places.append(at)
        at = text.find(old, at + 1)
    return places


def _changes(raw: str, text: str, old: str, new: str) -> list[_Change]:
    """Each `old` in `text`, as a change to `raw`: the file as it is, of which `text` is what
    read_file shows."""
    # Where the \r\n are in `text`: each puts what comes after it one further on in `raw`.
    pairs = [m.start() - n for n, m in enumerate(re.finditer("\r\n", raw))]
    keeps_breaks = "\r" in raw and "\n" in new
    changes: list[_Change] = []
    at = text.find(old)
    while at != -1:
        end = at + len(old)
        start, stop = at + bisect_left(pairs, at), end + bisect_left(pairs, end)
        piece = _with_breaks_of(raw, start, stop, new) if keeps_breaks else new
        changes.append(_Change(start, stop, piece))
        at = text.find(old, end)
    return changes


def _with_breaks_of(raw: str, start: int, stop: int, new: str) -> str:
    """`new` with the line breaks of raw[start:stop], in order, the last one for any more;
    when it has none, that of the line it is in, or of the line before."""
    breaks = _BREAK.findall(raw, start, stop)
    if not breaks:
        near = _BREAK.search(raw, stop) or _last_break(raw, start)
        breaks = [near.group() if near else "\n"]
    first, *rest = new.split("\n")
    return first + "".join(breaks[min(n, len(breaks) - 1)] + line for n, line in enumerate(rest))


def _last_break(raw: str, before: int) -> re.Match[str] | None:
    at = max(raw.rfind("\n", 0, before), raw.rfind("\r", 0, before))
    if at > 0 and raw[at - 1 : at + 1] == "\r\n":
        at -= 1
    return None if at == -1 else _BREAK.match(raw, at)


def _apply(text: str, start: int, stop: int, changes: Sequence[_Change]) -> str:
    """text[start:stop] with `changes`, which are all inside it, made."""
    parts: list[str] = []
    for change in changes:
        parts += (text[start : change.start], change.new)
        start = change.stop
    return "".join([*parts, text[start:stop]])


def _opcodes(text: str, edit: _Edit) -> list[Opcode]:
    """What the edit does to the lines of `text`, for unified_diff. Only the lines at the
    changes are compared: comparing whole files takes minutes when many lines repeat."""
    before, after = text.splitlines(), edit.new.splitlines()
    ends = list(accumulate(len(line) for line in text.splitlines(keepends=True)))
    opcodes: list[Opcode] = []
    i = j = 0  # the lines done
    for first, last, changes in _stretches(ends, edit.changes):
        begin = ends[first - 1] if first else 0
        new = _apply(text, begin, ends[last - 1], changes).splitlines()
        same = first - i
        _add(opcodes, ("equal", i, first, j, j + same))
        j += same
        for tag, i1, i2, j1, j2 in _compare(before[first:last], new):
            _add(opcodes, (tag, first + i1, first + i2, j + j1, j + j2))
        i, j = last, j + len(new)
    _add(opcodes, ("equal", i, len(before), j, j + len(before) - i))
    fits = j + len(before) - i == len(after) and all(
        before[i1:i2] == after[j1:j2] for tag, i1, i2, j1, j2 in opcodes if tag == "equal"
    )
    # Not so when a change made one line break of a \r before it and a \n after it.
    return opcodes if fits else [("replace", 0, len(before), 0, len(after))]


def _stretches(
    ends: Sequence[int], changes: Sequence[_Change]
) -> list[tuple[int, int, list[_Change]]]:
    """The lines (first, last + 1) that the changes touch, with the changes in them; ends:
    where each line ends, its line break included."""
    found: list[tuple[int, int, list[_Change]]] = []
    for change in changes:
        first = bisect_right(ends, change.start)
        last = bisect_left(ends, change.stop) + 1
        begin = ends[first - 1] if first else 0
        # Its last line break went, so the next line is now part of what is left.
        joined = (
            change.stop == ends[last - 1]
            and (change.new != "" or change.start != begin)
            and change.new[-1:].splitlines() != [""]
        )
        if joined and last < len(ends):
            last += 1
        if found and first <= found[-1][1]:
            was_first, was_last, inside = found.pop()
            inside.append(change)  # not a new list: there may be many thousands
            found.append((was_first, max(was_last, last), inside))
        else:
            found.append((first, last, [change]))
    return found


def _compare(before: list[str], after: list[str]) -> list[Opcode]:
    if len(before) * len(after) > _MAX_COMPARED:
        return [("replace", 0, len(before), 0, len(after))]
    return SequenceMatcher(None, before, after).get_opcodes()


def _add(opcodes: list[Opcode], opcode: Opcode) -> None:
    """Append it; one that goes on from an equal one before it becomes part of that."""
    tag, i1, i2, j1, j2 = opcode
    if (i1, j1) == (i2, j2):
        return
    if opcodes and tag == "equal" == opcodes[-1][0]:
        _, i1, _, j1, _ = opcodes.pop()
    opcodes.append((tag, i1, i2, j1, j2))


async def subject(args: EditFileInput, ctx: ToolContext) -> Subject:
    return ctx.path_subject(args.path)


EDIT_FILE = Tool(
    name="edit_file",
    description=(
        "Change part of a text file in the workspace: replaces old_string with new_string. "
        "Read the file first and copy old_string exactly. It must be in the file only once, "
        "so take a few lines around the change; or set replace_all to change every "
        "occurrence. Better than write_file for a change to an existing file, since you send "
        "only what changes. The user may have to approve each edit and sees it as a diff, so "
        "give a short description of the change."
    ),
    params_model=EditFileInput,
    func=edit_file,
    effect=Effect.WORKSPACE,
    describe=describe,
    subject=subject,
    runs_in="sandbox",
    judged_as=WRITE_FILE.name,
)

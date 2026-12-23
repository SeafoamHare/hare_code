"""read_file: a page of a text file, with line numbers.

         1	# hare_code
         2
         3	A learning-focused AI coding agent.
    [lines 1-3 shown; more follow. Call read_file with offset=4 to continue.]

Line numbers (cat -n style) let the model say "line 42" and, later, aim edits. The file
is read line by line and reading stops after the page, so a large file is never loaded
whole; one extra line is read to know whether more follow.

A page ends at `limit` lines or at MAX_PAGE_CHARS, whichever comes first, always after a
whole line and with the hint above. Without the character limit, 2000 ordinary lines
would pass the registry's MAX_RESULT_CHARS, which cuts the page mid-line and its hint
with it, so the model would not know where to go on.
"""

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.policy import Subject
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError
from hare_code.agent.tools.registry import MAX_RESULT_CHARS

MAX_LINES = 2000
MAX_LINE_CHARS = 2000
# The page, its lines and their newlines; the rest of MAX_RESULT_CHARS is room for the hint.
MAX_PAGE_CHARS = MAX_RESULT_CHARS - 200
_SNIFF_BYTES = 8192  # a NUL byte in the first 8 KiB means binary, as git decides it


class ReadFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, description="File path, relative to the workspace root")
    offset: int = Field(1, ge=1, description="First line to read, 1-based")
    limit: int = Field(MAX_LINES, ge=1, le=MAX_LINES, description="Maximum number of lines")


async def read_file(args: ReadFileInput, ctx: ToolContext) -> str:
    path = ctx.resolve(args.path)
    # File I/O blocks: keep it off the event loop, which hare-core shares between connections.
    return await asyncio.to_thread(_read, path, args)


def _read(path: Path, args: ReadFileInput) -> str:
    shown = args.path
    if not path.exists():
        raise ToolError(f"file not found: {shown}")
    if path.is_dir():
        raise ToolError(f"{shown} is a directory, not a file")
    if not path.is_file():
        raise ToolError(f"{shown} is not a regular file")  # a FIFO would block forever
    with path.open("rb") as raw:
        if b"\x00" in raw.read(_SNIFF_BYTES):
            raise ToolError(f"binary file, not shown: {shown}")

    lines: list[str] = []
    chars = 0
    total = 0
    more = False
    end = args.offset + args.limit
    try:
        with path.open(encoding="utf-8") as text:
            for number, line in enumerate(text, start=1):
                total = number
                if number < args.offset:
                    continue
                numbered = _number(number, line)
                if number >= end or (lines and chars + len(numbered) + 1 > MAX_PAGE_CHARS):
                    more = True
                    break
                lines.append(numbered)
                chars += len(numbered) + 1
    except UnicodeDecodeError:
        raise ToolError(f"binary file, not shown: {shown}") from None

    if total == 0:
        return "(empty file)"
    if not lines:
        raise ToolError(
            f"offset {args.offset} is past the end of the file ({total} lines): {shown}"
        )
    if more:
        last = args.offset + len(lines) - 1
        lines.append(
            f"[lines {args.offset}-{last} shown; more follow. "
            f"Call read_file with offset={last + 1} to continue.]"
        )
    return "\n".join(lines)


def _number(number: int, line: str) -> str:
    text = line.rstrip("\n")
    if len(text) > MAX_LINE_CHARS:
        text = f"{text[:MAX_LINE_CHARS]}...[line truncated]"
    return f"{number:>6}\t{text}"


async def subject(args: ReadFileInput, ctx: ToolContext) -> Subject:
    return ctx.path_subject(args.path)


READ_FILE = Tool(
    name="read_file",
    description=(
        "Read a text file in the workspace. Returns its lines prefixed with line numbers. "
        f"Reads at most {MAX_LINES} lines, and about {MAX_PAGE_CHARS // 1000}k characters, per "
        "call; the result then says which offset to read further from."
    ),
    params_model=ReadFileInput,
    func=read_file,
    effect=Effect.READ,
    idempotent=True,
    subject=subject,
    runs_in="sandbox",
)

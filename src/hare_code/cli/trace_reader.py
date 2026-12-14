"""Read hare-core's trace so that every `n` is accounted for (docs/design/trace-cli.md).

    for item in read_run(run_dir / "trace.jsonl", follow=False):
        match item:
            case Entry():      a record, as written: item.raw, item.data
            case Missing():    n=item.first..item.last are not in the file
            case Unreadable(): a line that is not a record
            case CaughtUp():   the end of what was written when reading began
            case RunEnded():   always last: how the run ended, or why reading stopped

Lines are taken whole: a reader can see a long line half written, and keeps the half
until its newline arrives. Each `n` is checked against the one before before anything
else looks at it, so a caller that filters cannot hide a gap.

follow_runs goes on to the next run when hare-core restarts. Neither function filters
nor prints: that is `hare trace`'s part (cli/commands/trace.py).
"""

import json
import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from hare_code.protocol.trace import KINDS, TRACE_FILE_NAME, TraceEntry

POLL_S = 0.2  # how often a follower looks for more
HEAD_CHARS = 80  # how much of an unreadable line a report shows
_CHUNK = 1024 * 1024
RUN_NAME = re.compile(r"^(\d{8}-\d{6})-(\d+)$")  # <time>-<pid>, as JsonlTraceWriter names it


@dataclass(frozen=True, slots=True)
class Entry:
    """One record, as written. Its kind may be one this reader does not know."""

    n: int
    raw: bytes  # the line without its newline
    data: dict[str, Any]

    @property
    def record(self) -> dict[str, Any]:
        record: dict[str, Any] = self.data["record"]
        return record

    @property
    def kind(self) -> str:
        kind: str = self.record["kind"]
        return kind


@dataclass(frozen=True, slots=True)
class Missing:
    """No line in the file carries n=first..last."""

    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Unreadable:
    line_no: int
    why: str
    head: str  # the line's first HEAD_CHARS characters
    n: int | None = None  # when the line had one


@dataclass(frozen=True, slots=True)
class CaughtUp:
    """Everything written so far has been read; what follows was written later."""


type EndHow = Literal["closed", "died", "running", "replaced", "shrunk"]


@dataclass(frozen=True, slots=True)
class RunEnded:
    """closed: trace.closed was read. died: hare-core is gone and never wrote it.
    running: hare-core is still writing (only without follow). replaced / shrunk: the file
    is not the one being read any more, so the rest cannot be trusted."""

    how: EndHow
    last_n: int  # the last `n` read; 0 for none
    started: bool  # the run began with trace.started
    pid: int | None
    unfinished: bool = False  # running, with a line still being written


@dataclass(frozen=True, slots=True)
class RunStarted:
    directory: Path


type Item = Entry | Missing | Unreadable | CaughtUp | RunEnded | RunStarted


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # someone else's process: alive all the same
        return True
    return True


@dataclass
class _Accounts:
    """Checks each line against the ones before it."""

    pid: int | None
    expected: int = 1  # the next `n`
    line_no: int = 0
    started: bool = False
    closed: bool = False
    items: list[Item] = field(default_factory=list)

    def take(self, raw: bytes) -> list[Item]:
        self.line_no += 1
        self.items = []
        if raw.strip():
            self._take(raw)
        return self.items

    def _unreadable(self, raw: bytes, why: str, n: int | None = None) -> None:
        head = raw.decode("utf-8", "replace")[:HEAD_CHARS]
        self.items.append(Unreadable(self.line_no, why, head, n))

    def _take(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            self._unreadable(raw, "not JSON")
            return
        n = data.get("n") if isinstance(data, dict) else None
        if type(n) is not int or n < 1:
            self._unreadable(raw, "no n")
            return
        if n < self.expected:
            self._unreadable(raw, f"n={n} again, after n={self.expected - 1}", n)
            return
        if n > self.expected:
            self.items.append(Missing(self.expected, n - 1))
        self.expected = n + 1

        record = data.get("record")
        kind = record.get("kind") if isinstance(record, dict) else None
        if not isinstance(kind, str):
            self._unreadable(raw, "no record kind", n)
            return
        if kind in KINDS:
            try:
                TraceEntry.model_validate(data)
            except ValidationError:
                self._unreadable(raw, f"not a valid {kind} record", n)
                return
        assert isinstance(record, dict)
        if n == 1 and kind == "trace.started":
            self.started = True
            self.pid = record["pid"]
        self.items.append(Entry(n, raw, data))
        if kind == "trace.closed":
            self.closed = True
            if record["last_n"] != n - 1:
                self._unreadable(raw, f"trace.closed says last_n={record['last_n']}", n)

    def ended(self, how: EndHow, *, unfinished: bool = False) -> RunEnded:
        return RunEnded(how, self.expected - 1, self.started, self.pid, unfinished)


def read_run(
    path: Path,
    *,
    follow: bool,
    sleep: Callable[[float], None] = time.sleep,
    is_alive: Callable[[int], bool] = pid_alive,
) -> Iterator[Item]:
    """Every item of one run, ending with RunEnded. Raises OSError if the file cannot be
    opened. With follow, waits for more until the run ends."""
    accounts = _Accounts(pid=run_pid(path.parent))
    pending = b""
    caught_up = False
    gone = False  # hare-core was found gone
    with path.open("rb") as file:
        identity = _identity(os.fstat(file.fileno()))
        while True:
            chunk = file.read(_CHUNK)
            if chunk:
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    yield from accounts.take(raw)
                    if accounts.closed:
                        yield accounts.ended("closed")
                        return
                continue

            if not caught_up:
                caught_up = True
                yield CaughtUp()
            changed = _changed(path, identity, file.tell())
            if changed is not None:
                yield accounts.ended(changed)
                return
            if accounts.pid is not None and (gone or not is_alive(accounts.pid)):
                if not gone:
                    # It may have written its last lines just before it went: read once more.
                    gone = True
                    continue
                if pending:
                    accounts.line_no += 1
                    head = pending.decode("utf-8", "replace")[:HEAD_CHARS]
                    yield Unreadable(accounts.line_no, "the last line was never finished", head)
                yield accounts.ended("died")
                return
            if not follow:
                yield accounts.ended("running", unfinished=bool(pending))
                return
            sleep(POLL_S)


def _identity(stat: os.stat_result) -> tuple[int, int]:
    return stat.st_dev, stat.st_ino


def _changed(path: Path, identity: tuple[int, int], position: int) -> EndHow | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return "replaced"
    if _identity(stat) != identity:
        return "replaced"
    if stat.st_size < position:
        return "shrunk"
    return None


# ---- runs: one directory per start of hare-core ----


def run_pid(directory: Path) -> int | None:
    match = RUN_NAME.match(directory.name)
    return int(match.group(2)) if match else None


def _run_key(directory: Path) -> tuple[str, int]:
    match = RUN_NAME.match(directory.name)
    assert match is not None
    return match.group(1), int(match.group(2))


def runs(trace_dir: Path) -> list[Path]:
    """The run directories in trace_dir, oldest first. Their names start with the time."""
    if not trace_dir.is_dir():
        return []
    found = [path for path in trace_dir.iterdir() if path.is_dir() and RUN_NAME.match(path.name)]
    return sorted(found, key=_run_key)


def latest_run(trace_dir: Path) -> Path | None:
    found = runs(trace_dir)
    return found[-1] if found else None


def follow_runs(
    trace_dir: Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    is_alive: Callable[[int], bool] = pid_alive,
) -> Iterator[Item]:
    """Follow the newest run, then each one after it, as hare-core restarts. Waits for a
    first run if there is none. Stops only when a file is replaced or cut short."""
    current = latest_run(trace_dir)
    while current is None:
        sleep(POLL_S)
        current = latest_run(trace_dir)
    while True:
        while not (current / TRACE_FILE_NAME).exists():  # made just after its directory
            sleep(POLL_S)
        yield RunStarted(current)
        for item in read_run(
            current / TRACE_FILE_NAME, follow=True, sleep=sleep, is_alive=is_alive
        ):
            yield item
            if isinstance(item, RunEnded) and item.how in ("replaced", "shrunk"):
                return
        while (following := _after(trace_dir, current)) is None:
            sleep(POLL_S)
        current = following


def _after(trace_dir: Path, run: Path) -> Path | None:
    later = [path for path in runs(trace_dir) if _run_key(path) > _run_key(run)]
    return later[0] if later else None

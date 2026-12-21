"""Running one shell command: its process group, its output, and how it is stopped.

    shell = Shell(guard=BashGuard(), label="s-1a2b3c4d")
    finished = await run("pytest -q", cwd=workspace, env=shell.environment("toolu_01"),
                         timeout_s=120, guard=shell.guard)

What the bash tool (bash.py) stands on; docs/design/bash.md section 3 explains each choice:

- The command runs in a new session, so it and everything it starts share one process
  group, which hare can stop as a whole.
- stdout and stderr share one pipe, read as it comes; only the first HEAD_CHARS and the
  last TAIL_CHARS are kept, so endless output never fills the memory.
- However the command ends (it exits, it times out, the turn is cancelled), stop_group
  ends the group: SIGTERM, TERM_GRACE_S to finish, then SIGKILL. That SIGKILL sits in a
  `finally` and is a plain call, so cancelling the wait cannot skip it.
- Reading stops DRAIN_S after that, EOF or not: a process that left the group may still
  hold the pipe open.
- The BashGuard's process lists every running group, and kills those left when this
  process dies without stopping them (kill -9, a crash).

The environment is an allowlist (Shell.environment): nothing else of hare's environment,
NVIDIA_API_KEY included, reaches a command.
"""

import asyncio
import codecs
import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

log = logging.getLogger(__name__)

BASH = "/bin/bash"
HEAD_CHARS = 10_000
TAIL_CHARS = 20_000
TERM_GRACE_S = 2.0
DRAIN_S = 1.0
POLL_S = 0.02
READ_CHUNK = 64 * 1024

# Taken from hare's own environment when set; LC_* too. Nothing else is.
PASSED_ENV = frozenset({"PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR"})
# Set for every command: no colours, no pager waiting for a key, no password prompt.
FIXED_ENV: Mapping[str, str] = {
    "TERM": "dumb",
    "NO_COLOR": "1",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
}
# <session>/<call id>: inherited by whatever the command starts, to trace a stray process.
RUN_VAR = "HARE_BASH_RUN"

GUARD_SCRIPT = Path(__file__).with_name("bash_guard.py")


class GuardError(Exception):
    """The process guard cannot be started; no command runs without it."""


class BashGuard:
    """The client side of bash_guard.py: one guard process per process that runs commands.

    Started at the first watch(); started again if it has died. Its stdin is the only link
    to it: every write is one short line, and the pipe is never inherited by a command.
    """

    def __init__(self, log_file: Path | None = None, *, python: str = sys.executable) -> None:
        self._log_file = log_file
        self._python = python
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def pid(self) -> int | None:
        """The guard's pid, while one is running."""
        process = self._process
        return process.pid if process is not None and process.poll() is None else None

    def start(self) -> None:
        """Make sure a guard is running. Raises GuardError when none can be started.

        Called before a command starts, so a guard that cannot start means no command runs.
        """
        self._running()

    def watch(self, pgid: int) -> None:
        """List a group with the guard. Raises GuardError when no guard can be started."""
        line = f"+{pgid}\n".encode()
        for _ in range(2):  # a guard that died is started again, once
            stdin = self._running()
            try:
                stdin.write(line)
                return
            except OSError:
                self._process = None
        raise GuardError("cannot start the process guard: it exits as soon as it starts")

    def forget(self, pgid: int) -> None:
        """The group is gone: take it off the list. A guard that is gone needs nothing."""
        process = self._process
        if process is None or process.stdin is None:
            return
        with contextlib.suppress(OSError):
            process.stdin.write(f"-{pgid}\n".encode())

    def close(self) -> None:
        """End the guard; it kills the groups still listed. For tests and clean exits."""
        process, self._process = self._process, None
        if process is None:
            return
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)

    def _running(self) -> IO[bytes]:
        process = self._process
        if process is not None and process.poll() is None and process.stdin is not None:
            return process.stdin
        restarted = process is not None
        args = [self._python, "-I", str(GUARD_SCRIPT)]
        if self._log_file is not None:
            args.append(str(self._log_file))
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # the terminal's Ctrl+C never reaches it
                bufsize=0,  # every line reaches it at once
            )
        except OSError as exc:
            raise GuardError(f"cannot start the process guard: {exc}") from exc
        assert process.stdin is not None
        self._process = process
        if restarted:
            log.warning("process guard started again", extra={"pid": process.pid})
        else:
            log.info("process guard started", extra={"pid": process.pid})
        return process.stdin


@dataclass(frozen=True, slots=True)
class Shell:
    """What a session needs to run commands: the guard, a label, and the allowlist.

    label: names the session in HARE_BASH_RUN (hare-core's session id; `local-<pid>`).
    extra_env: more variable names to pass through (HARE_BASH_ENV), exact names only.
    environ: where the passed variables come from; os.environ unless a test says otherwise.
    """

    guard: BashGuard
    label: str
    extra_env: tuple[str, ...] = ()
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)

    def environment(self, call_id: str) -> dict[str, str]:
        picked = passed_environment(self.environ, self.extra_env)
        return {**FIXED_ENV, **picked, RUN_VAR: f"{self.label}/{call_id}"}


def passed_environment(environ: Mapping[str, str], extra: Iterable[str] = ()) -> dict[str, str]:
    """What of hare's environment a program it runs for the model gets: PASSED_ENV, LC_*,
    and the exact names in extra (HARE_BASH_ENV). The commands bash runs get this, and so
    does the git that clones a session's repo (core/workspaces.py)."""
    names = frozenset(extra)
    return {
        name: value
        for name, value in environ.items()
        if name in PASSED_ENV or name.startswith("LC_") or name in names
    }


@dataclass(frozen=True, slots=True)
class Finished:
    """How a command ended. returncode is negative when a signal ended it (-9: SIGKILL)."""

    returncode: int | None
    timed_out: bool
    output: str  # HEAD_CHARS + TAIL_CHARS at most, and a note of what was cut between


class Output:
    """The start and end of a stream of bytes, decoded as UTF-8 as they come."""

    def __init__(self, head: int = HEAD_CHARS, tail: int = TAIL_CHARS) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._head_limit = head
        self._tail_limit = tail
        self.head = ""
        self.tail = ""
        self.chars = 0

    def feed(self, data: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(data, final)
        self.chars += len(text)
        room = self._head_limit - len(self.head)
        if room > 0:
            self.head += text[:room]
            text = text[room:]
        if text:
            self.tail = (self.tail + text)[-self._tail_limit :]

    def text(self) -> str:
        cut = self.chars - len(self.head) - len(self.tail)
        if cut == 0:
            return self.head + self.tail
        return f"{self.head}\n[... {cut} characters cut ...]\n{self.tail}"


async def run(
    command: str, *, cwd: Path, env: Mapping[str, str], timeout_s: float, guard: BashGuard
) -> Finished:
    """Run `command` with bash until it ends or timeout_s passes; its group never outlives this.

    Raises OSError when bash cannot be started, GuardError when the guard cannot. A cancel
    stops the group first, then goes on.
    """
    guard.start()
    read_fd, write_fd = os.pipe()
    try:
        process = await asyncio.create_subprocess_exec(
            BASH,
            "--noprofile",
            "--norc",
            "-c",
            command,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=write_fd,
            stderr=write_fd,
            start_new_session=True,
        )
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)  # the command holds its own copy; EOF comes once all are closed

    pgid = process.pid  # start_new_session: the group is named after its first process
    try:
        guard.watch(pgid)
    except GuardError:
        _signal(pgid, signal.SIGKILL)
        os.close(read_fd)
        await process.wait()
        raise

    # From here every await is inside the try whose finally stops the group: a cancel that
    # lands anywhere, even while the pipe is being connected, still ends it.
    output = Output()
    timed_out = False
    pipe = os.fdopen(read_fd, "rb", buffering=0)  # owns read_fd from now on
    transport: asyncio.ReadTransport | None = None
    reading: asyncio.Task[None] | None = None
    try:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), pipe
        )
        reading = loop.create_task(_read(reader, output))
        try:
            async with asyncio.timeout(timeout_s):
                await process.wait()
        except TimeoutError:
            timed_out = True
    finally:
        try:
            await stop_group(pgid)
        finally:
            guard.forget(pgid)
            try:
                if reading is not None and transport is not None:
                    await _drain(reading, transport)
                else:  # never connected: nobody reads, so just close it
                    pipe.close()
            finally:
                output.feed(b"", final=True)
    return Finished(process.returncode, timed_out, output.text())


async def stop_group(pgid: int) -> None:
    """SIGTERM the group, give it TERM_GRACE_S, then SIGKILL whatever is left.

    The SIGKILL is in `finally` and does not await, so a second cancel during the grace
    period still sends it.
    """
    try:
        if _signal(pgid, signal.SIGTERM):
            deadline = time.monotonic() + TERM_GRACE_S
            while _alive(pgid) and time.monotonic() < deadline:
                await asyncio.sleep(POLL_S)
    finally:
        _signal(pgid, signal.SIGKILL)


async def _read(reader: asyncio.StreamReader, output: Output) -> None:
    while chunk := await reader.read(READ_CHUNK):
        output.feed(chunk)


async def _drain(reading: asyncio.Task[None], transport: asyncio.ReadTransport) -> None:
    """Let the reader take what is left, for at most DRAIN_S, then close the pipe."""
    try:
        await asyncio.wait({reading}, timeout=DRAIN_S)
    finally:
        reading.cancel()
        transport.close()


def _signal(pgid: int, sig: signal.Signals) -> bool:
    """Send sig to the group; False when it has no process left."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _alive(pgid: int) -> bool:
    """True while the group has a process; signal 0 checks without sending anything."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True

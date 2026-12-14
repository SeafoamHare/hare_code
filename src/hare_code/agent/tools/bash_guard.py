"""The process guard: kills the bash commands still running when its parent dies.

Run as a script, never imported by hare_code itself (shell.BashGuard starts it):

    python -I bash_guard.py [LOG_FILE]

Its stdin is a pipe from the process that runs bash commands (hare-core, or `hare chat
--local`). That process writes one line per process group:

    +12345      a command started in process group 12345
    -12345      that group is gone

However the parent ends, `kill -9` and crashes included, the kernel closes the pipe. On
EOF the guard sends SIGKILL to every group still listed, notes it in LOG_FILE when there
was any, and exits. After a normal shutdown none is listed, so it just exits.

Standard library only, and nothing from hare_code: it starts in a few milliseconds, and
-I keeps the parent's PYTHONPATH and the user's site-packages out of it
(docs/design/bash.md 3.3).
"""

import contextlib
import os
import signal
import sys
from collections.abc import Iterable
from datetime import datetime
from typing import BinaryIO


def main(argv: list[str], lines: BinaryIO) -> int:
    # Its own session already keeps the terminal's Ctrl+C away; this keeps a stray one too.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    log_file = argv[1] if len(argv) > 1 else None
    groups = read_groups(lines)
    killed = kill_groups(groups)
    if killed and log_file:
        note(log_file, killed)
    return 0


def read_groups(lines: Iterable[bytes]) -> set[int]:
    """The groups still listed when the lines end. A line it cannot read is skipped."""
    groups: set[int] = set()
    for raw in lines:
        line = raw.strip()
        sign, number = line[:1], line[1:]
        if not number.isdigit() or int(number) <= 1:
            continue  # never group 0 (our own) or 1 (init)
        if sign == b"+":
            groups.add(int(number))
        elif sign == b"-":
            groups.discard(int(number))
    return groups


def kill_groups(groups: Iterable[int]) -> list[int]:
    """SIGKILL each group; the ones that still had a process in them."""
    killed = []
    for pgid in sorted(groups):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            continue  # already gone, or the number now belongs to someone else's group
        killed.append(pgid)
    return killed


def note(log_file: str, killed: list[int]) -> None:
    groups = ", ".join(str(pgid) for pgid in killed)
    line = (
        f"{datetime.now().astimezone().isoformat(timespec='seconds')} bash-guard: the process "
        f"that ran the bash commands ended without stopping them; killed process groups "
        f"{groups}\n"
    )
    with contextlib.suppress(OSError), open(log_file, "a", encoding="utf-8") as out:
        out.write(line)


if __name__ == "__main__":
    sys.exit(main(sys.argv, sys.stdin.buffer))

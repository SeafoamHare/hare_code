"""Session files: every Record as one JSON line, written as it happens, read back for replay.

    with JsonlRecorder(path) as recorder:
        bus.subscribe(recorder)
        ...

    for record in read_records(path):
        renderer(record)          # the same renderer as the live display

    {"seq":1,"at":"2026-12-07T16:02:11.402000+08:00","event":{"type":"turn.started","turn":1,"text":"..."}}

Each line is flushed at once, so a crash loses at most the line being written. The file is
opened for appending: a resumed session keeps adding to the same file.

The recorder holds an exclusive lock (flock) on its file until close(), so no two hare
processes ever append to the same session (docs/design/session-resume.md 5.2): a second
recorder for a file in use raises FileInUseError.

A session file holds what the tools returned, a `cat .env` too, so what the recorder
creates is private to this user, like the trace (core/trace.py): the file 0600, a
directory it has to make 0700. A file or directory that exists keeps its mode: it may be
one the user set up on purpose (HARE_SESSION_DIR, --record).
"""

import fcntl
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Self

from pydantic import ValidationError

from hare_code.agent.events import Record

log = logging.getLogger(__name__)


class FileInUseError(OSError):
    """Another recorder, in this process or another, holds the session file's lock."""


class JsonlRecorder:
    """An EventBus handler that appends each Record to a JSON Lines file."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            # On the open file, not the path: closing the file is what releases it.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise FileInUseError(f"{path} is in use by another hare process") from None
        except BaseException:
            os.close(fd)
            raise
        try:
            self._file = os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise

    def __call__(self, record: Record) -> None:
        self._file.write(record.model_dump_json() + "\n")
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def latest_session_file(session_dir: Path | None) -> Path | None:
    """The session file written to last in session_dir; None when there is none."""
    sessions = session_files(session_dir)
    return sessions[0] if sessions else None


def session_files(session_dir: Path | None) -> list[Path]:
    """The session files in session_dir, the one written to last first."""
    if session_dir is None or not session_dir.is_dir():
        return []
    written: list[tuple[float, Path]] = []
    for path in session_dir.glob("*.jsonl"):
        try:
            written.append((path.stat().st_mtime, path))
        except FileNotFoundError:  # removed since it was listed
            continue
    return [path for _, path in sorted(written, key=lambda pair: pair[0], reverse=True)]


class RecordFileError(ValueError):
    """A line in the middle of a session file is not a valid Record."""


def read_records(path: Path) -> Iterator[Record]:
    """Yield the file's records in order.

    A last line without its newline was cut off by a crash mid-write: it is skipped with
    a warning. A bad line anywhere else means the file is damaged: RecordFileError names it.
    """
    with path.open(encoding="utf-8") as lines:
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                record = Record.model_validate_json(line)
            except ValidationError as exc:
                if not line.endswith("\n"):
                    log.warning("skipping a cut-off last line", extra={"path": str(path)})
                    return
                raise RecordFileError(f"{path}:{number}: not a valid record: {exc}") from None
            yield record

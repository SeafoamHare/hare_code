"""Session files: every Record as one JSON line, written as it happens, read back for replay.

    with JsonlRecorder(path) as recorder:
        bus.subscribe(recorder)
        ...

    for record in read_records(path):
        renderer(record)          # the same renderer as the live display

    {"seq":1,"at":"2026-12-07T16:02:11.402000+08:00","event":{"type":"turn.started","turn":1,"text":"..."}}

Each line is flushed at once, so a crash loses at most the line being written. The file is
opened for appending: a resumed session keeps adding to the same file.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Self

from pydantic import ValidationError

from hare_code.agent.events import Record

log = logging.getLogger(__name__)


class JsonlRecorder:
    """An EventBus handler that appends each Record to a JSON Lines file."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file = path.open("a", encoding="utf-8")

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

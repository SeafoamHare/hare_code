"""JsonlRecorder writes one line per Record at once; read_records reads them back."""

import logging
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hare_code.agent.events import Record, TurnCancelled, TurnFinished, TurnStarted
from hare_code.agent.recorder import (
    FileInUseError,
    JsonlRecorder,
    RecordFileError,
    read_records,
)

AT = datetime(2026, 12, 7, 16, 0, tzinfo=UTC)
RECORDS = [
    Record(seq=1, at=AT, event=TurnStarted(turn=1, text="以學習為目的")),
    Record(seq=2, at=AT, event=TurnFinished(turn=1, steps=1)),
    Record(seq=3, at=AT, event=TurnCancelled(turn=2)),
]


def test_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    with JsonlRecorder(path) as recorder:
        for record in RECORDS:
            recorder(record)
    assert list(read_records(path)) == RECORDS
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3


def test_each_line_is_on_disk_before_the_next_event(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
        assert list(read_records(path)) == RECORDS[:1]


def test_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "2026-12-07" / "s1.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
    assert path.exists()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_session_file_is_private(tmp_path: Path) -> None:
    """It holds what tools returned: a `cat .env` too. The same as the trace (0700 / 0600)."""
    path = tmp_path / "sessions" / "s1.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
    assert mode(path) == 0o600
    assert mode(path.parent) == 0o700


def test_an_existing_directory_and_file_keep_their_modes(tmp_path: Path) -> None:
    """A directory the user set up (HARE_SESSION_DIR, --record) is theirs to keep as it is."""
    directory = tmp_path / "shared"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    path = directory / "s1.jsonl"
    path.write_text("")
    path.chmod(0o640)
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
    assert (mode(directory), mode(path)) == (0o755, 0o640)


def test_appends_to_an_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[1])
    assert list(read_records(path)) == RECORDS[:2]


def test_a_file_in_use_cannot_be_recorded_to_again(tmp_path: Path) -> None:
    """Two writers would interleave their lines and their seq numbers."""
    path = tmp_path / "session.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(RECORDS[0])
        with pytest.raises(FileInUseError, match="in use by another hare process"):
            JsonlRecorder(path)
        assert issubclass(FileInUseError, OSError)  # callers that catch OSError still do
        recorder(RECORDS[1])
    with JsonlRecorder(path) as recorder:  # close() released it
        recorder(RECORDS[2])
    assert list(read_records(path)) == RECORDS


def test_blank_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_text("\n" + RECORDS[0].model_dump_json() + "\n\n")
    assert list(read_records(path)) == RECORDS[:1]


def test_cut_off_last_line_is_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "session.jsonl"
    whole = RECORDS[0].model_dump_json() + "\n"
    path.write_text(whole + RECORDS[1].model_dump_json()[:20])  # a crash mid-write

    with caplog.at_level(logging.WARNING, logger="hare_code.agent.recorder"):
        assert list(read_records(path)) == RECORDS[:1]
    assert caplog.records[0].getMessage() == "skipping a cut-off last line"


def test_bad_line_in_the_middle_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_text(
        RECORDS[0].model_dump_json() + "\n{oops}\n" + RECORDS[1].model_dump_json() + "\n"
    )
    with pytest.raises(RecordFileError, match=r"session\.jsonl:2: not a valid record"):
        list(read_records(path))

"""`hare replay`: which file it picks, and every way it can fail."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hare_code.agent.events import Record, TurnCancelled, TurnStarted
from hare_code.cli.main import main

AT = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def write_session(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        Record(seq=1, at=AT, event=TurnStarted(turn=1, text=text)),
        Record(seq=2, at=AT, event=TurnCancelled(turn=1)),
    ]
    path.write_text("".join(r.model_dump_json() + "\n" for r in records))
    return path


@pytest.fixture
def sessions(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HARE_SESSION_DIR", str(clean_env / "sessions"))
    return clean_env / "sessions"


def test_replays_a_given_file(
    sessions: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    session = write_session(tmp_path / "s.jsonl", "hello")
    assert main(["replay", str(session)]) == 0
    assert capsys.readouterr().out == "> hello\n! cancelled\n\n"


def test_without_a_file_replays_the_newest_session(
    sessions: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = write_session(sessions / "b-old.jsonl", "old")
    write_session(sessions / "a-new.jsonl", "new")
    os.utime(old, (0, 0))  # newest by modification time, not by name

    assert main(["replay"]) == 0
    assert capsys.readouterr().out.startswith("> new\n")


@pytest.mark.parametrize("session_dir", ["", "missing"])
def test_nothing_to_replay(
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_dir: str,
) -> None:
    monkeypatch.setenv("HARE_SESSION_DIR", session_dir)
    assert main(["replay"]) == 1
    assert "no session to replay" in capsys.readouterr().err


def test_empty_session_dir(sessions: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sessions.mkdir()
    assert main(["replay"]) == 1
    assert "no session to replay" in capsys.readouterr().err


def test_missing_file(sessions: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["replay", "nope.jsonl"]) == 1
    assert capsys.readouterr().err == "hare: no such session file: nope.jsonl\n"


def test_a_directory(sessions: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["replay", str(tmp_path)]) == 1
    assert capsys.readouterr().err.startswith(f"hare: cannot read {tmp_path}: ")


def test_damaged_file_shows_what_it_can(
    sessions: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    session = write_session(tmp_path / "s.jsonl", "hello")
    session.write_text(session.read_text().replace('"seq":2', '"seq":"two"'))

    assert main(["replay", str(session)]) == 1
    out, err = capsys.readouterr()
    assert out == "> hello\n"
    assert err.startswith(f"hare: {session}: damaged session file: {session}:2: not a valid record")

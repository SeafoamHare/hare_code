"""The scrollback view's own text: what it prints must not drive the terminal, and the
status line's count of sessions."""

import pytest

from hare_code.protocol.common import SessionSummary
from hare_code.tui.scrollback import counts, visible


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("clear\x1b[2Jscreen", "clear\\x1b[2Jscreen"),
        ("title\x1b]2;pwned\x07", "title\\x1b]2;pwned\\x07"),
        ("over\rwrite", "over\\x0dwrite"),
        ("back\x08space\x7f", "back\\x08space\\x7f"),
        ("tabs\tand\nnewlines stay", "tabs\tand\nnewlines stay"),
        ("中文 · ok", "中文 · ok"),
    ],
)
def test_control_characters_are_made_visible(text: str, shown: str) -> None:
    assert visible(text) == shown


def summary(session_id: str, state: str) -> SessionSummary:
    turns = 0 if state == "idle" else 1
    return SessionSummary.model_validate(
        {
            "session_id": session_id,
            "workspace": "/w",
            "llm_name": "fake LLM",
            "state": state,
            "turns": turns,
            "last_outcome": None,
            "usage": None,
        }
    )


def test_sessions_are_counted_by_state() -> None:
    sessions = [summary("s-1", "idle"), summary("s-2", "running"), summary("s-3", "waiting")]
    assert counts(sessions) == "3 sessions: 1 running, 1 waiting, 1 idle"
    assert counts(sessions[:1]) == "1 session: 1 idle"
    assert counts([]) == "no sessions"

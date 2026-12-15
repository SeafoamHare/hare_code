"""The scrollback view's own text: the status line's count of sessions.

That nothing it prints drives the terminal is tested with visible(), in cli/test_render.py.
"""

from hare_code.protocol.common import SessionSummary
from hare_code.tui.scrollback import counts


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

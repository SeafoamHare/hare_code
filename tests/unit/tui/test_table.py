"""How the TUI's overview table shows one session."""

from hare_code.protocol.common import SessionSummary, TokenUsage
from hare_code.tui.table import COLUMNS, lines, row


def summary(**fields: object) -> SessionSummary:
    values: dict[str, object] = {
        "session_id": "s-1a2b3c4d",
        "workspace": "/work",
        "llm_name": "fake LLM",
        "state": "idle",
        "turns": 0,
        "last_outcome": None,
        "usage": None,
    }
    return SessionSummary.model_validate(values | fields)


def test_one_cell_per_column() -> None:
    assert len(row(summary())) == len(COLUMNS)


def test_a_new_session() -> None:
    assert row(summary()) == ("s-1a2b3c4d", "idle", "0", "-", "-", "fake LLM", "/work")


def test_a_running_session_after_a_failed_turn() -> None:
    cells = row(summary(state="running", turns=2, last_outcome="failed"))

    assert cells[1:4] == ("running", "2", "failed")


def test_tokens_so_far() -> None:
    usage = TokenUsage(input_tokens=2602, output_tokens=104)

    cells = row(summary(turns=1, last_outcome="finished", usage=usage))

    assert cells[4] == "in 2602 out 104"


def test_the_list_lines_up_its_columns_and_marks_the_watched_session() -> None:
    a = summary(session_id="s-a", workspace="/a")
    b = summary(
        session_id="s-bbbbbbbb", state="running", turns=12, last_outcome="failed", workspace="/b"
    )

    assert lines([(1, a), (3, b)], "s-bbbbbbbb") == [
        "   #  session     state    turns  last    tokens  llm       workspace",
        "   1  s-a         idle     0      -       -       fake LLM  /a",
        "*  3  s-bbbbbbbb  running  12     failed  -       fake LLM  /b",
    ]


def test_no_sessions() -> None:
    assert lines([], None) == ["(no sessions)"]

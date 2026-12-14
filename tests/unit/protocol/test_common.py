"""Types shared by results and events: SessionSummary must describe a state that can exist."""

import typing

import pytest
from pydantic import ValidationError

from hare_code import config
from hare_code.agent import approval
from hare_code.protocol.common import Decision, SessionSummary, TokenUsage, ToolMode


def _summary(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "session_id": "s-1",
        "workspace": "/work",
        "llm_name": "fake LLM",
        "state": "idle",
        "turns": 0,
        "last_outcome": None,
        "usage": None,
    }
    return fields | overrides


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="new-session"),
        pytest.param({"state": "running", "turns": 1}, id="first-turn-running"),
        pytest.param(
            {
                "turns": 2,
                "last_outcome": "cancelled",
                "usage": {"input_tokens": 9, "output_tokens": 1},
            },
            id="idle-after-two-turns",
        ),
        pytest.param(
            {"state": "running", "turns": 3, "last_outcome": "failed"}, id="third-turn-running"
        ),
    ],
)
def test_summary_round_trip(overrides: dict[str, object]) -> None:
    raw = _summary(**overrides)
    summary = SessionSummary.model_validate(raw)
    assert SessionSummary.model_validate_json(summary.model_dump_json()) == summary
    if raw["usage"] is not None:
        assert summary.usage == TokenUsage(input_tokens=9, output_tokens=1)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"state": "running"}, id="running-without-a-turn"),
        pytest.param({"last_outcome": "finished"}, id="outcome-without-a-turn"),
        pytest.param({"turns": 1}, id="idle-after-a-turn-without-outcome"),
        pytest.param(
            {"state": "running", "turns": 1, "last_outcome": "finished"},
            id="outcome-while-first-turn-runs",
        ),
        pytest.param({"state": "running", "turns": 2}, id="second-turn-without-outcome"),
        pytest.param({"state": "busy"}, id="unknown-state"),
        pytest.param({"turns": 1, "last_outcome": "done"}, id="unknown-outcome"),
        pytest.param({"turns": -1}, id="negative-turns"),
        pytest.param({"session_id": ""}, id="empty-session-id"),
        pytest.param({"extra": 1}, id="unknown-field"),
    ],
)
def test_summary_rejects_impossible_states(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SessionSummary.model_validate(_summary(**overrides))


def test_summary_requires_every_field() -> None:
    # A snapshot leaves nothing to the reader's guess: null must be said, not omitted.
    raw = _summary()
    del raw["last_outcome"]
    with pytest.raises(ValidationError):
        SessionSummary.model_validate(raw)


def test_a_waiting_session_is_in_a_turn() -> None:
    waiting = SessionSummary.model_validate(_summary(state="waiting", turns=1))
    assert waiting.state == "waiting"
    with pytest.raises(ValidationError):
        SessionSummary.model_validate(_summary(state="waiting", turns=0))


def test_copies_have_the_values_of_the_originals() -> None:
    # protocol depends on nothing else in hare_code, so these are copies.
    assert typing.get_args(Decision.__value__) == typing.get_args(approval.Decision.__value__)
    assert typing.get_args(ToolMode.__value__) == typing.get_args(config.ToolMode)

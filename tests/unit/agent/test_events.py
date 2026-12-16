"""EventBus: numbering, order, isolation of broken handlers; Record survives a JSON round trip."""

import logging
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from hare_code.agent.events import (
    NULL_SINK,
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    EventBus,
    HistoryCleared,
    HistoryCompacted,
    LLMReplied,
    LLMRequested,
    MemoryLoaded,
    MemorySource,
    Record,
    RecordingSink,
    SessionResumed,
    SessionSettings,
    SessionStarted,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock, assistant

START = datetime(2026, 12, 7, 16, 0, tzinfo=UTC)


def fixed_clock() -> datetime:
    return START


CALL = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md"})
ONE_OF_EACH: list[AgentEvent] = [
    TurnStarted(turn=1, text="How many lines?"),
    LLMRequested(turn=1, step=1),
    LLMReplied(turn=1, step=1, message=assistant("Reading", CALL), stop_reason="tool_use"),
    ToolStarted(turn=1, call=CALL),
    ApprovalRequested(
        turn=1,
        call_id="t1",
        tool="bash",
        command="sleep 1 &",
        description="wait",
        warnings=("this command may leave processes running after it ends",),
    ),
    ApprovalResolved(turn=1, call_id="t1", decision="deny", by="c3", reason="the user denied it"),
    ToolFinished(
        turn=1,
        name="read_file",
        result=ToolResultBlock(tool_use_id="t1", content="     1\ta"),
        duration_ms=12,
    ),
    TurnFinished(turn=1, steps=2),
    TurnFailed(turn=1, error="MaxStepsExceededError: no final answer after 20 LLM calls"),
    TurnCancelled(turn=1),
    HistoryCleared(turn=2, call_ids=("t1", "t2"), chars_saved=96000),
    HistoryCompacted(
        turn=2,
        summary="## Goal\ncount lines",
        kept_from=4,
        turns_summarized=1,
        tokens_before=99000,
        tokens_after=9000,
    ),
    MemoryLoaded(
        sources=(
            MemorySource(
                layer="project",
                kind="instructions",
                path="/work/HARE.md",
                size=21,
                sha256="5" * 64,
                truncated=False,
                error=None,
            ),
        )
    ),
    SessionStarted(
        session_id="s-1",
        workspace="/work",
        llm="echo",
        model=None,
        bash="ask",
        write="allow",
        max_steps=20,
        task_list=None,
    ),
    SessionResumed(
        session_id="s-1",
        workspace="/work",
        llm="nim",
        model="m",
        bash="off",
        write="off",
        max_steps=5,
        task_list="20261216-101530-s-1",
    ),
]


def test_records_are_numbered_and_timestamped() -> None:
    times = iter([START, START, START + timedelta(seconds=1)])  # the first is __init__'s check
    bus = EventBus(clock=lambda: next(times))
    got: list[Record] = []
    bus.subscribe(got.append)

    bus.emit(TurnStarted(turn=1, text="a"))
    bus.emit(TurnCancelled(turn=1))

    assert got == [
        Record(seq=1, at=START, event=TurnStarted(turn=1, text="a")),
        Record(seq=2, at=START + timedelta(seconds=1), event=TurnCancelled(turn=1)),
    ]


def test_last_seq_counts_emitted_events_even_unwatched() -> None:
    bus = EventBus()
    assert bus.last_seq == 0
    bus.emit(TurnStarted(turn=1, text="a"))  # no subscriber: still numbered
    bus.emit(TurnCancelled(turn=1))
    assert bus.last_seq == 2


def test_handlers_run_in_subscription_order() -> None:
    bus = EventBus(clock=fixed_clock)
    order: list[str] = []
    bus.subscribe(lambda _: order.append("first"))
    bus.subscribe(lambda _: order.append("second"))
    bus.emit(TurnCancelled(turn=1))
    assert order == ["first", "second"]


def test_emit_with_no_subscribers_is_fine() -> None:
    EventBus(clock=fixed_clock).emit(TurnCancelled(turn=1))


def test_a_broken_handler_does_not_stop_the_others(caplog: pytest.LogCaptureFixture) -> None:
    bus = EventBus(clock=fixed_clock)
    got: list[Record] = []

    def broken(_: Record) -> None:
        raise RuntimeError("display bug")

    bus.subscribe(broken)
    bus.subscribe(got.append)
    with caplog.at_level(logging.ERROR, logger="hare_code.agent.events"):
        bus.emit(TurnCancelled(turn=1))

    assert [r.seq for r in got] == [1]
    (log_record,) = caplog.records
    assert log_record.getMessage() == "event handler failed"
    assert log_record.__dict__["event"] == "turn.cancelled"


def test_unsubscribe_inside_a_handler() -> None:
    bus = EventBus(clock=fixed_clock)
    first: list[int] = []
    second: list[int] = []

    def once(record: Record) -> None:
        first.append(record.seq)
        unsubscribe()

    unsubscribe = bus.subscribe(once)
    bus.subscribe(lambda record: second.append(record.seq))

    bus.emit(TurnCancelled(turn=1))
    bus.emit(TurnCancelled(turn=1))

    assert first == [1]
    assert second == [1, 2]  # the later handler still got the event during which it happened


def test_unsubscribe_twice_is_harmless() -> None:
    bus = EventBus(clock=fixed_clock)
    unsubscribe = bus.subscribe(lambda _: None)
    unsubscribe()
    unsubscribe()


def test_unsubscribe_twice_keeps_another_subscription_of_the_same_handler() -> None:
    bus = EventBus(clock=fixed_clock)
    got: list[int] = []

    def handler(record: Record) -> None:
        got.append(record.seq)

    first = bus.subscribe(handler)
    bus.subscribe(handler)
    first()
    first()

    bus.emit(TurnCancelled(turn=1))

    assert got == [1]


def test_unsubscribe_all_ends_every_subscription() -> None:
    bus = EventBus(clock=fixed_clock)
    got: list[int] = []
    unsubscribe = bus.subscribe(lambda record: got.append(record.seq))
    bus.subscribe(lambda record: got.append(record.seq))
    bus.emit(TurnCancelled(turn=1))

    bus.unsubscribe_all()
    bus.emit(TurnCancelled(turn=1))
    unsubscribe()  # its handler is gone already: harmless

    assert got == [1, 1]
    assert bus.last_seq == 2


def test_naive_clock_is_rejected_up_front() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        EventBus(clock=lambda: datetime(2026, 12, 7, 16, 0))


def test_default_clock_is_aware() -> None:
    bus = EventBus()
    got: list[Record] = []
    bus.subscribe(got.append)
    bus.emit(TurnCancelled(turn=1))
    assert got[0].at.tzinfo is not None


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda event: event.type)
def test_record_json_round_trip(event: AgentEvent) -> None:
    record = Record(seq=7, at=START, event=event)
    assert Record.model_validate_json(record.model_dump_json()) == record


def test_one_of_each_covers_every_event_type() -> None:
    union, _ = get_args(AgentEvent.__value__)
    every_type = {cls.model_fields["type"].default for cls in get_args(union)}
    assert {event.type for event in ONE_OF_EACH} == every_type


def test_recording_sink_and_null_sink() -> None:
    sink = RecordingSink()
    for event in ONE_OF_EACH:
        sink.emit(event)
        NULL_SINK.emit(event)
    assert sink.events == ONE_OF_EACH


def test_settings_drop_the_event_type() -> None:
    started = ONE_OF_EACH[-2]  # the last two are the session's opening events
    assert isinstance(started, SessionStarted)
    settings = started.settings()
    assert type(settings) is SessionSettings
    assert SessionResumed(**settings.model_dump()).settings() == settings


def test_tool_mode_is_the_config_one() -> None:
    """agent/ keeps its own copy, as it never reads Config."""
    from hare_code import config
    from hare_code.agent import events

    assert get_args(events.ToolMode.__value__) == get_args(config.ToolMode)


def test_history_compacted_has_a_summary_or_an_error() -> None:
    ok = dict(turn=1, kept_from=2, turns_summarized=1, tokens_before=900)
    HistoryCompacted(summary=None, error="503", **ok)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="summary or an error"):
        HistoryCompacted(summary="s", error="503", tokens_after=9, **ok)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="summary or an error"):
        HistoryCompacted(summary=None, **ok)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tokens_after"):
        HistoryCompacted(summary="s", **ok)  # type: ignore[arg-type]

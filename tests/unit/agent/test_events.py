"""EventBus: numbering, order, isolation of broken handlers; Record survives a JSON round trip."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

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
    McpLoaded,
    McpServer,
    MemoryLoaded,
    MemorySource,
    Record,
    RecordingSink,
    SandboxChanged,
    SessionResumed,
    SessionSettings,
    SessionStarted,
    SkillsLoaded,
    SkillSource,
    SubagentFinished,
    SubagentOutcome,
    SubagentStarted,
    TaggedSink,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
    is_root,
    parent_path,
)
from hare_code.agent.llm import Usage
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
    SubagentStarted(
        turn=1,
        id="1",
        call_id="t2",
        role="reviewer",
        description="Review the diff",
        prompt="Review the change to loop.py",
        background=False,
        tools=("read_file", "list_dir", "bash"),
    ),
    SubagentFinished(
        turn=1,
        agent="1",
        id="1.2",
        outcome="finished",
        result="No findings.",
        steps=3,
        usage=Usage(input_tokens=900, output_tokens=40),
    ),
    McpLoaded(
        servers=(
            McpServer(
                name="github",
                status="ready",
                protocol_version="2025-11-25",
                server="github-mcp 1.2.0",
                tools=("mcp__github__search_code",),
                skipped=("delete_repository: turned off in the MCP config",),
                error=None,
            ),
            McpServer(
                name="slack",
                status="error",
                protocol_version=None,
                server=None,
                tools=(),
                skipped=(),
                error="MCP server slack: command not found: slack-mcp",
            ),
        )
    ),
    SandboxChanged(state="starting"),
    SandboxChanged(state="stopped", detail="it ran out of memory"),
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
    SkillsLoaded(
        sources=(
            SkillSource(
                layer="project",
                name="release",
                path="/work/.hare/skills/release/SKILL.md",
                status="listed",
                size=140,
                sha256="6" * 64,
                error=None,
            ),
            SkillSource(
                layer="global",
                name="broken",
                path="~/.hare/skills/broken/SKILL.md",
                status="error",
                size=9,
                sha256="7" * 64,
                error="description is missing",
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


def test_a_record_written_before_subagents_is_the_root_s() -> None:
    line = Record(seq=1, at=START, event=TurnStarted(turn=1, text="hi")).model_dump(mode="json")
    del line["event"]["agent"]
    record = Record.model_validate_json(json.dumps(line))
    assert isinstance(record.event, TurnStarted)
    assert record.event.agent is None


def test_a_subagent_s_event_survives_a_round_trip() -> None:
    record = Record(seq=3, at=START, event=ToolStarted(turn=1, agent="1.2", call=CALL))
    assert Record.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize("path", ["0", "01", "1.", ".1", "1..2", "a", "1.0", ""])
def test_an_agent_path_is_numbers_from_1_joined_by_dots(path: str) -> None:
    with pytest.raises(ValueError, match="pattern"):
        TurnStarted(turn=1, agent=path, text="hi")


def test_parent_path() -> None:
    assert parent_path("1") is None
    assert parent_path("3.12") == "3"
    assert parent_path("1.2.3") == "1.2"


def test_is_root() -> None:
    assert is_root(TurnStarted(turn=1, text="hi"))
    assert is_root(ONE_OF_EACH[-1])  # session.resumed belongs to no agent
    assert is_root(SubagentStarted(**STARTED))  # the root's own event, about subagent 1
    assert not is_root(TurnStarted(turn=1, agent="1", text="hi"))


STARTED: dict[str, Any] = dict(
    turn=1,
    id="1",
    call_id="t2",
    role="planner",
    description="d",
    prompt="p",
    background=True,
    tools=(),
)


@pytest.mark.parametrize(("agent", "id"), [(None, "1.1"), ("1", "1"), ("1", "2.1"), ("1", "1.1.1")])
def test_a_subagent_event_is_about_one_of_its_agent_s_own_subagents(
    agent: str | None, id: str
) -> None:
    with pytest.raises(ValueError, match=f"subagent {id} was not started by agent {agent}"):
        SubagentStarted(**{**STARTED, "agent": agent, "id": id})
    with pytest.raises(ValueError, match="was not started by"):
        SubagentFinished(turn=1, agent=agent, id=id, outcome="cancelled", steps=0)


@pytest.mark.parametrize(
    ("outcome", "result", "error"),
    [
        ("finished", "done", None),
        ("failed", None, "no final answer after 15 LLM calls"),
        ("lost", None, "hare-core stopped while it ran"),
        ("cancelled", None, None),
    ],
)
def test_subagent_finished_carries_what_its_outcome_says(
    outcome: SubagentOutcome, result: str | None, error: str | None
) -> None:
    SubagentFinished(turn=1, id="1", outcome=outcome, result=result, error=error, steps=2)
    shape = (result is not None, error is not None)
    combos = [(r, e) for r in (None, "done") for e in (None, "boom")]
    wrong = [(r, e) for r, e in combos if (r is not None, e is not None) != shape]
    assert len(wrong) == 3
    for r, e in wrong:
        with pytest.raises(ValueError, match=f"a {outcome} subagent has"):
            SubagentFinished(turn=1, id="1", outcome=outcome, result=r, error=e, steps=2)


def test_tagged_sink_names_the_subagent_on_its_events() -> None:
    root = RecordingSink()
    sink = TaggedSink(root, "1")
    sink.emit(TurnStarted(turn=1, text="Review loop.py"))
    sink.emit(ToolStarted(turn=1, call=CALL))
    assert [event.agent for event in root.events] == ["1", "1"]  # type: ignore[union-attr]
    assert root.events[0] == TurnStarted(turn=1, agent="1", text="Review loop.py")


def test_tagged_sink_passes_a_deeper_subagent_s_events_as_they_are() -> None:
    root = RecordingSink()
    child = TaggedSink(root, "1")
    grandchild = TaggedSink(child, "1.1")
    grandchild.emit(TurnStarted(turn=1, text="plan"))
    child.emit(SubagentFinished(turn=1, agent="1", id="1.1", outcome="cancelled", steps=0))
    assert [(event.type, event.agent) for event in root.events] == [  # type: ignore[union-attr]
        ("turn.started", "1.1"),
        ("subagent.finished", "1"),
    ]


def test_tagged_sink_passes_events_of_no_agent() -> None:
    root = RecordingSink()
    TaggedSink(root, "2").emit(ONE_OF_EACH[-1])
    assert root.events == [ONE_OF_EACH[-1]]


def test_tagged_sink_keeps_the_last_stop_reason_of_its_own_replies() -> None:
    root = RecordingSink()
    child = TaggedSink(root, "1")
    grandchild = TaggedSink(child, "1.1")
    assert child.last_stop_reason is None
    reply = assistant("Half an answer")
    child.emit(LLMReplied(turn=1, step=1, message=reply, stop_reason="max_tokens"))
    grandchild.emit(LLMReplied(turn=1, step=1, message=reply, stop_reason="end_turn"))
    assert child.last_stop_reason == "max_tokens"  # the grandchild's reply is not its own
    assert grandchild.last_stop_reason == "end_turn"


@pytest.mark.parametrize("path", ["", "0", "1.", "x"])
def test_tagged_sink_needs_a_subagent_s_path(path: str) -> None:
    with pytest.raises(ValueError, match="not a subagent's path"):
        TaggedSink(RecordingSink(), path)


def test_tagged_sink_counts_its_own_replies_and_keeps_its_turn_s_usage() -> None:
    root = RecordingSink()
    child = TaggedSink(root, "1")
    grandchild = TaggedSink(child, "1.1")
    used = Usage(input_tokens=5, output_tokens=1)
    reply = assistant("ok")
    assert (child.steps, child.usage) == (0, None)

    child.emit(LLMReplied(turn=1, step=1, message=reply, stop_reason="end_turn", usage=used))
    grandchild.emit(LLMReplied(turn=1, step=1, message=reply, stop_reason="end_turn"))
    grandchild.emit(TurnFinished(turn=1, steps=1, usage=used + used))
    assert (child.steps, child.usage) == (1, None)  # the grandchild's are its own

    child.emit(TurnFailed(turn=1, error="x", usage=used))
    assert (child.steps, child.usage) == (1, used)
    assert (grandchild.steps, grandchild.usage) == (1, used + used)

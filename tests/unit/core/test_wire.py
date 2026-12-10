"""to_wire: every agent event has a wire form, and the wire form is what a client may rely on."""

import json
import typing
from datetime import UTC, datetime

import pytest

from hare_code.agent.events import (
    AgentEvent,
    LLMReplied,
    LLMRequested,
    Record,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import Usage
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock, assistant
from hare_code.core.wire import to_wire, wire_event
from hare_code.protocol import events as wire
from hare_code.protocol.events import PREVIEW_MAX_CHARS, EventNotification, parse_server_line

AT = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
CALL = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md", "limit": 3})
USAGE = Usage(input_tokens=296, output_tokens=48, reasoning_tokens=27)


def finished(content: str, *, is_error: bool = False) -> ToolFinished:
    return ToolFinished(
        turn=1,
        name="read_file",
        result=ToolResultBlock(tool_use_id="t1", content=content, is_error=is_error),
        duration_ms=12,
    )


ONE_OF_EACH: list[AgentEvent] = [
    TurnStarted(turn=1, text="How many lines?"),
    LLMRequested(turn=1, step=1),
    LLMReplied(
        turn=1, step=1, message=assistant("Reading", CALL), stop_reason="tool_use", usage=USAGE
    ),
    ToolStarted(turn=1, call=CALL),
    finished("     1\ta"),
    TurnFinished(turn=1, steps=2, usage=USAGE),
    TurnFailed(turn=2, error="MaxStepsExceededError: no final answer after 20 LLM calls"),
    TurnCancelled(turn=3),
]


def test_every_agent_event_type_is_covered() -> None:
    union = typing.get_args(typing.get_args(AgentEvent.__value__)[0])
    assert {type(e) for e in ONE_OF_EACH} == set(union)


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_the_wire_event_keeps_the_type_and_turn(event: AgentEvent) -> None:
    got = wire_event(event)
    assert (got.type, got.turn) == (event.type, event.turn)  # type: ignore[union-attr]


def test_plain_events_carry_over_field_for_field() -> None:
    assert wire_event(ONE_OF_EACH[0]) == wire.TurnStartedEvent(turn=1, text="How many lines?")
    assert wire_event(ONE_OF_EACH[1]) == wire.LLMRequestedEvent(turn=1, step=1)
    assert wire_event(ONE_OF_EACH[6]) == wire.TurnFailedEvent(
        turn=2, error="MaxStepsExceededError: no final answer after 20 LLM calls"
    )
    assert wire_event(ONE_OF_EACH[7]) == wire.TurnCancelledEvent(turn=3)


def test_a_reply_is_flattened_to_text_and_tool_calls() -> None:
    reply = LLMReplied(
        turn=1,
        step=2,
        message=assistant("Reading ", CALL, "both"),
        stop_reason="max_tokens",
        usage=USAGE,
    )

    assert wire_event(reply) == wire.LLMRepliedEvent(
        turn=1,
        step=2,
        stop_reason="max_tokens",
        text="Reading both",  # the text blocks joined, as the terminal shows them
        tool_uses=(
            wire.ToolCall(id="t1", name="read_file", input={"path": "README.md", "limit": 3}),
        ),
        usage=wire.TokenUsage(input_tokens=296, output_tokens=48, reasoning_tokens=27),
    )


def test_usage_carries_every_count_and_none_stays_none() -> None:
    full = Usage(
        input_tokens=1,
        output_tokens=2,
        cache_read_tokens=3,
        cache_write_tokens=4,
        reasoning_tokens=5,
    )
    got = wire_event(TurnFinished(turn=1, steps=1, usage=full))
    assert got.usage is not None  # type: ignore[union-attr]
    assert got.usage.model_dump() == full.model_dump()  # type: ignore[union-attr]
    assert wire_event(TurnFinished(turn=1, steps=1)).usage is None  # type: ignore[union-attr]


def test_a_started_tool_shows_its_call() -> None:
    assert wire_event(ToolStarted(turn=1, call=CALL)) == wire.ToolStartedEvent(
        turn=1,
        call=wire.ToolCall(id="t1", name="read_file", input={"path": "README.md", "limit": 3}),
    )


def test_a_short_tool_result_is_sent_whole() -> None:
    got = wire_event(finished("     1\ta", is_error=True))

    assert got == wire.ToolFinishedEvent(
        turn=1,
        tool_use_id="t1",
        name="read_file",
        is_error=True,
        preview="     1\ta",
        content_chars=8,
        truncated=False,
        duration_ms=12,
    )


@pytest.mark.parametrize("extra", [1, 100_000])
def test_a_long_tool_result_is_cut_to_a_preview(extra: int) -> None:
    content = "x" * (PREVIEW_MAX_CHARS + extra)

    got = wire_event(finished(content))

    assert isinstance(got, wire.ToolFinishedEvent)
    assert got.preview == content[:PREVIEW_MAX_CHARS]
    assert (got.content_chars, got.truncated) == (len(content), True)


def test_a_result_of_exactly_the_preview_size_is_not_truncated() -> None:
    got = wire_event(finished("x" * PREVIEW_MAX_CHARS))
    assert not got.truncated  # type: ignore[union-attr]


def test_to_wire_keeps_seq_and_time_and_names_the_session() -> None:
    record = Record(seq=7, at=AT, event=ONE_OF_EACH[3])

    params = to_wire(record, session_id="s-1")

    assert (params.session_id, params.seq, params.at) == ("s-1", 7, AT)
    assert params.event == wire_event(record.event)


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_what_to_wire_makes_is_a_line_a_client_can_read(event: AgentEvent) -> None:
    sent = EventNotification(
        jsonrpc="2.0", params=to_wire(Record(seq=1, at=AT, event=event), "s-1")
    )

    line = sent.model_dump_json()

    assert parse_server_line(line) == sent
    assert "\n" not in line
    assert json.loads(line)["method"] == "event"

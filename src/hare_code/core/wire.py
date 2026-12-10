"""to_wire: an agent Record as the event a client receives (hare_code.protocol.events).

    params = to_wire(record, session_id="s-1")     # for an EventNotification
    event = wire_event(record.event)               # for a display that needs only the event

Agent events are internal and free to change; the wire events are a contract. This is the
one place that maps the first onto the second, and it leaves out what a display does not
need and a line could not carry:

- llm.replied: the reply's Message becomes its text (the text blocks joined, as
  Message.text does) and its tool calls.
- tool.finished: the result becomes a preview of at most PREVIEW_MAX_CHARS characters,
  with its full length and whether the preview is all of it. The whole result stays in
  the history and the session file.

It lives in core because agent and protocol may not depend on each other; the CLI uses it
too, so the terminal, a replay and hare-core's clients all render the same wire events.
"""

from typing import assert_never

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
from hare_code.agent.messages import ToolUseBlock
from hare_code.protocol import events as wire
from hare_code.protocol.events import PREVIEW_MAX_CHARS, Event, EventParams


def to_wire(record: Record, session_id: str) -> EventParams:
    """The params of the event notification for `record`, a record of session `session_id`."""
    return EventParams(
        session_id=session_id, seq=record.seq, at=record.at, event=wire_event(record.event)
    )


def wire_event(event: AgentEvent) -> Event:
    match event:
        case TurnStarted():
            return wire.TurnStartedEvent(turn=event.turn, text=event.text)
        case LLMRequested():
            return wire.LLMRequestedEvent(turn=event.turn, step=event.step)
        case LLMReplied():
            return wire.LLMRepliedEvent(
                turn=event.turn,
                step=event.step,
                stop_reason=event.stop_reason,
                text=event.message.text,
                tool_uses=tuple(_call(call) for call in event.message.tool_uses),
                usage=wire_usage(event.usage),
            )
        case ToolStarted():
            return wire.ToolStartedEvent(turn=event.turn, call=_call(event.call))
        case ToolFinished():
            content = event.result.content
            preview = content[:PREVIEW_MAX_CHARS]
            return wire.ToolFinishedEvent(
                turn=event.turn,
                tool_use_id=event.result.tool_use_id,
                name=event.name,
                is_error=event.result.is_error,
                preview=preview,
                content_chars=len(content),
                truncated=len(preview) < len(content),
                duration_ms=event.duration_ms,
            )
        case TurnFinished():
            return wire.TurnFinishedEvent(
                turn=event.turn, steps=event.steps, usage=wire_usage(event.usage)
            )
        case TurnFailed():
            return wire.TurnFailedEvent(
                turn=event.turn, error=event.error, usage=wire_usage(event.usage)
            )
        case TurnCancelled():
            return wire.TurnCancelledEvent(turn=event.turn, usage=wire_usage(event.usage))
        case _:
            assert_never(event)


def _call(call: ToolUseBlock) -> wire.ToolCall:
    return wire.ToolCall(id=call.id, name=call.name, input=call.input)


def wire_usage(usage: Usage | None) -> wire.TokenUsage | None:
    return None if usage is None else wire.TokenUsage(**usage.model_dump())

"""to_wire: an agent Record as the event a client receives (hare_code.protocol.events).

    params = to_wire(record, session_id="s-1")
    line = event_line(params)                      # the notification, ready to send
    event = wire_event(record.event)               # for a display that needs only the event

Agent events are internal and free to change; the wire events are a contract. This is the
one place that maps the first onto the second, and it leaves out what a display does not
need and a line could not carry:

- llm.replied: the reply's Message becomes its text (the text blocks joined, as
  Message.text does) and its tool calls.
- tool.finished: the result becomes a preview of at most PREVIEW_MAX_CHARS characters,
  with its full length and whether the preview is all of it. The whole result stays in
  the history and the session file.

A subagent's events keep their `agent`, so a display can tell them from the root's.

event_line is the last guard before the socket: a client cannot read a line longer than
MAX_LINE_BYTES and drops the connection, and it would do so again on every replay. The
limit on a request does not help, since the event wraps the same text in more bytes.

It lives in core because agent and protocol may not depend on each other; the CLI uses it
too, so the terminal, a replay and hare-core's clients all render the same wire events.
"""

from typing import assert_never

from pydantic import JsonValue

from hare_code.agent.events import (
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    HistoryCleared,
    HistoryCompacted,
    LLMReplied,
    LLMRequested,
    McpLoaded,
    MemoryLoaded,
    Record,
    SandboxChanged,
    SessionResumed,
    SessionStarted,
    SkillsLoaded,
    SubagentFinished,
    SubagentStarted,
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
from hare_code.protocol.events import PREVIEW_MAX_CHARS, Event, EventNotification, EventParams
from hare_code.protocol.transport import MAX_LINE_BYTES

# The longest string left in an event that is too long for a line, tried in turn until it
# fits. One string always fits at the first: JSON needs at most 6 bytes for a character.
# The smaller ones are for tool calls with many long strings.
CUT_LIMITS = (64 * 1024, 4096, 256)


def to_wire(record: Record, session_id: str) -> EventParams:
    """The params of the event notification for `record`, a record of session `session_id`."""
    return EventParams(
        session_id=session_id, seq=record.seq, at=record.at, event=wire_event(record.event)
    )


def wire_event(event: AgentEvent) -> Event:
    out = _wire_event(event)
    agent: str | None = getattr(event, "agent", None)  # None too for events of no agent
    return out if agent is None else out.model_copy(update={"agent": agent})


def _wire_event(event: AgentEvent) -> Event:
    match event:
        case SessionStarted():
            return wire.SessionStartedEvent.model_validate(_settings(event))
        case SessionResumed():
            return wire.SessionResumedEvent.model_validate(_settings(event))
        case MemoryLoaded():
            return wire.MemoryLoadedEvent.model_validate(event.model_dump())
        case SkillsLoaded():
            return wire.SkillsLoadedEvent.model_validate(event.model_dump())
        case McpLoaded():
            return wire.McpLoadedEvent.model_validate(event.model_dump())
        case SandboxChanged():
            return wire.SandboxChangedEvent(state=event.state, detail=event.detail)
        case TurnStarted():
            if event.skill is None:
                return wire.TurnStartedEvent(turn=event.turn, text=event.text)
            # The skill's instructions are the model's; a client shows what the user typed.
            return wire.TurnStartedEvent(turn=event.turn, text=event.typed or "", skill=event.skill)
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
        case ApprovalRequested():
            return wire.ApprovalRequestedEvent(
                turn=event.turn,
                call_id=event.call_id,
                tool=event.tool,
                command=event.command,
                description=event.description,
                warnings=event.warnings,
                diff=event.diff,
            )
        case ApprovalResolved():
            return wire.ApprovalResolvedEvent(
                turn=event.turn,
                call_id=event.call_id,
                decision=event.decision,
                by=event.by,
                reason=event.reason,
            )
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
        case HistoryCleared():
            return wire.HistoryClearedEvent(
                turn=event.turn, results=len(event.call_ids), chars_saved=event.chars_saved
            )
        case HistoryCompacted():
            return wire.HistoryCompactedEvent(
                turn=event.turn,
                summary_chars=None if event.summary is None else len(event.summary),
                error=event.error,
                turns_summarized=event.turns_summarized,
                tokens_before=event.tokens_before,
                tokens_after=event.tokens_after,
                usage=wire_usage(event.usage),
                focus=event.focus,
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
        case SubagentStarted():
            return wire.SubagentStartedEvent(
                turn=event.turn,
                id=event.id,
                call_id=event.call_id,
                role=event.role,
                description=event.description,
                prompt=event.prompt,
                background=event.background,
                tools=event.tools,
            )
        case SubagentFinished():
            return wire.SubagentFinishedEvent(
                turn=event.turn,
                id=event.id,
                outcome=event.outcome,
                result=event.result,
                error=event.error,
                steps=event.steps,
                usage=wire_usage(event.usage),
            )
        case _:
            assert_never(event)


def _settings(event: SessionStarted | SessionResumed) -> dict[str, JsonValue]:
    """The settings as the wire carries them: session_id is the notification's own."""
    return event.settings().model_dump(exclude={"session_id"})


def _call(call: ToolUseBlock) -> wire.ToolCall:
    return wire.ToolCall(id=call.id, name=call.name, input=call.input)


def wire_usage(usage: Usage | None) -> wire.TokenUsage | None:
    return None if usage is None else wire.TokenUsage(**usage.model_dump())


def event_line(params: EventParams) -> bytes | None:
    """The event notification as one line (without its newline) that a client can read.

    An event too long for that is cut and marked `truncated`. None when even that does not
    help (a tool call's id or name is the long part): the client sees the gap in seq.
    """
    line = _encode(params)
    if _fits(line):
        return line
    for limit in CUT_LIMITS:
        line = _encode(_cut(params, limit))
        if _fits(line):
            return line
    # What is left is in the tool calls: numbers, long keys, or very many strings.
    line = _encode(_cut(params, CUT_LIMITS[-1], drop_inputs=True))
    return line if _fits(line) else None


def _encode(params: EventParams) -> bytes:
    return EventNotification(jsonrpc="2.0", params=params).model_dump_json().encode()


def _fits(line: bytes) -> bool:
    return len(line) + 1 <= MAX_LINE_BYTES  # + 1: the newline


def _cut(params: EventParams, limit: int, *, drop_inputs: bool = False) -> EventParams:
    """`params` with every text and tool input string cut to `limit` characters.

    An id stays whole, since it pairs a call with its result; so does an event that carries
    no text of its own.
    """

    def cut_call(call: wire.ToolCall) -> wire.ToolCall:
        kept = {} if drop_inputs else _shorten(call.input, limit)
        return call.model_copy(update={"input": kept})

    event = params.event
    update: dict[str, object]
    match event:
        case wire.TurnStartedEvent(text=text):
            update = {"text": text[:limit]}
        case wire.LLMRepliedEvent(text=text, tool_uses=calls):
            update = {"text": text[:limit], "tool_uses": tuple(cut_call(c) for c in calls)}
        case wire.ToolStartedEvent(call=call):
            update = {"call": cut_call(call)}
        case wire.TurnFailedEvent(error=error):
            update = {"error": error[:limit]}
        case wire.HistoryCompactedEvent(error=error, focus=focus):
            update = {
                "error": None if error is None else error[:limit],
                "focus": None if focus is None else focus[:limit],
            }
        case wire.SubagentStartedEvent(description=description, prompt=prompt):
            update = {"description": description[:limit], "prompt": prompt[:limit]}
        case wire.SubagentFinishedEvent(result=result, error=error):
            update = {
                "result": None if result is None else result[:limit],
                "error": None if error is None else error[:limit],
            }
        case wire.ApprovalRequestedEvent(command=command, description=description, diff=diff):
            update = {
                "command": command[:limit],
                "description": description[:limit],
                "diff": None if diff is None else diff[:limit],
            }
        case _:
            return params
    cut = event.model_copy(update={**update, "truncated": True})
    return params.model_copy(update={"event": cut})


def _shorten(value: JsonValue, limit: int) -> JsonValue:
    """`value` with every string in it, at any depth, cut to `limit` characters."""
    match value:
        case str():
            return value[:limit]
        case list():
            return [_shorten(item, limit) for item in value]
        case dict():
            return {key: _shorten(item, limit) for key, item in value.items()}
        case _:
            return value

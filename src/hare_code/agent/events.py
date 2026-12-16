"""Agent events: what happened during a turn, for whoever is watching.

The loop calls `events.emit(event)` and knows nothing else. Observers (the terminal, the
session file, in S2 one forwarder per TUI connection) subscribe to an EventBus, so adding
one never touches the loop.

    bus = EventBus()
    bus.subscribe(TerminalRenderer(sys.stdout))
    bus.subscribe(recorder)
    await run_turn(history, text, turn=turn, llm=llm, tools=tools, system=SYSTEM, events=bus)

Events are not the history. The history is what the model sees next; events say what
happened, when, and how long it took (tool.started, duration_ms, turn.cancelled). The
loop changes the history first and emits after, so an observer that gets llm.replied can
rely on the message already being in the history. tool.finished is the exception: see
ToolFinished.

These are internal events, free to change. hare_code.protocol.events is the wire format;
hare_code.core.wire translates one into the other. Session files keep them, though, and a
session is resumed from its file (docs/design/session-resume.md), so a change must still
read the files recorded before it.

Three events belong to no turn. session.started is the first record of every session and
holds what the session was built with; session.resumed is written each time it is resumed
from its file, with the settings it goes on with. memory.loaded follows either one when
the session found instruction or memory files: which, not what they said.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, Protocol, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from hare_code.agent.approval import Decision
from hare_code.agent.llm import StopReason, Usage
from hare_code.agent.messages import Message, ToolResultBlock, ToolUseBlock

log = logging.getLogger(__name__)


type LLMChoice = Literal["echo", "nim"]
# A copy of hare_code.config.ToolMode: agent/ does not read Config. A test keeps them equal.
type ToolMode = Literal["ask", "allow", "off"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class SessionSettings(_Model):
    """What a session is built from, enough to build it again (agent_setup).

    session_id: hare-core's id; `local-<pid>` for `hare chat --local`.
    model: the model the LLM uses, the configured one already filled in; None for echo.
    task_list: the name of the session's task directory; None when it has no task list.
    The system prompt is not kept: it is made again from these, by the code of the day.
    """

    session_id: str = Field(min_length=1)
    workspace: str = Field(min_length=1)
    llm: LLMChoice
    model: str | None
    bash: ToolMode
    write: ToolMode
    max_steps: PositiveInt
    task_list: str | None

    def settings(self) -> "SessionSettings":
        """Only the settings, without the event's type."""
        return SessionSettings.model_validate(
            {name: getattr(self, name) for name in SessionSettings.model_fields}
        )


class SessionStarted(SessionSettings):
    """The first record of a session: what it was built with."""

    type: Literal["session.started"] = "session.started"


class SessionResumed(SessionSettings):
    """The session was resumed from its file; it goes on with these settings."""

    type: Literal["session.resumed"] = "session.resumed"


class MemorySource(_Model):
    """One file a session found as it started (agent/memory.py's Source, without its text).

    path: the home directory written as ~. size and sha256: of the whole file, so the
    version read can be found again; 0 and None when it could not be read (`error` says
    why). truncated: only its first part went into the system prompt.
    """

    layer: Literal["global", "project"]
    kind: Literal["instructions", "memory"]
    path: str = Field(min_length=1)
    size: NonNegativeInt
    sha256: str | None
    truncated: bool
    error: str | None


class MemoryLoaded(_Model):
    """Right after session.started or session.resumed: the files the system prompt was made
    with (docs/design/memory.md 6). Not written when none was found."""

    type: Literal["memory.loaded"] = "memory.loaded"
    sources: tuple[MemorySource, ...] = Field(min_length=1)


class _Event(_Model):
    turn: PositiveInt  # 1 for the first turn of a session


class TurnStarted(_Event):
    """The user's text is in the history."""

    type: Literal["turn.started"] = "turn.started"
    text: str


class LLMRequested(_Event):
    """About to call the LLM; `step` counts calls within the turn, from 1."""

    type: Literal["llm.requested"] = "llm.requested"
    step: PositiveInt


class LLMReplied(_Event):
    """The reply is in the history. usage is None for an LLM that does not count tokens,
    and in session files recorded before it existed."""

    type: Literal["llm.replied"] = "llm.replied"
    step: PositiveInt
    message: Message
    stop_reason: StopReason
    usage: Usage | None = None


class ToolStarted(_Event):
    type: Literal["tool.started"] = "tool.started"
    call: ToolUseBlock


class ApprovalRequested(_Event):
    """A tool that needs approval (Tool.needs_approval, from its effect) waits for a person.

    Comes after the call's tool.started; approval.resolved follows, unless the turn is
    cancelled while it waits. `command` is the whole of what is approved, never cut;
    `diff` the change a write makes (write_file), shown under it.
    """

    type: Literal["approval.requested"] = "approval.requested"
    call_id: str
    tool: str
    command: str
    description: str
    warnings: tuple[str, ...] = ()
    diff: str | None = None


class ApprovalResolved(_Event):
    """The answer to the approval.requested with the same call_id (agent/approval.py)."""

    type: Literal["approval.resolved"] = "approval.resolved"
    call_id: str
    decision: Decision
    by: str
    reason: str | None = None


class ToolFinished(_Event):
    """Pairs with the ToolStarted whose call.id is result.tool_use_id. Every started tool
    finishes, even when cancelled midway; tools that never started emit neither.

    Emitted as soon as the tool returns, so the display does not wait for the slowest
    tool of the step. The result is not in the history yet: all of a step's results join
    it together, as one user message, after the step's last tool.finished.
    """

    type: Literal["tool.finished"] = "tool.finished"
    name: str
    result: ToolResultBlock
    duration_ms: NonNegativeInt


class HistoryCleared(_Event):
    """Before an LLM call, old tool results were cleared to make room in the context
    (agent/compact.py, docs/design/compaction.md 4). The history changed first.

    Only the ids are kept: resume clears them again with compact.clear_results, which
    works out the same note from the history's tool_use and tool_result.
    """

    type: Literal["history.cleared"] = "history.cleared"
    turn: PositiveInt | None  # type: ignore[assignment]  # None: asked for, between turns
    call_ids: tuple[str, ...] = Field(min_length=1)
    chars_saved: NonNegativeInt


class HistoryCompacted(_Event):
    """Before an LLM call, the turns before kept_from were summarized to make room in the
    context (docs/design/compaction.md 5); the history changed first.

    The summary replaced them: resume puts it in again with compact.compacted, at
    kept_from, the index of the first kept message in the history as it was. With no
    summary, `error` says why and the history is as it was: the summary call failed, its
    summary came out no smaller, or (error starting compact.SKIPPED) the turns before
    kept_from were too little to be worth one, and none was asked for.
    tokens_before and tokens_after are estimates (compact.estimate). usage is what the
    summary call cost, also in the turn's total.

    turn is None, here and on history.cleared, for a compaction the user asked for between
    turns (session.compact). Stopped by the user, it ends with error compact.CANCELLED.
    """

    type: Literal["history.compacted"] = "history.compacted"
    turn: PositiveInt | None  # type: ignore[assignment]  # None: asked for, between turns
    summary: str | None
    error: str | None = None
    kept_from: PositiveInt
    turns_summarized: PositiveInt
    tokens_before: NonNegativeInt
    tokens_after: NonNegativeInt | None = None
    usage: Usage | None = None
    focus: str | None = None  # what the user asked the summary to keep

    @model_validator(mode="after")
    def _summary_or_error(self) -> Self:
        if (self.summary is None) == (self.error is None):
            raise ValueError("history.compacted has a summary or an error, not both")
        if (self.summary is None) != (self.tokens_after is None):
            raise ValueError("tokens_after comes with a summary, and only with one")
        return self


class TurnFinished(_Event):
    """The LLM gave a final answer (the last llm.replied) after `steps` calls.

    usage, here and on turn.failed and turn.cancelled, is the sum of the turn's
    llm.replied usages and history.compacted's (llm.total_usage): None when the LLM does
    not count tokens. A call cut short by an error or a cancel never replied, so whatever
    it cost is not in it.
    """

    type: Literal["turn.finished"] = "turn.finished"
    steps: PositiveInt
    usage: Usage | None = None


class TurnFailed(_Event):
    """The step limit or an error ended the turn; run_turn raises right after."""

    type: Literal["turn.failed"] = "turn.failed"
    error: str
    usage: Usage | None = None  # the calls that replied before the failure


class TurnCancelled(_Event):
    type: Literal["turn.cancelled"] = "turn.cancelled"
    usage: Usage | None = None  # the calls that replied before the cancel


type SessionEvent = SessionStarted | SessionResumed

type AgentEvent = Annotated[
    SessionStarted
    | SessionResumed
    | MemoryLoaded
    | TurnStarted
    | LLMRequested
    | LLMReplied
    | ToolStarted
    | ApprovalRequested
    | ApprovalResolved
    | ToolFinished
    | HistoryCleared
    | HistoryCompacted
    | TurnFinished
    | TurnFailed
    | TurnCancelled,
    Field(discriminator="type"),
]


class Record(BaseModel):
    """An event as observers get it: numbered and timestamped by the bus."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    seq: PositiveInt  # 1, 2, 3, ... per bus; a gap means something was lost
    at: AwareDatetime
    event: AgentEvent


class EventSink(Protocol):
    """What the loop emits to.

    emit is synchronous on purpose: the loop never waits for an observer, and it can emit
    from `except CancelledError`, where awaiting would be cut short. It must not raise.
    """

    def emit(self, event: AgentEvent) -> None: ...


type Handler = Callable[[Record], None]
"""Must be quick and must not block. One that is slow (a network client) puts the record
on its own queue and does the slow part in its own task."""


def _now() -> datetime:
    return datetime.now().astimezone()


class EventBus:
    """Fans each event out to every subscriber, in the order they subscribed.

    A subscriber that raises is logged and skipped: a broken display must never break
    the agent.
    """

    def __init__(self, clock: Callable[[], datetime] = _now, *, last_seq: int = 0) -> None:
        """last_seq: the seq to go on from, for a session resumed from its file."""
        # Checked here, not in emit: a naive time would make every emit raise.
        if clock().tzinfo is None:
            raise ValueError("clock must return timezone-aware datetimes")
        if last_seq < 0:
            raise ValueError("last_seq must not be negative")
        self._clock = clock
        # Keyed by subscription, not by handler: the same handler may subscribe twice.
        self._handlers: dict[object, Handler] = {}
        self._seq = last_seq

    @property
    def last_seq(self) -> int:
        """seq of the last event emitted; 0 before the first."""
        return self._seq

    def subscribe(self, handler: Handler) -> Callable[[], None]:
        """Returns a function that unsubscribes; calling it twice is harmless."""
        key = object()
        self._handlers[key] = handler

        def unsubscribe() -> None:
            self._handlers.pop(key, None)

        return unsubscribe

    def unsubscribe_all(self) -> None:
        """End every subscription. An unsubscribe function its owner still holds refers to
        this bus, so without this it would keep every subscriber in memory too."""
        self._handlers.clear()

    def emit(self, event: AgentEvent) -> None:
        self._seq += 1
        record = Record(seq=self._seq, at=self._clock(), event=event)
        for handler in tuple(self._handlers.values()):  # a copy: handlers may unsubscribe meanwhile
            try:
                handler(record)
            except Exception:
                log.exception("event handler failed", extra={"event": event.type, "seq": self._seq})


class _NullSink:
    def emit(self, event: AgentEvent) -> None:
        pass


NULL_SINK: EventSink = _NullSink()
"""The default: emit and forget, for callers that watch nothing."""


class RecordingSink:
    """Keeps every event in a list, for tests."""

    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)

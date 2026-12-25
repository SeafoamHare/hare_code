"""Agent events: what happened during a turn, for whoever is watching.

The loop calls `events.emit(event)` and knows nothing else. Observers (the terminal, the
session file, one forwarder per hare-core connection) subscribe to an EventBus, so adding
one never touches the loop.

    bus = EventBus()
    bus.subscribe(lambda record: renderer(wire_event(record.event)))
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

Six events belong to no turn. session.started is the first record of every session and
holds what the session was built with; session.resumed is written each time it is resumed
from its file, with the settings it goes on with. memory.loaded follows either one when
the session found instruction or memory files: which, not what they said. skills.loaded
follows that when it found skills (docs/design/skills.md 8), and mcp.loaded when MCP
servers are set up (docs/design/mcp.md 9.1). sandbox.changed comes at any time, in a tool
call too: the session's sandbox started or ended.

Every other event belongs to an agent, named by its `agent`: None for the session's own
agent (the root), a path such as "1" or "1.2" for a subagent and the subagents it starts
(docs/design/subagents.md 7). A subagent's events go to the same bus as the root's, put
there by a TaggedSink, so the session file has the whole work in order; only the root's
events are its history (is_root). subagent.started and subagent.finished are events of
the agent that started the subagent, about it.
"""

import logging
import re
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
from hare_code.agent.subagents.roles import RoleName

log = logging.getLogger(__name__)

AGENT_PATH = r"^[1-9][0-9]*(\.[1-9][0-9]*)*$"
"""A subagent's path: its number among those its parent started, after its parent's path."""


def parent_path(path: str) -> str | None:
    """The path of the agent that started the subagent at `path`; None for the root.

    >>> parent_path("1.2"), parent_path("1")
    ('1', None)
    """
    parent, _, _ = path.rpartition(".")
    return parent or None


type LLMChoice = Literal["echo", "nim"]
# A copy of hare_code.config.ToolMode: agent/ does not read Config. A test keeps them equal.
type ToolMode = Literal["ask", "allow", "off"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class ClonedRepo(_Model):
    """Where a session's workspace was cloned from; commit is what was checked out."""

    url: str = Field(min_length=1)
    ref: str | None
    commit: str = Field(min_length=1)


class SessionSettings(_Model):
    """What a session is built from, enough to build it again (agent_setup).

    session_id: hare-core's id; `local-<pid>` for `hare chat --local`.
    model: the model the LLM uses, the configured one already filled in; None for echo.
    task_list: the name of the session's task directory; None when it has no task list.
    subagents: it has the agent and agent_result tools. A file from before they existed
    has no such field: its session had none, and goes on without them.
    repo: the repo hare-core cloned into the workspace; None when the client named the
    workspace (and in every file from before repos).
    owner: whose session it is (docs/adr/0014-sessions-have-an-owner.md); None when it was
    created over a local connection, which shows no token (and in every file from before).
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
    subagents: bool = False
    repo: ClonedRepo | None = None
    owner: str | None = None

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


class SkillSource(_Model):
    """One skill a session found as it started (agent/skills.py's Found, without its text).

    name: the folder's name. path: the SKILL.md, the home directory written as ~. status:
    listed (offered to the model and the user), overridden (a project skill has the same
    name), denied (a skill(name) rule) or error (`error` says why). size and sha256: of
    the whole file, so the version read can be found again; 0 and None when it could not
    be read.
    """

    layer: Literal["global", "project"]
    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    status: Literal["listed", "overridden", "denied", "error"]
    size: NonNegativeInt
    sha256: str | None
    error: str | None


class SkillsLoaded(_Model):
    """After memory.loaded (or the opening): the skills the session found, whether or not
    they could be used (docs/design/skills.md 8). Not written when it found none."""

    type: Literal["skills.loaded"] = "skills.loaded"
    sources: tuple[SkillSource, ...] = Field(min_length=1)


class McpServer(_Model):
    """One MCP server, as the session that wrote mcp.loaded got it (docs/design/mcp.md 9.1).

    name: its name in mcp.toml. server: what it calls itself ("github-mcp 1.2.0"). tools:
    the hare names of the tools the session got. skipped: "<the server's name for the
    tool>: <why>", for those it did not. error: why it is not running, when status is
    error. Neither its command, its args nor its env: any of them may hold a secret.
    """

    name: str = Field(min_length=1)
    status: Literal["ready", "error"]
    protocol_version: str | None
    server: str | None
    tools: tuple[str, ...]
    skipped: tuple[str, ...]
    error: str | None


class McpLoaded(_Model):
    """After skills.loaded (or memory.loaded, or the opening): every MCP server set up, and
    the tools the session got from each. Not written when none is set up."""

    type: Literal["mcp.loaded"] = "mcp.loaded"
    servers: tuple[McpServer, ...] = Field(min_length=1)


type SandboxState = Literal["starting", "ready", "failed", "stopped"]


class SandboxChanged(_Model):
    """The session's sandbox (docs/adr/0013-run-commands-in-a-sandbox-pod.md): its Pod is
    starting, takes calls, could not be started, or is gone. The next call that needs one
    starts another. Not written as the session closes.

    detail: why, for failed and stopped.
    """

    type: Literal["sandbox.changed"] = "sandbox.changed"
    state: SandboxState
    detail: str | None = None


class _Event(_Model):
    turn: PositiveInt  # 1 for the first turn of a session, or of a subagent
    agent: str | None = Field(default=None, pattern=AGENT_PATH)  # None: the root


class TurnStarted(_Event):
    """The user's text is in the history.

    text: what the model was sent, which resuming a session uses to rebuild the history.
    When the user asked for a skill (docs/design/skills.md 6.2) it is the skill's
    instructions and the user's words, and `skill` names the skill and `typed` is what the
    user typed after its name (None: nothing), for showing the turn as `/skill typed`.
    """

    type: Literal["turn.started"] = "turn.started"
    text: str
    skill: str | None = None
    typed: str | None = None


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
    `diff` the change a write makes (write_file, edit_file), shown under it.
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


type SubagentOutcome = Literal["finished", "failed", "cancelled", "lost"]


class _SubagentEvent(_Event):
    """An event about the subagent `id`, of the agent that started it: `turn` and `agent`
    are that agent's, so id is always one of agent's own subagents."""

    id: str = Field(pattern=AGENT_PATH)

    @model_validator(mode="after")
    def _started_by_agent(self) -> Self:
        if parent_path(self.id) != self.agent:
            raise ValueError(f"subagent {self.id} was not started by agent {self.agent}")
        return self


class SubagentStarted(_SubagentEvent):
    """The agent's call call_id started a subagent: a new turn with an empty history, whose
    events carry agent=id. `tools` are what it was given, its role's tools that its parent
    has; `prompt` is all it was told."""

    type: Literal["subagent.started"] = "subagent.started"
    call_id: str = Field(min_length=1)
    role: RoleName
    description: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    background: bool
    tools: tuple[str, ...]


class SubagentFinished(_SubagentEvent):
    """The subagent `id` ended; every subagent.started has one, even when the session
    file was cut off by a crash (outcome lost, added when the session is resumed).

    finished: `result` is its last text, what the agent that started it got back.
    failed: `error` says why (the step limit, a repeated failure, the LLM).
    cancelled: the agent that started it was cancelled or ended first.
    lost: hare-core stopped while it ran; `error` says so.
    steps: the LLM calls it made. usage: what they cost, not counting its own subagents,
    which have a subagent.finished of their own; not in any turn's usage either.
    """

    type: Literal["subagent.finished"] = "subagent.finished"
    outcome: SubagentOutcome
    result: str | None = None
    error: str | None = None
    steps: NonNegativeInt
    usage: Usage | None = None

    @model_validator(mode="after")
    def _result_or_error(self) -> Self:
        has = (self.result is not None, self.error is not None)
        wanted = {
            "finished": (True, False),
            "failed": (False, True),
            "lost": (False, True),
            "cancelled": (False, False),
        }[self.outcome]
        if has != wanted:
            raise ValueError(
                f"a {self.outcome} subagent has "
                + {
                    (True, False): "a result and no error",
                    (False, True): "an error and no result",
                    (False, False): "neither a result nor an error",
                }[wanted]
            )
        return self


type SessionEvent = SessionStarted | SessionResumed

type AgentEvent = Annotated[
    SessionStarted
    | SessionResumed
    | MemoryLoaded
    | SkillsLoaded
    | McpLoaded
    | SandboxChanged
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
    | TurnCancelled
    | SubagentStarted
    | SubagentFinished,
    Field(discriminator="type"),
]


def agent_of(event: AgentEvent) -> str | None:
    """The subagent `event` is of, by its path; None for the root agent's, and for those
    of no agent at all (session.started, memory.loaded, skills.loaded, mcp.loaded,
    sandbox.changed)."""
    return event.agent if isinstance(event, _Event) else None


def is_root(event: AgentEvent) -> bool:
    """Whether `event` is the session's own: of the root agent, or of no agent at all.
    Only these make up the session's history."""
    return agent_of(event) is None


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


class TaggedSink:
    """What a subagent emits to: every event of its own goes on to `parent` with
    agent=path, so run_turn needs no idea which agent it runs.

        sink = TaggedSink(bus, "1")
        await run_turn([], prompt, turn=1, llm=llm, tools=tools, system=system, events=sink)

    An event that already names an agent passes as it is: it comes from a subagent of this
    one, whose own TaggedSink emits to this. Events of no agent (session.started) pass too.

    It also keeps what run_turn does not return, for subagent.finished, from the subagent's
    own events only:

    steps: its llm.replied so far.
    last_stop_reason: of its last llm.replied; None before the first. A final answer cut
    off by max_tokens is still returned.
    usage: what its turn.finished, turn.failed or turn.cancelled said it cost; None
    before one, or when the LLM does not count tokens.
    """

    def __init__(self, parent: EventSink, path: str) -> None:
        if not re.fullmatch(AGENT_PATH, path):
            raise ValueError(f"not a subagent's path: {path!r}")
        self._parent = parent
        self.path = path
        self.steps = 0
        self.last_stop_reason: StopReason | None = None
        self.usage: Usage | None = None

    def emit(self, event: AgentEvent) -> None:
        if isinstance(event, _Event) and event.agent is None:
            if isinstance(event, LLMReplied):
                self.steps += 1
                self.last_stop_reason = event.stop_reason
            elif isinstance(event, TurnFinished | TurnFailed | TurnCancelled):
                self.usage = event.usage
            event = event.model_copy(update={"agent": self.path})
        self._parent.emit(event)

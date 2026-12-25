"""Events hare-core pushes to clients without being asked, and how they travel.

Every event goes out as a JSON-RPC notification (no `id`, so nothing answers it):

    {"jsonrpc":"2.0","method":"event","params":{"session_id":"s-1","seq":7,"at":"...","event":{...}}}

`Event` is discriminated by `type`, and comes from one of two streams:

- A session's stream (session.subscribe): session.started, session.resumed, and the turn
  events. Their types and order mirror
  the agent's own events (hare_code.agent.events) one to one; core translates each into
  its wire form here. The wire form leaves out what a display does not need and could
  not carry: a reply is flattened to text and tool calls, and a tool result is cut to a
  preview, its full content staying in the session file. Any other event too long for
  one line is cut to fit, and says so with `truncated`.
- hare-core's overview stream (core.subscribe): session.created, session.updated and
  session.closed, each a summary of one session's state, never the content of a turn.

docs/design/s2-protocol.md explains both.

A client reads every line with parse_server_line and gets a response (matched to its
call by `id`) or an event:

    match parse_server_line(line):
        case EventNotification(params=params): show(params.event)
        case response: deliver(response)

"""

from typing import Annotated, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PositiveInt,
    TypeAdapter,
    model_validator,
)

from hare_code.protocol.common import AGENT_PATH as AGENT_PATH
from hare_code.protocol.common import Decision, SessionId, SessionSummary, ToolMode
from hare_code.protocol.common import TokenUsage as TokenUsage
from hare_code.protocol.envelope import JsonRpcError, JsonRpcSuccess

EVENT_METHOD: Final = "event"

# The most of a tool's result that tool.finished carries. A read_file result alone can
# reach 2000 lines of 2000 characters, far past any sensible line on the wire.
PREVIEW_MAX_CHARS: Final = 4096

# A copy of hare_code.agent.llm.StopReason: protocol depends on nothing else in hare_code.
# A unit test fails when they drift apart. TokenUsage, in common.py, is the other copy.
type StopReason = Literal["end_turn", "tool_use", "max_tokens"]

# Copies of hare_code.agent.subagents.RoleName and hare_code.agent.events.SubagentOutcome,
# kept equal by unit tests like StopReason.
type RoleName = Literal["planner", "executor", "reviewer"]
type SubagentOutcome = Literal["finished", "failed", "cancelled", "lost"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class ToolCall(_Model):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: dict[str, JsonValue]


class ClonedRepo(_Model):
    """Where hare-core cloned a session's workspace from (session.create's repo).

    A copy of hare_code.agent.events.ClonedRepo; a unit test fails when they drift apart.
    """

    url: str = Field(min_length=1)
    ref: str | None = Field(description="As asked for; null: the remote's default branch")
    commit: str = Field(
        min_length=1,
        description="The commit checked out; `git diff <commit>` in the workspace shows "
        "what changed since",
    )


class _SessionSettings(_Model):
    workspace: str = Field(min_length=1)
    llm: Literal["echo", "nim"]
    model: str | None = Field(description="The model the LLM uses; null for echo")
    bash: ToolMode
    write: ToolMode
    max_steps: PositiveInt
    task_list: str | None = Field(
        description="The session's task directory, under hare-core's task_dir; null for none"
    )
    subagents: bool = Field(
        description="It may hand work to subagents (the agent and agent_result tools)"
    )
    repo: ClonedRepo | None = Field(
        description="Where hare-core cloned the workspace from; null when the client named "
        "the workspace"
    )
    owner: str | None = Field(
        description="Whose session it is: the name of the token it was created with; null "
        "when it was created over TCP"
    )


class SessionStartedEvent(_SessionSettings):
    """The first event of every session: what it was built with."""

    type: Literal["session.started"] = "session.started"


class SessionResumedEvent(_SessionSettings):
    """The session was resumed from its session file and goes on with these settings.

    Every event before it happened before the session was last closed."""

    type: Literal["session.resumed"] = "session.resumed"


class MemoryFile(_Model):
    """An instruction or memory file the session found as it started."""

    layer: Literal["global", "project"] = Field(
        description="global: the user's own, for every project; project: this workspace's"
    )
    kind: Literal["instructions", "memory"] = Field(
        description="instructions: written by people (HARE.md); memory: a MEMORY.md index "
        "the model keeps"
    )
    path: str = Field(min_length=1, description="Where it is; the home directory as ~")
    size: NonNegativeInt = Field(description="Bytes in the whole file; 0 when not read")
    sha256: str | None = Field(description="Of the whole file; null when not read")
    truncated: bool = Field(description="Only its first part went into the system prompt")
    error: str | None = Field(description="Why it was not read; null when it was")


class MemoryLoadedEvent(_Model):
    """Right after session.started or session.resumed, when the session found any
    instruction or memory file: which files its system prompt was made with. What they
    say is not sent."""

    type: Literal["memory.loaded"] = "memory.loaded"
    sources: tuple[MemoryFile, ...] = Field(min_length=1)


class SkillFile(_Model):
    """A skill a session found as it started: a folder with a SKILL.md."""

    layer: Literal["global", "project"] = Field(
        description="global: the user's own, for every project; project: this workspace's"
    )
    name: str = Field(min_length=1, description="The skill's name, which is its folder's")
    path: str = Field(min_length=1, description="Its SKILL.md; the home directory as ~")
    status: Literal["listed", "overridden", "denied", "error"] = Field(
        description="listed: the model and the user can use it; overridden: a project skill "
        "of the same name is used instead; denied: a rule refuses it; error: it is not "
        "well formed or cannot be read"
    )
    size: NonNegativeInt = Field(description="Bytes in the whole file; 0 when not read")
    sha256: str | None = Field(description="Of the whole file; null when not read")
    error: str | None = Field(description="Why it cannot be used; null unless status is error")


class SkillsLoadedEvent(_Model):
    """After memory.loaded, when the session found any skill: which, and whether each can
    be used. What they say is not sent. The skills with status listed are the names a
    user may ask for with turn.start's `skill`."""

    type: Literal["skills.loaded"] = "skills.loaded"
    sources: tuple[SkillFile, ...] = Field(min_length=1)


class McpServerInfo(_Model):
    """An MCP server set up for hare (docs/design/mcp.md 9.1): never its command, args or
    env, any of which may hold a secret."""

    name: str = Field(min_length=1, description="Its name in the MCP config")
    status: Literal["ready", "error"] = Field(
        description="ready: it started and listed its tools; error: it is not running"
    )
    protocol_version: str | None = Field(
        description="The MCP version it speaks; null unless status is ready"
    )
    server: str | None = Field(
        description='What it calls itself, such as "github-mcp 1.2.0"; null when it does not say'
    )
    tools: tuple[str, ...] = Field(
        description="The tools the session got from it, by the session's names for them: "
        "mcp__<server>__<tool>"
    )
    skipped: tuple[str, ...] = Field(
        description='The tools the session did not get, as "<the server\'s name>: <why>": '
        "turned off in the MCP config, denied by a rule, or a name or schema hare cannot use"
    )
    error: str | None = Field(description="Why it is not running; null unless status is error")


class McpLoadedEvent(_Model):
    """After skills.loaded, when any MCP server is set up: each, and the tools the session
    got from it. The session keeps those tools until it ends, even if a server lists others."""

    type: Literal["mcp.loaded"] = "mcp.loaded"
    servers: tuple[McpServerInfo, ...] = Field(min_length=1)


class SandboxChangedEvent(_Model):
    """The session's commands and file tools run in a sandbox of its own, a Pod that is
    started when it is first needed; only a hare-core with HARE_SANDBOX=k8s sends this. It
    comes at any time: within a tool call, before a turn that starts with a project's skill,
    or between turns, once the sandbox was idle for long. Not sent as the session closes."""

    type: Literal["sandbox.changed"] = "sandbox.changed"
    state: Literal["starting", "ready", "failed", "stopped"] = Field(
        description="starting: a call waits for it; ready: it takes calls; failed: it could "
        "not be started; stopped: it is gone, and the next call that needs one starts "
        "another. Only the workspace outlives a sandbox"
    )
    detail: str | None = Field(default=None, description="Why; null for starting and ready")


class _TurnEvent(_Model):
    turn: PositiveInt = Field(description="1 for the first turn of a session, or of a subagent")
    agent: str | None = Field(
        default=None,
        pattern=AGENT_PATH,
        description="null: the session's own agent; else the subagent whose event it is, by "
        'its path ("1", "1.2"), as subagent.started named it',
    )


class _CuttableEvent(_TurnEvent):
    """Carries text of any length: what the user typed, or what the LLM wrote."""

    truncated: bool = Field(
        default=False,
        description="true: the event was too long for one line (MAX_LINE_BYTES), so its "
        "long strings keep only their start, or a tool call's input is left empty. "
        "The session file has it whole",
    )


class TurnStartedEvent(_CuttableEvent):
    """The user's text is in the history."""

    type: Literal["turn.started"] = "turn.started"
    text: str = Field(
        description="What the user typed. For a turn that asked for a skill: the words after "
        "the skill's name, not the skill's instructions, which the model was sent as well"
    )
    skill: str | None = Field(
        default=None,
        description="The skill the user asked for with turn.start's `skill`; null: none",
    )


class LLMRequestedEvent(_TurnEvent):
    """About to call the LLM; `step` counts calls within the turn, from 1."""

    type: Literal["llm.requested"] = "llm.requested"
    step: PositiveInt


class LLMRepliedEvent(_CuttableEvent):
    """The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls."""

    type: Literal["llm.replied"] = "llm.replied"
    step: PositiveInt
    stop_reason: StopReason
    text: str
    tool_uses: tuple[ToolCall, ...] = ()
    usage: TokenUsage | None = None


class ToolStartedEvent(_CuttableEvent):
    type: Literal["tool.started"] = "tool.started"
    call: ToolCall


class ApprovalRequestedEvent(_CuttableEvent):
    """A tool call waits for someone to approve it: answer with tool.approve.

    Follows the call's tool.started. `command` is what is approved, whole: show all of it
    (bash: the command; write_file: `write <path>`; edit_file: `edit <path>`). `warnings`
    are for the person, such as a command that may leave processes running, or a write that
    replaces a file.
    """

    type: Literal["approval.requested"] = "approval.requested"
    call_id: str = Field(min_length=1, description="As in tool.approve")
    tool: str = Field(min_length=1)
    command: str
    description: str = Field(description="What it does and why, in the model's words")
    warnings: tuple[str, ...] = ()
    diff: str | None = Field(
        default=None,
        description="write_file and edit_file: the change as a unified diff (3 lines of "
        "context), to show whole under the command. null for a tool that changes no file",
    )


class ApprovalResolvedEvent(_TurnEvent):
    """How the approval.requested with this call_id was answered.

    by: a connection ("c3"), "terminal", "timeout" (nobody answered in time), "mode" (the
    session runs bash without asking), "session" (allowed earlier for the session), "rule"
    (an allow rule of the user's; reason names it), "error".
    """

    type: Literal["approval.resolved"] = "approval.resolved"
    call_id: str = Field(min_length=1)
    decision: Decision
    by: str
    reason: str | None = Field(
        default=None,
        description="For deny: what the model was told. For an allow by rule: the rule",
    )


type CallKey = tuple[str | None, str]
"""A call waiting for approval, as (agent, call_id): a subagent's call ids may repeat its
parent's, so a client keys what it waits for, and answers tool.approve, by both."""


def call_key(event: "ApprovalRequestedEvent | ApprovalResolvedEvent") -> CallKey:
    return (event.agent, event.call_id)


class ToolFinishedEvent(_TurnEvent):
    """Pairs with the tool.started whose call.id is tool_use_id.

    `preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;
    `truncated` says whether that is all of it.
    """

    type: Literal["tool.finished"] = "tool.finished"
    tool_use_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    is_error: bool
    preview: str = Field(max_length=PREVIEW_MAX_CHARS)
    content_chars: NonNegativeInt = Field(description="Length of the whole result")
    truncated: bool
    duration_ms: NonNegativeInt

    @model_validator(mode="after")
    def _preview_fits_content(self) -> Self:
        if len(self.preview) > self.content_chars:
            raise ValueError("preview is longer than the content")
        if self.truncated != (len(self.preview) < self.content_chars):
            raise ValueError("truncated must be true exactly when the preview is shorter")
        return self


class HistoryClearedEvent(_TurnEvent):
    """Before the next LLM call, old tool results were cleared from what the model sees,
    to make room in its context. The session file keeps them whole."""

    type: Literal["history.cleared"] = "history.cleared"
    turn: PositiveInt | None = Field(  # type: ignore[assignment]
        description="null: asked for with session.compact, between turns"
    )
    results: PositiveInt = Field(description="How many tool results were cleared")
    chars_saved: NonNegativeInt


class HistoryCompactedEvent(_CuttableEvent):
    """Before the next LLM call, the earlier turns were summarized, to make room in the
    model's context; or the summary failed, and `error` says why. An `error` starting
    "skipped: " is a summary not asked for: too little to summarize, said once a session.
    The summary itself is not sent: it is in the session file. Token counts are estimates."""

    type: Literal["history.compacted"] = "history.compacted"
    turn: PositiveInt | None = Field(  # type: ignore[assignment]
        description="null: asked for with session.compact, between turns"
    )
    summary_chars: NonNegativeInt | None = Field(
        description="Length of the summary; null when it failed"
    )
    error: str | None = None
    turns_summarized: PositiveInt
    tokens_before: NonNegativeInt
    tokens_after: NonNegativeInt | None = Field(default=None, description="null when it failed")
    usage: TokenUsage | None = Field(default=None, description="What the summary call cost")
    focus: str | None = Field(default=None, description="What the user asked it to keep")


class TurnFinishedEvent(_TurnEvent):
    """The LLM gave its final answer after `steps` calls. usage sums the turn's replies."""

    type: Literal["turn.finished"] = "turn.finished"
    steps: PositiveInt
    usage: TokenUsage | None = None


class TurnFailedEvent(_CuttableEvent):
    """The step limit or an error ended the turn."""

    type: Literal["turn.failed"] = "turn.failed"
    error: str
    usage: TokenUsage | None = None


class TurnCancelledEvent(_TurnEvent):
    type: Literal["turn.cancelled"] = "turn.cancelled"
    usage: TokenUsage | None = None


class SubagentStartedEvent(_CuttableEvent):
    """The agent's call call_id started subagent `id`, a new agent that sees only `prompt`.
    Its own events follow with agent=id, from turn 1. turn and agent are the starting
    agent's."""

    type: Literal["subagent.started"] = "subagent.started"
    id: str = Field(pattern=AGENT_PATH)
    call_id: str = Field(min_length=1)
    role: RoleName
    description: str
    prompt: str
    background: bool
    tools: tuple[str, ...] = Field(description="The tools it was given")


class SubagentFinishedEvent(_CuttableEvent):
    """Subagent `id` ended. finished: `result` is what the agent that started it got back;
    failed and lost (hare-core stopped while it ran): `error` says why. usage is its own,
    in no turn's usage."""

    type: Literal["subagent.finished"] = "subagent.finished"
    id: str = Field(pattern=AGENT_PATH)
    outcome: SubagentOutcome
    result: str | None = None
    error: str | None = None
    steps: NonNegativeInt
    usage: TokenUsage | None = None


# ---- the overview stream (core.subscribe); params.session_id names the session ----


class SessionCreatedEvent(_Model):
    type: Literal["session.created"] = "session.created"
    summary: SessionSummary


class SessionUpdatedEvent(_Model):
    """A turn started (running, turns + 1) or ended (idle, last_outcome and usage updated).

    Sent as the turn's own turn.* event is, on another stream: a client on both must not
    rely on which of the two arrives first.
    """

    type: Literal["session.updated"] = "session.updated"
    summary: SessionSummary


class SessionClosedEvent(_Model):
    """session.close, or hare-core shutting down, ended the session."""

    type: Literal["session.closed"] = "session.closed"


type Event = Annotated[
    SessionStartedEvent
    | SessionResumedEvent
    | MemoryLoadedEvent
    | SkillsLoadedEvent
    | McpLoadedEvent
    | SandboxChangedEvent
    | TurnStartedEvent
    | LLMRequestedEvent
    | LLMRepliedEvent
    | ToolStartedEvent
    | ApprovalRequestedEvent
    | ApprovalResolvedEvent
    | ToolFinishedEvent
    | HistoryClearedEvent
    | HistoryCompactedEvent
    | TurnFinishedEvent
    | TurnFailedEvent
    | TurnCancelledEvent
    | SubagentStartedEvent
    | SubagentFinishedEvent
    | SessionCreatedEvent
    | SessionUpdatedEvent
    | SessionClosedEvent,
    Field(discriminator="type"),
]

event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


def parse_event(raw: str | bytes) -> Event:
    return event_adapter.validate_json(raw)


class EventParams(_Model):
    """`params` of an event notification."""

    session_id: SessionId = Field(
        description="The session the event belongs to, or for overview events, describes"
    )
    seq: PositiveInt = Field(
        description="This stream's counter: the session's, as in its session file, or "
        "hare-core's own for overview events. A gap means loss"
    )
    at: AwareDatetime
    event: Event

    @model_validator(mode="after")
    def _summary_is_of_this_session(self) -> Self:
        summary = getattr(self.event, "summary", None)
        if summary is not None and summary.session_id != self.session_id:
            raise ValueError("summary.session_id differs from session_id")
        return self


class EventNotification(_Model):
    """One event on the wire: a JSON-RPC notification from hare-core to a client."""

    jsonrpc: Literal["2.0"]
    method: Literal["event"] = EVENT_METHOD
    params: EventParams


type ServerLine = JsonRpcSuccess | JsonRpcError | EventNotification

_server_line_adapter: TypeAdapter[ServerLine] = TypeAdapter(ServerLine)


def parse_server_line(raw: str | bytes) -> ServerLine:
    """Whatever hare-core may send on a line: a response to a call, or an event."""
    return _server_line_adapter.validate_json(raw)

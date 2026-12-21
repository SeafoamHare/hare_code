"""Typed params and results for each JSON-RPC method.

envelope.py defines the outer shape shared by every message; this module defines
what goes inside `params` and `result` for each method.

    # client (rpc_client.RpcClient builds the envelope and checks the reply)
    pong = await client.call(PingCommand.METHOD, PingCommand(), PongResult)

    # agent (core.dispatch does this for every registered method)
    command = PingCommand.model_validate(request.params)  # ValidationError -> INVALID_PARAMS

Method names say what they act on: `core.*` hare-core itself, `session.*` the whole
conversation, `turn.*` only the round in progress (docs/design/s2-protocol.md, section 2).
"""

from typing import Annotated, ClassVar, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)

from hare_code.protocol.common import AGENT_PATH, Decision, SessionId, SessionSummary, ToolMode


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class _SessionCommand(_Payload):
    session_id: SessionId


class EmptyResult(_Payload):
    """A call that succeeded and has nothing to report."""


# ---- core ----


class PingCommand(_Payload):
    METHOD: ClassVar[str] = "core.ping"


class PongResult(_Payload):
    server_version: str
    uptime_ms: NonNegativeInt


class CoreSubscribeCommand(_Payload):
    """Send this connection the overview: session.created, session.updated, session.closed."""

    METHOD: ClassVar[str] = "core.subscribe"


class CoreSubscribedResult(_Payload):
    """Every session at the moment of subscribing; events carry each change from here on.

    There is no separate session.list: a session created between a list and a subscribe
    would be in neither.
    """

    last_seq: NonNegativeInt = Field(
        description="seq of hare-core's last overview event; 0 when none"
    )
    # list, not tuple: results are validated from decoded JSON, where strict mode
    # rejects a list for a tuple field.
    sessions: list[SessionSummary]

    @field_validator("sessions")
    @classmethod
    def _one_summary_per_session(cls, sessions: list[SessionSummary]) -> list[SessionSummary]:
        ids = [s.session_id for s in sessions]
        if len(set(ids)) != len(ids):
            raise ValueError("a session appears more than once")
        return sessions


class CoreUnsubscribeCommand(_Payload):
    """Stop the overview. Closing the connection does the same."""

    METHOD: ClassVar[str] = "core.unsubscribe"


# ---- session ----


class RepoSource(_Payload):
    """A public git repository for hare-core to clone (docs/adr/0009-workspace-from-git.md)."""

    url: str = Field(
        min_length=1,
        description="https:// only, with no user name, password, query or fragment",
    )
    ref: Annotated[str, Field(min_length=1)] | None = Field(
        default=None,
        description="A branch, tag or commit to check out; null: the remote's default branch",
    )


class SessionCreateCommand(_Payload):
    """Start a conversation: its history, LLM, tools and session file.

    The workspace is either a path on hare-core's machine (`workspace`), or a repo
    hare-core clones for this session alone (`repo`): exactly one of the two. With repo,
    hare-core answers once the clone is done, which may take up to its HARE_CLONE_TIMEOUT.

    Over WebSocket (docs/adr/0010-remote-connections-have-a-permission-cap.md): workspace
    is refused (INVALID_PARAMS, data.workspace), only repo; and bash and write get at most
    hare-core's HARE_REMOTE_BASH_MAX and HARE_REMOTE_WRITE_MAX (ask unless set). Asking for
    more is INVALID_PARAMS (data.bash or data.write); a null that would mean more (its
    HARE_BASH is allow) gets the cap, which session.started shows.

    There is no API key field on purpose: keys live only in hare-core's environment.
    """

    METHOD: ClassVar[str] = "session.create"

    workspace: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, description="Absolute path on hare-core's machine; the client's cwd"
    )
    repo: RepoSource | None = Field(
        default=None,
        description="Clone this into hare-core's HARE_CLONE_DIR and work there; "
        "null: use workspace",
    )
    llm: Literal["echo", "nim"] = "echo"
    model: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, description="null: hare-core's configured NIM model"
    )
    max_steps: PositiveInt | None = Field(
        default=None, description="null: hare-core's HARE_MAX_STEPS"
    )
    record: bool = Field(
        default=True, description="Write a session file to hare-core's session_dir"
    )
    bash: ToolMode | None = Field(
        default=None,
        description="ask: every command waits for tool.approve; allow: none waits; off: no "
        "bash tool. null: hare-core's HARE_BASH",
    )
    write: ToolMode | None = Field(
        default=None,
        description="The same for write_file: ask, allow, or off (no write_file tool). "
        "null: hare-core's HARE_WRITE",
    )

    @model_validator(mode="after")
    def _one_workspace(self) -> Self:
        if (self.workspace is None) == (self.repo is None):
            raise ValueError("give exactly one of workspace and repo")
        return self


class SessionResumeCommand(_Payload):
    """Go on with a closed session from its session file, in hare-core's session_dir.

    The session keeps its id, its workspace, its task list and its file, and the history
    the model saw (docs/design/session-resume.md). A cloned workspace is not cloned again:
    what the model changed there is still there.

    Over WebSocket, only a session whose workspace hare-core cloned is resumed (else
    INVALID_PARAMS), and bash and write are capped as in session.create: asking for more
    is refused, a recorded mode above the cap is lowered to it. Its other settings are the recorded
    ones: a null field keeps the recorded value, unlike in session.create, where null
    means hare-core's default. Approvals given with allow_session are asked again.
    """

    METHOD: ClassVar[str] = "session.resume"

    session_id: SessionId | None = Field(
        default=None,
        description="The session to resume; null: the newest one that is not open",
    )
    llm: Literal["echo", "nim"] | None = Field(default=None, description="null: as recorded")
    model: str | None = Field(
        default=None,
        description='null: as recorded (with the same llm); "": hare-core\'s configured model',
    )
    max_steps: PositiveInt | None = Field(default=None, description="null: as recorded")
    bash: ToolMode | None = Field(default=None, description="null: as recorded")
    write: ToolMode | None = Field(default=None, description="null: as recorded")


class SessionCreatedResult(_Payload):
    session_id: SessionId
    workspace: str = Field(description="The workspace as hare-core resolved it")
    llm_name: str = Field(description="For display, e.g. `NIM z-ai/glm-5.3-flash`")
    session_file: str | None = Field(description="null when not recording; feed to `hare replay`")
    opened_seq: PositiveInt = Field(
        description="seq of the session.started or session.resumed this call wrote. "
        "Subscribe with it as since_seq to see what follows it (memory.loaded), "
        "but none of what came before"
    )


class SessionSubscribeCommand(_SessionCommand):
    """Send this session's events to this connection.

    since_seq replays the events still in hare-core's buffer before the live ones:
    null replays none, 0 all of them, n those after seq n (after a reconnect, the last
    seq received).
    """

    METHOD: ClassVar[str] = "session.subscribe"

    since_seq: NonNegativeInt | None = Field(
        default=None, description="null: new events only; n: first replay those with seq > n"
    )


class SubscribedResult(_Payload):
    last_seq: NonNegativeInt = Field(description="seq of the last event so far; 0 when none")
    turn_running: bool
    replay_from: PositiveInt | None = Field(
        description="seq of the first replayed event; null: none replayed. "
        "Above since_seq + 1: older events left the buffer, only the session file has them"
    )

    @model_validator(mode="after")
    def _replay_is_in_the_past(self) -> Self:
        if self.replay_from is not None and self.replay_from > self.last_seq:
            raise ValueError("replay_from is after last_seq")
        return self


class SessionUnsubscribeCommand(_SessionCommand):
    """Stop sending this session's events here. Closing the connection does the same."""

    METHOD: ClassVar[str] = "session.unsubscribe"


class SessionCloseCommand(_SessionCommand):
    """Cancel any running turn, close the session file, forget the session."""

    METHOD: ClassVar[str] = "session.close"


class SessionCompactCommand(_SessionCommand):
    """Make room in the model's context now, between turns: clear old tool results and
    summarize every turn but the last (docs/design/compaction.md 6). Answered as soon as it
    has started; history.cleared and history.compacted, with no turn, say how it went.
    turn.cancel stops it."""

    METHOD: ClassVar[str] = "session.compact"

    focus: Annotated[str, Field(max_length=2000)] | None = Field(
        default=None, description="What the summary should keep in particular"
    )


class SessionCompactResult(_Payload):
    turns_summarized: PositiveInt = Field(description="How many turns the summary will replace")


# ---- turn ----


class TurnStartCommand(_SessionCommand):
    """Start a turn. Answered as soon as it is running; its progress arrives as events."""

    METHOD: ClassVar[str] = "turn.start"

    text: str = Field(
        description="Sent to the model as typed; must not be blank unless `skill` is given, "
        "and then it is the words after the skill's name, which may be none"
    )
    skill: str | None = Field(
        default=None,
        min_length=1,
        description="The user asks for this skill, one of those the session's skills.loaded "
        "lists with status listed: the model is sent the skill's instructions, then `text`. "
        "An error, and no turn, when the session has no such skill",
    )

    @model_validator(mode="after")
    def _not_blank(self) -> Self:
        if self.skill is None and not self.text.strip():
            raise ValueError("text is blank")
        return self


class TurnStartResult(_Payload):
    turn: PositiveInt = Field(description="Equals `turn` on the events of this turn")


class TurnCancelCommand(_SessionCommand):
    """Ask the running turn to stop. turn.cancelled says when it has. Stops a
    session.compact too: then history.compacted, with error "cancelled"."""

    METHOD: ClassVar[str] = "turn.cancel"


class TurnCancelResult(_Payload):
    cancelled: bool = Field(description="false: no turn, and no compaction, was running")


# ---- tool ----


class ToolApproveCommand(_SessionCommand):
    """Answer an approval.requested. The first answer counts; any later one is not accepted.

    Any client may answer, not only the one that started the turn: hare-core listens on this
    machine only, and a client that can reach it can already start turns.
    """

    METHOD: ClassVar[str] = "tool.approve"

    call_id: str = Field(min_length=1, description="As in approval.requested")
    agent: str | None = Field(
        default=None,
        pattern=AGENT_PATH,
        description="As in approval.requested: a subagent's call ids may repeat its "
        "parent's, so the call is the pair. null: the session's own agent",
    )
    decision: Decision
    reason: Annotated[str, Field(max_length=2000)] | None = Field(
        default=None,
        description="For deny: what the model is told, as given (`the user denied it: "
        "use uv`); null: `the user denied it`",
    )


class ToolApproveResult(_Payload):
    accepted: bool = Field(
        description="false: nothing waits for this agent's call_id any more (answered "
        "already, timed out, cancelled) or it never did"
    )


type Registry = dict[str, tuple[type[BaseModel], type[BaseModel]]]

# method -> (params model, result model) for every method hare-core serves.
# WIRE_PROTOCOL.md is generated from this, and a unit test fails if hare-core registers
# a method that is missing here.
METHODS: Final[Registry] = {
    PingCommand.METHOD: (PingCommand, PongResult),
    CoreSubscribeCommand.METHOD: (CoreSubscribeCommand, CoreSubscribedResult),
    CoreUnsubscribeCommand.METHOD: (CoreUnsubscribeCommand, EmptyResult),
    SessionCreateCommand.METHOD: (SessionCreateCommand, SessionCreatedResult),
    SessionResumeCommand.METHOD: (SessionResumeCommand, SessionCreatedResult),
    SessionSubscribeCommand.METHOD: (SessionSubscribeCommand, SubscribedResult),
    SessionUnsubscribeCommand.METHOD: (SessionUnsubscribeCommand, EmptyResult),
    SessionCloseCommand.METHOD: (SessionCloseCommand, EmptyResult),
    SessionCompactCommand.METHOD: (SessionCompactCommand, SessionCompactResult),
    TurnStartCommand.METHOD: (TurnStartCommand, TurnStartResult),
    TurnCancelCommand.METHOD: (TurnCancelCommand, TurnCancelResult),
    ToolApproveCommand.METHOD: (ToolApproveCommand, ToolApproveResult),
}

# Defined and documented, but hare-core does not serve them yet: calling one gets
# METHOD_NOT_FOUND. Move a method to METHODS in the change that registers its handler.
PLANNED_METHODS: Final[Registry] = {}

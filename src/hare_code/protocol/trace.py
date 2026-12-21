"""The trace's format, shared by hare-core, which writes it, and `hare trace`, which reads it.

One JSON line per TraceEntry in <trace_dir>/<time>-<pid>/trace.jsonl:

    {"n":11,"t_ms":5.1,"ts":"2026-12-12T10:15:02.123+08:00","record":{"kind":"rpc.request",...}}

`n` counts from 1 with no gaps: a reader that finds one knows records were lost. Every run
starts with trace.started and, when hare-core closes the trace, ends with trace.closed.
docs/design/trace.md says what each record is for; docs/design/trace-cli.md how a reader
accounts for every `n`.

Like the rest of protocol, this depends on nothing else in hare_code.
"""

from typing import Annotated, ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

TRACE_FILE_NAME = "trace.jsonl"
LLM_DIR_NAME = "llm"
# Raised when a record changes in a way an older reader would misread.
TRACE_FORMAT = 1

type Direction = Literal["in", "out"]
type Stream = Literal["session", "overview"]


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TraceStarted(_Record):
    """Always the first record of a run."""

    kind: Literal["trace.started"] = "trace.started"
    pid: int
    version: str  # hare-core's
    format: int = TRACE_FORMAT


class TraceClosed(_Record):
    """The last record of a run whose hare-core closed the trace. Without it, the end of
    the run may be missing."""

    kind: Literal["trace.closed"] = "trace.closed"
    last_n: int  # the record before this one


class ConnOpened(_Record):
    kind: Literal["conn.opened"] = "conn.opened"
    conn: str
    peer: str  # the client's address: its port is the client's own end of the connection
    transport: Literal["tcp", "ws"] = "tcp"
    # Which token a WebSocket connection showed: the start of its hash, never the token
    # (docs/adr/0008-websocket-and-token-auth.md). None: TCP, or WebSocket without tokens.
    principal: str | None = None


class ConnClosed(_Record):
    kind: Literal["conn.closed"] = "conn.closed"
    conn: str


class RpcRequest(_Record):
    kind: Literal["rpc.request"] = "rpc.request"
    conn: str
    id: JsonValue  # whatever the client sent, even an id the dispatcher will refuse
    method: str
    params: JsonValue
    truncated: bool = False


class RpcNotification(_Record):
    kind: Literal["rpc.notification"] = "rpc.notification"
    conn: str
    method: str
    params: JsonValue
    truncated: bool = False


class RpcResponse(_Record):
    """Recorded once the line is written, so it pairs with its request by conn and id."""

    kind: Literal["rpc.response"] = "rpc.response"
    conn: str
    id: JsonValue
    result: JsonValue = None
    error: JsonValue = None
    truncated: bool = False


class Push(_Record):
    """One event written to one connection. stream + session_id + seq name the event."""

    kind: Literal["push"] = "push"
    conn: str
    stream: Stream
    session_id: str
    seq: int
    type: str
    # The event's own `truncated`, as sent: cut to fit a line, or for tool.finished, a
    # preview shorter than the result.
    truncated: bool = False


class LineUnparsed(_Record):
    kind: Literal["line.unparsed"] = "line.unparsed"
    conn: str
    direction: Direction
    size: int  # bytes
    head: str  # the first bytes, to tell what the line was


class EventRecord(_Record):
    """One record of a session's EventBus, summed up; the session file has all of it."""

    kind: Literal["event"] = "event"
    session_id: str
    seq: int
    type: str
    turn: int | None  # None for session.started and session.resumed
    step: int | None  # the LLM call it happened in; None for turn.started
    detail: dict[str, JsonValue]


class _LLMCall(_Record):
    session_id: str
    turn: int | None  # None only if the LLM was called outside a turn
    step: int | None
    attempt: int


class WithBody(_LLMCall):
    """`body` is in hare-core's memory only. The writer stores it in a file of its own and
    writes that file's name, relative to the run's directory, and its size instead."""

    body_role: ClassVar[str]
    body: bytes | None = Field(default=None, exclude=True)
    body_file: str | None = None
    body_bytes: int | None = None


class LLMHttpRequest(WithBody):
    body_role: ClassVar[str] = "request"
    kind: Literal["llm.http.request"] = "llm.http.request"
    url: str


class LLMHttpResponse(WithBody):
    body_role: ClassVar[str] = "response"
    kind: Literal["llm.http.response"] = "llm.http.response"
    status: int


class LLMHttpError(_LLMCall):
    kind: Literal["llm.http.error"] = "llm.http.error"
    error: str


type TraceRecord = Annotated[
    TraceStarted
    | TraceClosed
    | ConnOpened
    | ConnClosed
    | RpcRequest
    | RpcNotification
    | RpcResponse
    | Push
    | LineUnparsed
    | EventRecord
    | LLMHttpRequest
    | LLMHttpResponse
    | LLMHttpError,
    Field(discriminator="kind"),
]

KINDS: frozenset[str] = frozenset(
    {
        "trace.started",
        "trace.closed",
        "conn.opened",
        "conn.closed",
        "rpc.request",
        "rpc.notification",
        "rpc.response",
        "push",
        "line.unparsed",
        "event",
        "llm.http.request",
        "llm.http.response",
        "llm.http.error",
    }
)


class TraceEntry(BaseModel):
    """A record as the Tracer stamped it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int  # 1, 2, 3, ... for the whole run; a gap means a record was lost
    t_ms: float  # since the Tracer was made, on a clock that never jumps
    ts: AwareDatetime
    record: TraceRecord

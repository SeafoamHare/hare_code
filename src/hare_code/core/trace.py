"""Trace: hare-core's IPC, events, pushes and LLM calls on one timeline (docs/design/trace.md).

    writer = JsonlTraceWriter.new_run(config.trace_dir)    # <trace_dir>/<time>-<pid>/
    tracer = Tracer(writer)
    server = SocketServer(dispatcher, host, port, tap=TraceTap(tracer))
    registry = SessionRegistry(config, tracer=tracer)      # one SessionTrace per session
    ...
    tracer.close()                                         # after server.close()

    {"n":11,"t_ms":5.1,"ts":"2026-12-12T10:15:02.123+08:00","record":{"kind":"rpc.request",...}}

Three parts, like the agent's own events (AgentEvent, EventBus, JsonlRecorder):

    TraceRecord  what happened: data only
    Tracer       the one way in: numbers it (n), stamps it (t_ms, ts), hands it on
    TraceWriter  stores entries, whatever they came from

hare-core runs on one event loop, so the order of `n` is the order things happened in.

Records come from two places. TraceTap sees every line a connection reads or writes
(core.server.LineTap), and decode_line says what the line was: a request, a response, a
pushed event. SessionTrace watches one session's EventBus and its LLM's HTTP attempts,
and adds the session, turn and step those belong to. Nothing else in hare-core knows
about tracing.

Tracing must never break hare-core: every callback here catches and logs its own errors,
and the writer turns itself off after the first write that fails.
"""

import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import IO, Annotated, Any, ClassVar, Literal, Protocol, Self, assert_never, get_args

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, ValidationError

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
from hare_code.agent.openai_chat import HttpEvent, HttpFailed, HttpReceived, HttpSent
from hare_code.core.overview import OverviewEvent
from hare_code.protocol.events import EVENT_METHOD

log = logging.getLogger(__name__)

# Strings in a request's params, a response's result and an error message are cut to this
# many characters: a line may be 1 MiB, and the session file keeps the whole text anyway.
TEXT_LIMIT = 4096
# How much of a line that is not JSON-RPC is kept, to tell what it was.
HEAD_BYTES = 200
TRACE_FILE_NAME = "trace.jsonl"
LLM_DIR_NAME = "llm"

# The overview's events are numbered by its own bus, a session's by the session's.
OVERVIEW_TYPES: frozenset[str] = frozenset(
    event.model_fields["type"].default for event in get_args(OverviewEvent.__value__)
)

type Direction = Literal["in", "out"]
type Stream = Literal["session", "overview"]


# ---- records: what happened, data only ----


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ConnOpened(_Record):
    kind: Literal["conn.opened"] = "conn.opened"
    conn: str
    peer: str  # the client's address: its port is the client's own end of the connection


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
    head: str  # the first HEAD_BYTES bytes


class EventRecord(_Record):
    """One record of a session's EventBus, summed up; the session file has all of it."""

    kind: Literal["event"] = "event"
    session_id: str
    seq: int
    type: str
    turn: int
    step: int | None  # the LLM call it happened in; None for turn.started
    detail: dict[str, JsonValue]


class _LLMCall(_Record):
    session_id: str
    turn: int | None  # None only if the LLM was called outside a turn
    step: int | None
    attempt: int


class _WithBody(_LLMCall):
    """The writer stores `body` in a file of its own and writes its name instead."""

    body_role: ClassVar[str]
    body: bytes


class LLMHttpRequest(_WithBody):
    body_role: ClassVar[str] = "request"
    kind: Literal["llm.http.request"] = "llm.http.request"
    url: str


class LLMHttpResponse(_WithBody):
    body_role: ClassVar[str] = "response"
    kind: Literal["llm.http.response"] = "llm.http.response"
    status: int


class LLMHttpError(_LLMCall):
    kind: Literal["llm.http.error"] = "llm.http.error"
    error: str


type TraceRecord = Annotated[
    ConnOpened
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


class TraceEntry(BaseModel):
    """A record as the Tracer stamped it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int  # 1, 2, 3, ... for the whole hare-core; a gap means a record was lost
    t_ms: float  # since the Tracer was made, on a clock that never jumps
    ts: AwareDatetime
    record: TraceRecord


# ---- the writer: stores entries ----


class TraceWriter(Protocol):
    def write(self, entry: TraceEntry) -> None: ...

    def close(self) -> None: ...


class JsonlTraceWriter:
    """One JSON line per entry in <directory>/trace.jsonl; LLM bodies in <directory>/llm/.

    Everything it creates is private to this user (0700 / 0600): a trace holds the
    conversation and the workspace's files as the LLM saw them. Each line is flushed at
    once, as in a session file. The first write that fails is logged and ends tracing;
    hare-core goes on.
    """

    def __init__(self, directory: Path) -> None:
        """Raises OSError when the directory or the file cannot be created."""
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory = directory
        self.path = directory / TRACE_FILE_NAME
        self._file = _open_private(self.path, os.O_APPEND)
        self._failed = False

    @classmethod
    def new_run(
        cls, trace_dir: Path, *, now: datetime | None = None, pid: int | None = None
    ) -> Self:
        """A writer in a new directory for this run of hare-core: <trace_dir>/<time>-<pid>/."""
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        return cls(trace_dir / f"{stamp}-{pid if pid is not None else os.getpid()}")

    def write(self, entry: TraceEntry) -> None:
        if self._failed:
            return
        try:
            self._file.write(self._encode(entry) + "\n")
            self._file.flush()
        except OSError as exc:
            self._failed = True
            log.error(
                "cannot write the trace; tracing is off from here on",
                extra={"directory": str(self.directory), "error": str(exc)},
            )

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._file.close()

    def _encode(self, entry: TraceEntry) -> str:
        record = entry.record
        if not isinstance(record, _WithBody):
            return entry.model_dump_json()
        data = entry.model_dump(mode="json", exclude={"record": {"body"}})
        data["record"]["body_file"] = self._save_body(entry.n, record)
        data["record"]["body_bytes"] = len(record.body)
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def _save_body(self, n: int, record: _WithBody) -> str:
        """Write the body to its own file; return that file's path within the directory."""
        suffix = ".json" if _is_json(record.body) else ".txt"
        name = f"{LLM_DIR_NAME}/{n:06d}-{record.body_role}{suffix}"
        (self.directory / LLM_DIR_NAME).mkdir(mode=0o700, exist_ok=True)
        with _open_private(self.directory / name, os.O_TRUNC, binary=True) as file:
            file.write(record.body)
        return name


def _open_private(path: Path, flag: int, *, binary: bool = False) -> IO[Any]:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | flag, 0o600)
    if binary:
        return os.fdopen(fd, "wb")
    return os.fdopen(fd, "a", encoding="utf-8")


def _is_json(body: bytes) -> bool:
    try:
        json.loads(body)
    except ValueError:  # UnicodeDecodeError is one too
        return False
    return True


# ---- the tracer: numbers, stamps, hands on ----


def _now() -> datetime:
    return datetime.now().astimezone()


class Tracer:
    """The one way into the trace. emit never raises."""

    def __init__(
        self,
        writer: TraceWriter,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = _now,
    ) -> None:
        self._writer = writer
        self._clock = clock
        self._wall = wall
        self._start = clock()
        self._n = 0

    def emit(self, record: TraceRecord) -> None:
        # Stamped here, when it happened, not when the writer gets to it.
        self._n += 1
        entry = TraceEntry(
            n=self._n,
            t_ms=round((self._clock() - self._start) * 1000, 1),
            ts=self._wall(),
            record=record,
        )
        with _never_raises("writing the trace"):
            self._writer.write(entry)

    def session(self, session_id: str) -> "SessionTrace":
        return SessionTrace(self, session_id)

    def close(self) -> None:
        with _never_raises("closing the trace"):
            self._writer.close()


@contextlib.contextmanager
def _never_raises(doing: str) -> Iterator[None]:
    try:
        yield
    except Exception:
        log.exception("%s failed", doing)


# ---- lines: what a connection read or wrote ----


class TraceTap:
    """core.server.LineTap: every line a connection reads or writes, as a TraceRecord."""

    def __init__(self, tracer: Tracer) -> None:
        self._tracer = tracer

    def opened(self, conn: str, peer: object) -> None:
        with _never_raises("tracing a new connection"):
            self._tracer.emit(ConnOpened(conn=conn, peer=_address(peer)))

    def line(self, conn: str, direction: Direction, line: bytes) -> None:
        with _never_raises("tracing a line"):
            self._tracer.emit(decode_line(conn, direction, line))

    def closed(self, conn: str) -> None:
        with _never_raises("tracing a closed connection"):
            self._tracer.emit(ConnClosed(conn=conn))


def _address(peer: object) -> str:
    if isinstance(peer, tuple) and len(peer) >= 2:
        return f"{peer[0]}:{peer[1]}"
    return str(peer)


def decode_line(conn: str, direction: Direction, line: bytes) -> TraceRecord:
    """What one line of JSON-RPC was: a request or notification coming in, a response or
    an event going out. Anything else is LineUnparsed, with its first bytes."""
    try:
        message = json.loads(line)
    except ValueError:
        message = None
    if isinstance(message, dict):
        try:
            record = _decode_in(conn, message) if direction == "in" else _decode_out(conn, message)
        except (KeyError, TypeError, ValidationError):
            record = None
        if record is not None:
            return record
    return LineUnparsed(
        conn=conn,
        direction=direction,
        size=len(line),
        head=line[:HEAD_BYTES].decode("utf-8", "replace"),
    )


def _decode_in(conn: str, message: dict[str, Any]) -> TraceRecord | None:
    method = message.get("method")
    if not isinstance(method, str):
        return None
    params, cut = _cut(message.get("params", {}))
    if "id" in message:
        return RpcRequest(conn=conn, id=message["id"], method=method, params=params, truncated=cut)
    return RpcNotification(conn=conn, method=method, params=params, truncated=cut)


def _decode_out(conn: str, message: dict[str, Any]) -> TraceRecord | None:
    if message.get("method") == EVENT_METHOD:
        params = message["params"]
        event = params["event"]
        return Push(
            conn=conn,
            stream="overview" if event["type"] in OVERVIEW_TYPES else "session",
            session_id=params["session_id"],
            seq=params["seq"],
            type=event["type"],
            truncated=bool(event.get("truncated", False)),
        )
    if "id" in message:
        result, result_cut = _cut(message.get("result"))
        error, error_cut = _cut(message.get("error"))
        return RpcResponse(
            conn=conn,
            id=message["id"],
            result=result,
            error=error,
            truncated=result_cut or error_cut,
        )
    return None


def _cut(value: Any) -> tuple[JsonValue, bool]:
    """`value` with every string in it, at any depth, cut to TEXT_LIMIT; and whether any was."""
    match value:
        case str() if len(value) > TEXT_LIMIT:
            return value[:TEXT_LIMIT], True
        case list():
            items = [_cut(item) for item in value]
            return [item for item, _ in items], any(cut for _, cut in items)
        case dict():
            pairs = {key: _cut(item) for key, item in value.items()}
            return {key: item for key, (item, _) in pairs.items()}, any(
                cut for _, cut in pairs.values()
            )
        case _:
            return value, False


# ---- a session: its events and its LLM's HTTP attempts ----


class SessionTrace:
    """One session's part of the trace.

    on_record is an EventBus handler; on_llm_http is the session's OpenAIChatLLM observer.
    The LLM does not know which step it serves, but llm.requested always comes just
    before its HTTP attempts, and a session runs one turn at a time, so the turn and step
    of the last llm.requested are the ones each attempt belongs to.
    """

    def __init__(self, tracer: Tracer, session_id: str) -> None:
        self._tracer = tracer
        self.session_id = session_id
        self._turn: int | None = None
        self._step: int | None = None

    def on_record(self, record: Record) -> None:
        with _never_raises("tracing an event"):
            event = record.event
            if isinstance(event, TurnStarted):
                self._turn, self._step = event.turn, None
            elif isinstance(event, LLMRequested):
                self._turn, self._step = event.turn, event.step
            self._tracer.emit(
                EventRecord(
                    session_id=self.session_id,
                    seq=record.seq,
                    type=event.type,
                    turn=event.turn,
                    step=self._step,
                    detail=_detail(event),
                )
            )

    def on_llm_http(self, event: HttpEvent) -> None:
        with _never_raises("tracing an LLM call"):
            self._tracer.emit(self._llm_record(event))

    def _llm_record(self, event: HttpEvent) -> TraceRecord:
        session_id, turn, step = self.session_id, self._turn, self._step
        match event:
            case HttpSent():
                return LLMHttpRequest(
                    session_id=session_id,
                    turn=turn,
                    step=step,
                    attempt=event.attempt,
                    url=event.url,
                    body=event.body,
                )
            case HttpReceived():
                return LLMHttpResponse(
                    session_id=session_id,
                    turn=turn,
                    step=step,
                    attempt=event.attempt,
                    status=event.status,
                    body=event.body,
                )
            case HttpFailed():
                return LLMHttpError(
                    session_id=session_id,
                    turn=turn,
                    step=step,
                    attempt=event.attempt,
                    error=event.error[:TEXT_LIMIT],
                )
            case _:
                assert_never(event)


def _detail(event: AgentEvent) -> dict[str, JsonValue]:
    """What a reader of the timeline needs of an event; its full content is in the session
    file."""
    match event:
        case TurnStarted():
            return {"text_chars": len(event.text)}
        case LLMRequested():
            return {}
        case LLMReplied():
            return {
                "stop_reason": event.stop_reason,
                "text_chars": len(event.message.text),
                "tool_uses": [call.name for call in event.message.tool_uses],
                "usage": _usage(event.usage),
            }
        case ToolStarted():
            return {"tool_use_id": event.call.id, "name": event.call.name}
        case ToolFinished():
            return {
                "tool_use_id": event.result.tool_use_id,
                "name": event.name,
                "is_error": event.result.is_error,
                "duration_ms": event.duration_ms,
                "content_chars": len(event.result.content),
            }
        case TurnFinished():
            return {"steps": event.steps, "usage": _usage(event.usage)}
        case TurnFailed():
            return {"error": event.error[:TEXT_LIMIT], "usage": _usage(event.usage)}
        case TurnCancelled():
            return {"usage": _usage(event.usage)}
        case _:
            assert_never(event)


def _usage(usage: Usage | None) -> JsonValue:
    return None if usage is None else usage.model_dump()

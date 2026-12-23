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
and a write that fails skips its entry, leaving a gap in `n` for readers to report.
"""

import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, Self, assert_never, get_args

from pydantic import JsonValue, ValidationError

import hare_code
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
    SessionSettings,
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
from hare_code.agent.openai_chat import HttpEvent, HttpFailed, HttpReceived, HttpSent
from hare_code.core.overview import OverviewEvent
from hare_code.core.server import Peer
from hare_code.protocol.events import EVENT_METHOD
from hare_code.protocol.trace import (
    LLM_DIR_NAME,
    TRACE_FILE_NAME,
    ConnClosed,
    ConnOpened,
    Direction,
    EventRecord,
    LineUnparsed,
    LLMHttpError,
    LLMHttpRequest,
    LLMHttpResponse,
    Push,
    RpcNotification,
    RpcRequest,
    RpcResponse,
    TraceClosed,
    TraceEntry,
    TraceRecord,
    TraceStarted,
    WithBody,
)

log = logging.getLogger(__name__)

# Strings in a request's params, a response's result and an error message are cut to this
# many characters: a line may be 1 MiB, and the session file keeps the whole text anyway.
TEXT_LIMIT = 4096
# How much of a line that is not JSON-RPC is kept, to tell what it was.
HEAD_BYTES = 200

# The overview's events are numbered by its own bus, a session's by the session's.
OVERVIEW_TYPES: frozenset[str] = frozenset(
    event.model_fields["type"].default for event in get_args(OverviewEvent.__value__)
)

# ---- the writer: stores entries ----


class TraceWriter(Protocol):
    def write(self, entry: TraceEntry) -> None: ...

    def close(self) -> None: ...


class JsonlTraceWriter:
    """One JSON line per entry in <directory>/trace.jsonl; LLM bodies in <directory>/llm/.

    Everything it creates is private to this user (0700 / 0600): a trace holds the
    conversation and the workspace's files as the LLM saw them.

    Each line goes out in os.write calls on an unbuffered descriptor, so the writer knows
    exactly how much of a line reached the file. A write that fails skips that entry and
    hare-core goes on; the next one is tried anyway. The skipped entries' `n` are then
    missing from the file, which is how a reader learns of them (docs/design/trace-cli.md).
    A line cut short by a failure is ended before the next one, so it cannot swallow it.
    """

    def __init__(self, directory: Path) -> None:
        """Raises OSError when the directory or the file cannot be created."""
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory = directory
        self.path = directory / TRACE_FILE_NAME
        self._fd: int | None = _open_private_fd(self.path, os.O_APPEND)
        self._at_line_start = True  # the file ends with a whole line
        self._lost_from: int | None = None  # the first `n` of the current run of failures
        self._last_lost: int | None = None

    @classmethod
    def new_run(
        cls, trace_dir: Path, *, now: datetime | None = None, pid: int | None = None
    ) -> Self:
        """A writer in a new directory for this run of hare-core: <trace_dir>/<time>-<pid>/."""
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        return cls(trace_dir / f"{stamp}-{pid if pid is not None else os.getpid()}")

    def write(self, entry: TraceEntry) -> None:
        if self._fd is None:
            return
        try:
            line = self._encode(entry).encode() + b"\n"
            self._append(line if self._at_line_start else b"\n" + line)
        except OSError as exc:
            if self._lost_from is None:
                self._lost_from = entry.n
                log.error(
                    "cannot write the trace; skipping records until it works again",
                    extra={"directory": str(self.directory), "n": entry.n, "error": str(exc)},
                )
            self._last_lost = entry.n
            return
        if self._lost_from is not None:
            log.warning(
                "the trace lost n=%s-%s",
                self._lost_from,
                self._last_lost,
                extra={"directory": str(self.directory)},
            )
            self._lost_from = self._last_lost = None

    def _append(self, data: bytes) -> None:
        assert self._fd is not None
        sent = 0
        try:
            while sent < len(data):
                sent += os.write(self._fd, data[sent:])
        finally:
            if sent:
                self._at_line_start = data[sent - 1 : sent] == b"\n"

    def close(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None

    def _encode(self, entry: TraceEntry) -> str:
        record = entry.record
        if isinstance(record, WithBody) and record.body is not None:
            stored = record.model_copy(
                update={
                    "body_file": self._save_body(entry.n, record, record.body),
                    "body_bytes": len(record.body),
                }
            )
            entry = entry.model_copy(update={"record": stored})
        return entry.model_dump_json()

    def _save_body(self, n: int, record: WithBody, body: bytes) -> str:
        """Write the body to its own file; return that file's path within the directory."""
        suffix = ".json" if _is_json(body) else ".txt"
        name = f"{LLM_DIR_NAME}/{n:06d}-{record.body_role}{suffix}"
        (self.directory / LLM_DIR_NAME).mkdir(mode=0o700, exist_ok=True)
        fd = _open_private_fd(self.directory / name, os.O_TRUNC)
        with os.fdopen(fd, "wb") as file:
            file.write(body)
        return name


def _open_private_fd(path: Path, flag: int) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | flag, 0o600)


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
    """The one way into the trace. emit never raises.

    It writes trace.started first and, on close, trace.closed with the last `n` before it,
    so a reader can tell a run that ended from one whose end is missing.
    """

    def __init__(
        self,
        writer: TraceWriter,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = _now,
        pid: int | None = None,
        version: str = hare_code.__version__,
    ) -> None:
        self._writer = writer
        self._clock = clock
        self._wall = wall
        self._start = clock()
        self._n = 0
        self._closed = False
        self.emit(TraceStarted(pid=os.getpid() if pid is None else pid, version=version))

    def emit(self, record: TraceRecord) -> None:
        if self._closed:
            return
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
        if self._closed:
            return
        self.emit(TraceClosed(last_n=self._n))
        self._closed = True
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

    def opened(self, conn: str, peer: Peer) -> None:
        with _never_raises("tracing a new connection"):
            self._tracer.emit(
                ConnOpened(
                    conn=conn,
                    peer=_address(peer.address),
                    transport=peer.transport,
                    principal=peer.principal,
                )
            )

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
            # The root's turn and step only: a subagent's run inside one of its calls.
            if isinstance(event, TurnStarted) and event.agent is None:
                self._turn, self._step = event.turn, None
            elif isinstance(event, LLMRequested) and event.agent is None:
                self._turn, self._step = event.turn, event.step
            detail = _detail(event)
            if agent := getattr(event, "agent", None):
                detail = {"agent": agent, **detail}
            self._tracer.emit(
                EventRecord(
                    session_id=self.session_id,
                    seq=record.seq,
                    type=event.type,
                    turn=None if isinstance(event, _NO_TURN) else event.turn,
                    step=self._step,
                    detail=detail,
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


_NO_TURN = SessionSettings | MemoryLoaded | SkillsLoaded | McpLoaded | SandboxChanged


def _detail(event: AgentEvent) -> dict[str, JsonValue]:
    """What a reader of the timeline needs of an event; its full content is in the session
    file."""
    match event:
        case SessionStarted() | SessionResumed():
            return event.settings().model_dump(exclude={"session_id"})
        case MemoryLoaded():
            return {
                "sources": [
                    s.model_dump(include={"kind", "path", "size", "truncated", "error"})
                    for s in event.sources
                ]
            }
        case SkillsLoaded():
            return {
                "sources": [
                    s.model_dump(include={"name", "layer", "status", "size", "error"})
                    for s in event.sources
                ]
            }
        case McpLoaded():
            return {"servers": [s.model_dump() for s in event.servers]}  # no secret in it
        case SandboxChanged():
            return {"state": event.state, "detail": event.detail}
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
        case ApprovalRequested():
            return {
                "call_id": event.call_id,
                "tool": event.tool,
                "command_chars": len(event.command),
                "warnings": list(event.warnings),
                "diff_chars": None if event.diff is None else len(event.diff),
            }
        case ApprovalResolved():
            return {"call_id": event.call_id, "decision": event.decision, "by": event.by}
        case ToolFinished():
            return {
                "tool_use_id": event.result.tool_use_id,
                "name": event.name,
                "is_error": event.result.is_error,
                "duration_ms": event.duration_ms,
                "content_chars": len(event.result.content),
            }
        case HistoryCleared():
            return {"results": len(event.call_ids), "chars_saved": event.chars_saved}
        case HistoryCompacted():
            return {
                "summary_chars": None if event.summary is None else len(event.summary),
                "error": None if event.error is None else event.error[:TEXT_LIMIT],
                "kept_from": event.kept_from,
                "turns_summarized": event.turns_summarized,
                "tokens_before": event.tokens_before,
                "tokens_after": event.tokens_after,
                "usage": _usage(event.usage),
            }
        case TurnFinished():
            return {"steps": event.steps, "usage": _usage(event.usage)}
        case TurnFailed():
            return {"error": event.error[:TEXT_LIMIT], "usage": _usage(event.usage)}
        case TurnCancelled():
            return {"usage": _usage(event.usage)}
        case SubagentStarted():
            return {
                "id": event.id,
                "call_id": event.call_id,
                "role": event.role,
                "background": event.background,
                "tools": list(event.tools),
                "prompt_chars": len(event.prompt),
            }
        case SubagentFinished():
            return {
                "id": event.id,
                "outcome": event.outcome,
                "result_chars": None if event.result is None else len(event.result),
                "error": None if event.error is None else event.error[:TEXT_LIMIT],
                "steps": event.steps,
                "usage": _usage(event.usage),
            }
        case _:
            assert_never(event)


def _usage(usage: Usage | None) -> JsonValue:
    return None if usage is None else usage.model_dump()

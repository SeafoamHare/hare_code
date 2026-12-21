"""core.trace: decoding lines, stamping records, a session's part, and the JSONL writer."""

import errno
import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from hare_code.agent.events import (
    LLMReplied,
    LLMRequested,
    Record,
    SubagentFinished,
    SubagentStarted,
    ToolFinished,
    ToolStarted,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import Usage
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock, assistant
from hare_code.agent.openai_chat import HttpFailed, HttpReceived, HttpSent
from hare_code.core.server import Peer
from hare_code.core.trace import (
    HEAD_BYTES,
    OVERVIEW_TYPES,
    TEXT_LIMIT,
    JsonlTraceWriter,
    Tracer,
    TraceTap,
    decode_line,
)
from hare_code.core.wire import event_line
from hare_code.protocol.events import (
    EventParams,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
    TurnStartedEvent,
)
from hare_code.protocol.trace import (
    TRACE_FORMAT,
    ConnClosed,
    ConnOpened,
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
)

AT = datetime(2026, 12, 12, 10, 15, 2, tzinfo=UTC)
URL = "https://integrate.api.nvidia.com/v1/chat/completions"


class ListWriter:
    def __init__(self) -> None:
        self.entries: list[TraceEntry] = []
        self.closed = False

    def write(self, entry: TraceEntry) -> None:
        self.entries.append(entry)

    def close(self) -> None:
        self.closed = True

    @property
    def records(self) -> list[TraceRecord]:
        """What was traced, without the trace.started / trace.closed every run has."""
        return [
            entry.record
            for entry in self.entries
            if not isinstance(entry.record, TraceStarted | TraceClosed)
        ]


def line(message: dict[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False).encode()


def entry(record: TraceRecord, n: int = 1) -> TraceEntry:
    return TraceEntry(n=n, t_ms=1.5, ts=AT, record=record)


def http_request(url: str, body: bytes) -> LLMHttpRequest:
    return LLMHttpRequest(session_id="s-1", turn=1, step=1, attempt=1, url=url, body=body)


def http_response(status: int, body: bytes) -> LLMHttpResponse:
    return LLMHttpResponse(session_id="s-1", turn=1, step=1, attempt=1, status=status, body=body)


# ---- decode_line: what a line was ----


def test_a_request_coming_in() -> None:
    record = decode_line(
        "c1",
        "in",
        line({"jsonrpc": "2.0", "id": 3, "method": "turn.start", "params": {"text": "hi"}}),
    )
    assert record == RpcRequest(conn="c1", id=3, method="turn.start", params={"text": "hi"})


def test_a_notification_coming_in() -> None:
    record = decode_line("c1", "in", line({"jsonrpc": "2.0", "method": "core.ping"}))
    assert record == RpcNotification(conn="c1", method="core.ping", params={})


def test_a_response_going_out() -> None:
    record = decode_line("c2", "out", line({"jsonrpc": "2.0", "id": 3, "result": {"turn": 1}}))
    assert record == RpcResponse(conn="c2", id=3, result={"turn": 1})


def test_an_error_going_out() -> None:
    error: dict[str, JsonValue] = {"code": -32700, "message": "Parse error", "data": None}
    record = decode_line("c1", "out", line({"jsonrpc": "2.0", "id": None, "error": error}))
    assert record == RpcResponse(conn="c1", id=None, error=error)


def test_a_session_event_going_out() -> None:
    params = EventParams(
        session_id="s-1", seq=7, at=AT, event=TurnStartedEvent(turn=2, text="hello")
    )
    wire = event_line(params)
    assert wire is not None

    assert decode_line("c1", "out", wire) == Push(
        conn="c1", stream="session", session_id="s-1", seq=7, type="turn.started"
    )


def test_an_overview_event_is_on_its_own_stream() -> None:
    """The overview numbers its events apart from the session's: seq 2 of one is not seq 2
    of the other."""
    wire = event_line(EventParams(session_id="s-1", seq=2, at=AT, event=SessionClosedEvent()))
    assert wire is not None

    record = decode_line("c2", "out", wire)

    assert isinstance(record, Push)
    assert (record.stream, record.seq, record.type) == ("overview", 2, "session.closed")


def test_the_overview_types_are_the_overview_bus_events() -> None:
    events = (SessionCreatedEvent, SessionUpdatedEvent, SessionClosedEvent)
    assert {event.model_fields["type"].default for event in events} == OVERVIEW_TYPES


def test_a_cut_event_says_so() -> None:
    event = TurnStartedEvent(turn=1, text="x", truncated=True)
    wire = event_line(EventParams(session_id="s-1", seq=1, at=AT, event=event))
    assert wire is not None

    record = decode_line("c1", "out", wire)

    assert isinstance(record, Push)
    assert record.truncated


def test_long_strings_are_cut_at_any_depth() -> None:
    long = "x" * (TEXT_LIMIT + 10)
    message = {"jsonrpc": "2.0", "id": 1, "method": "turn.start", "params": {"a": [{"b": long}]}}

    record = decode_line("c1", "in", line(message))

    assert isinstance(record, RpcRequest)
    assert record.params == {"a": [{"b": "x" * TEXT_LIMIT}]}
    assert record.truncated


def test_short_strings_are_kept_whole() -> None:
    record = decode_line(
        "c1",
        "in",
        line({"jsonrpc": "2.0", "id": 1, "method": "m", "params": {"t": "README 有幾行"}}),
    )
    assert isinstance(record, RpcRequest)
    assert record.params == {"t": "README 有幾行"}
    assert not record.truncated


@pytest.mark.parametrize(
    ("direction", "raw"),
    [
        pytest.param("in", b"{not json", id="not-json"),
        pytest.param("in", b"[1, 2]", id="not-an-object"),
        pytest.param("in", b'{"jsonrpc": "2.0", "id": 1}', id="no-method"),
        pytest.param("in", b"\xff\xfe\x00", id="not-utf8"),
        pytest.param("out", b'{"jsonrpc": "2.0", "method": "event", "params": {}}', id="bad-event"),
        pytest.param("out", b'{"jsonrpc": "2.0", "method": "other"}', id="unknown-out"),
        pytest.param("in", b"POST / HTTP/1.1", id="http"),
    ],
)
def test_anything_else_is_kept_as_its_first_bytes(direction: str, raw: bytes) -> None:
    record = decode_line("c1", "in" if direction == "in" else "out", raw)

    assert isinstance(record, LineUnparsed)
    assert record.size == len(raw)
    assert record.head == raw.decode("utf-8", "replace")


def test_an_unparsed_head_is_short() -> None:
    record = decode_line("c1", "in", b"x" * (HEAD_BYTES * 3))
    assert isinstance(record, LineUnparsed)
    assert record.head == "x" * HEAD_BYTES


# ---- Tracer: numbers and stamps ----


def test_the_tracer_numbers_and_stamps_each_record() -> None:
    writer = ListWriter()
    ticks = iter([10.0, 10.0, 10.0015, 10.25])
    tracer = Tracer(writer, clock=lambda: next(ticks), wall=lambda: AT)

    tracer.emit(ConnOpened(conn="c1", peer="127.0.0.1:5"))
    tracer.emit(ConnClosed(conn="c1"))

    assert [(e.n, e.t_ms, e.ts) for e in writer.entries] == [
        (1, 0.0, AT),
        (2, 1.5, AT),
        (3, 250.0, AT),
    ]


def test_a_run_starts_with_trace_started_and_ends_with_trace_closed() -> None:
    writer = ListWriter()
    tracer = Tracer(writer, pid=4242, version="0.0.1")
    tracer.emit(ConnClosed(conn="c1"))

    tracer.close()
    tracer.close()  # once is enough
    tracer.emit(ConnClosed(conn="c2"))  # after close: not traced

    assert [(e.n, e.record) for e in writer.entries] == [
        (1, TraceStarted(pid=4242, version="0.0.1", format=TRACE_FORMAT)),
        (2, ConnClosed(conn="c1")),
        (3, TraceClosed(last_n=2)),
    ]


def test_a_writer_that_raises_never_reaches_the_caller(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(ListWriter):
        def write(self, entry: TraceEntry) -> None:
            raise RuntimeError("disk on fire")

    tracer = Tracer(Broken())

    with caplog.at_level(logging.ERROR, logger="hare_code.core.trace"):
        tracer.emit(ConnClosed(conn="c1"))

    assert "writing the trace failed" in caplog.text


def test_closing_the_tracer_closes_its_writer() -> None:
    writer = ListWriter()
    Tracer(writer).close()
    assert writer.closed


# ---- TraceTap: a connection's lines ----


def test_the_tap_records_a_connection_and_its_lines() -> None:
    writer = ListWriter()
    tap = TraceTap(Tracer(writer))

    tap.opened("c1", Peer(("127.0.0.1", 53122), "tcp"))
    tap.line("c1", "in", b'{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}')
    tap.line("c1", "out", b'{"jsonrpc": "2.0", "id": 1, "result": {}}')
    tap.closed("c1")

    assert writer.records == [
        ConnOpened(conn="c1", peer="127.0.0.1:53122"),
        RpcRequest(conn="c1", id=1, method="core.ping", params={}),
        RpcResponse(conn="c1", id=1, result={}),
        ConnClosed(conn="c1"),
    ]


def test_the_tap_records_how_a_websocket_connection_got_in() -> None:
    writer = ListWriter()
    tap = TraceTap(Tracer(writer))

    tap.opened("c2", Peer(("10.0.0.7", 40000), "ws", principal="ba7816bf"))

    assert writer.records == [
        ConnOpened(conn="c2", peer="10.0.0.7:40000", transport="ws", principal="ba7816bf")
    ]


# ---- SessionTrace: a session's events and HTTP calls ----


def record(seq: int, event: Any) -> Record:
    return Record(seq=seq, at=AT, event=event)


def test_events_carry_the_step_they_happened_in() -> None:
    writer = ListWriter()
    trace = Tracer(writer).session("s-1")
    call = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md"})
    usage = Usage(input_tokens=10, output_tokens=2)
    events = [
        TurnStarted(turn=1, text="README?"),
        LLMRequested(turn=1, step=1),
        LLMReplied(
            turn=1,
            step=1,
            message=assistant("Reading", call),
            stop_reason="tool_use",
            usage=usage,
        ),
        ToolStarted(turn=1, call=call),
        ToolFinished(
            turn=1,
            name="read_file",
            result=ToolResultBlock(tool_use_id="t1", content="a\nb"),
            duration_ms=3,
        ),
        LLMRequested(turn=1, step=2),
        LLMReplied(turn=1, step=2, message=assistant("2 lines"), stop_reason="end_turn"),
        TurnFinished(turn=1, steps=2),
    ]

    for seq, event in enumerate(events, start=1):
        trace.on_record(record(seq, event))

    assert all(isinstance(r, EventRecord) and r.session_id == "s-1" for r in writer.records)
    assert [(r.seq, r.type, r.step) for r in writer.records if isinstance(r, EventRecord)] == [
        (1, "turn.started", None),
        (2, "llm.requested", 1),
        (3, "llm.replied", 1),
        (4, "tool.started", 1),
        (5, "tool.finished", 1),
        (6, "llm.requested", 2),
        (7, "llm.replied", 2),
        (8, "turn.finished", 2),
    ]
    details = {r.type: r.detail for r in writer.records if isinstance(r, EventRecord)}
    assert details["turn.started"] == {"text_chars": 7}
    assert details["tool.finished"] == {
        "tool_use_id": "t1",
        "name": "read_file",
        "is_error": False,
        "duration_ms": 3,
        "content_chars": 3,
    }
    assert details["turn.finished"] == {"steps": 2, "usage": None}


def test_http_attempts_belong_to_the_last_llm_requested() -> None:
    writer = ListWriter()
    trace = Tracer(writer).session("s-1")
    trace.on_record(record(1, TurnStarted(turn=2, text="hi")))
    trace.on_record(record(2, LLMRequested(turn=2, step=3)))

    trace.on_llm_http(HttpSent(1, URL, b'{"model": "m"}'))
    trace.on_llm_http(HttpReceived(1, 503, b"busy"))
    trace.on_llm_http(HttpFailed(2, "ConnectError('refused')"))

    assert writer.records[2:] == [
        LLMHttpRequest(
            session_id="s-1", turn=2, step=3, attempt=1, url=URL, body=b'{"model": "m"}'
        ),
        LLMHttpResponse(session_id="s-1", turn=2, step=3, attempt=1, status=503, body=b"busy"),
        LLMHttpError(session_id="s-1", turn=2, step=3, attempt=2, error="ConnectError('refused')"),
    ]


def test_a_subagent_s_events_say_whose_they_are_and_keep_the_root_s_step() -> None:
    writer = ListWriter()
    trace = Tracer(writer).session("s-1")
    events = [
        TurnStarted(turn=2, text="review it"),
        LLMRequested(turn=2, step=3),
        SubagentStarted(
            turn=2,
            id="1",
            call_id="t1",
            role="reviewer",
            description="Review",
            prompt="Review loop.py",
            background=False,
            tools=("read_file", "bash"),
        ),
        TurnStarted(turn=1, agent="1", text="Review loop.py"),
        LLMRequested(turn=1, agent="1", step=1),
        SubagentFinished(turn=2, id="1", outcome="failed", error="no final answer", steps=15),
    ]
    for seq, event in enumerate(events, start=1):
        trace.on_record(record(seq, event))
    trace.on_llm_http(HttpSent(1, URL, b"{}"))

    entries = [r for r in writer.records if isinstance(r, EventRecord)]
    assert [(r.type, r.turn, r.step, r.detail.get("agent")) for r in entries] == [
        ("turn.started", 2, None, None),
        ("llm.requested", 2, 3, None),
        ("subagent.started", 2, 3, None),
        ("turn.started", 1, 3, "1"),
        ("llm.requested", 1, 3, "1"),
        ("subagent.finished", 2, 3, None),
    ]
    assert entries[2].detail == {
        "id": "1",
        "call_id": "t1",
        "role": "reviewer",
        "background": False,
        "tools": ["read_file", "bash"],
        "prompt_chars": 14,
    }
    assert entries[5].detail == {
        "id": "1",
        "outcome": "failed",
        "result_chars": None,
        "error": "no final answer",
        "steps": 15,
        "usage": None,
    }
    # The subagent's own LLM calls are not told apart yet: they count as the root's step.
    assert writer.records[-1] == LLMHttpRequest(
        session_id="s-1", turn=2, step=3, attempt=1, url=URL, body=b"{}"
    )


def test_a_session_trace_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    trace = Tracer(ListWriter()).session("s-1")

    with caplog.at_level(logging.ERROR, logger="hare_code.core.trace"):
        trace.on_record(object())  # type: ignore[arg-type]

    assert "tracing an event failed" in caplog.text


# ---- JsonlTraceWriter ----


def read_lines(writer: JsonlTraceWriter) -> list[dict[str, Any]]:
    return [json.loads(text) for text in writer.path.read_text(encoding="utf-8").splitlines()]


def test_a_run_gets_its_own_directory(tmp_path: Path) -> None:
    writer = JsonlTraceWriter.new_run(tmp_path, now=datetime(2026, 12, 12, 10, 15, 2), pid=42)
    writer.close()
    assert writer.directory == tmp_path / "20261212-101502-42"
    assert writer.path == writer.directory / "trace.jsonl"


def test_one_line_per_entry(tmp_path: Path) -> None:
    writer = JsonlTraceWriter(tmp_path / "run")
    request = RpcRequest(conn="c1", id=3, method="turn.start", params={"text": "README 有幾行"})

    writer.write(entry(request, n=1))
    writer.write(entry(ConnClosed(conn="c1"), n=2))
    writer.close()

    first, second = read_lines(writer)
    assert first == {
        "n": 1,
        "t_ms": 1.5,
        "ts": "2026-12-12T10:15:02Z",
        "record": {
            "kind": "rpc.request",
            "conn": "c1",
            "id": 3,
            "method": "turn.start",
            "params": {"text": "README 有幾行"},
            "truncated": False,
        },
    }
    assert second["record"] == {"kind": "conn.closed", "conn": "c1"}


def test_bodies_go_to_files_of_their_own(tmp_path: Path) -> None:
    writer = JsonlTraceWriter(tmp_path / "run")

    writer.write(entry(http_request(url=URL, body=b'{"model": "m"}'), n=14))
    writer.write(entry(http_response(status=503, body=b"<html>busy</html>"), n=15))
    writer.close()

    request, response = (line["record"] for line in read_lines(writer))
    assert "body" not in request
    assert (request["body_file"], request["body_bytes"]) == ("llm/000014-request.json", 14)
    assert (writer.directory / request["body_file"]).read_bytes() == b'{"model": "m"}'
    # Not JSON: an error page. The name says so.
    assert response["body_file"] == "llm/000015-response.txt"
    assert (writer.directory / response["body_file"]).read_bytes() == b"<html>busy</html>"


def test_everything_it_creates_is_private(tmp_path: Path) -> None:
    writer = JsonlTraceWriter(tmp_path / "run")
    writer.write(entry(http_request(url=URL, body=b"{}")))
    writer.close()

    def mode(path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(writer.directory) == mode(writer.directory / "llm") == 0o700
    assert mode(writer.path) == mode(writer.directory / "llm" / "000001-request.json") == 0o600


def test_a_failed_write_skips_its_entries_and_leaves_a_gap(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writer = JsonlTraceWriter(tmp_path / "run")
    blocker = writer.directory / "llm"
    blocker.write_text("a file where the body directory should be")

    with caplog.at_level(logging.WARNING, logger="hare_code.core.trace"):
        writer.write(entry(ConnOpened(conn="c1", peer="p"), n=1))
        writer.write(entry(http_request(url=URL, body=b"{}"), n=2))  # fails
        writer.write(entry(http_request(url=URL, body=b"{}"), n=3))  # fails
        blocker.unlink()
        writer.write(entry(ConnClosed(conn="c1"), n=4))
    writer.close()

    assert [line["n"] for line in read_lines(writer)] == [1, 4]
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("ERROR", "cannot write the trace; skipping records until it works again"),
        ("WARNING", "the trace lost n=2-3"),
    ]


def test_a_line_cut_short_is_ended_before_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk full halfway through a line: the next line starts on a line of its own, so the
    half line costs only its own entry."""
    writer = JsonlTraceWriter(tmp_path / "run")
    real_write = os.write
    calls = iter(["part", "fail"])

    def write(fd: int, data: bytes) -> int:
        match next(calls, "whole"):
            case "part":
                return real_write(fd, data[:10])
            case "fail":
                raise OSError(errno.ENOSPC, "No space left on device")
            case _:
                return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    writer.write(entry(ConnOpened(conn="c1", peer="p"), n=1))
    writer.write(entry(ConnClosed(conn="c1"), n=2))
    writer.close()

    first, second, end = writer.path.read_bytes().split(b"\n")
    assert len(first) == 10
    assert json.loads(second)["n"] == 2
    assert end == b""

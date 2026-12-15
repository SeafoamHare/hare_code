"""hare-core's trace over real TCP: one turn, watched by two clients, on one timeline.

c1 chats, c2 watches the overview, and the LLM API is busy (503) on the first attempt.
Checked are the properties docs/design/trace.md promises, not the exact interleaving.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from hare_code.agent.openai_chat import OpenAIChatLLM
from hare_code.config import Config
from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.core.trace import Tracer, TraceTap
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SubscribedResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.events import EventParams
from hare_code.protocol.trace import (
    ConnClosed,
    ConnOpened,
    EventRecord,
    LLMHttpRequest,
    LLMHttpResponse,
    Push,
    RpcRequest,
    RpcResponse,
    TraceClosed,
    TraceEntry,
    TraceRecord,
    TraceStarted,
)
from hare_code.rpc_client import RpcClient


class ListWriter:
    def __init__(self) -> None:
        self.entries: list[TraceEntry] = []

    def write(self, entry: TraceEntry) -> None:
        self.entries.append(entry)

    def close(self) -> None:
        pass


async def run_one_turn(workspace: Path) -> tuple[list[TraceEntry], str, list[bytes]]:
    """The trace of: c2 watches, c1 creates a session, subscribes and runs one turn."""
    sent_to_api: list[bytes] = []
    answers = [
        httpx.Response(503, json={"message": "Overloaded"}),
        httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 1},
            },
        ),
    ]

    def api(request: httpx.Request) -> httpx.Response:
        sent_to_api.append(request.content)
        return answers.pop(0)

    def make_llm(choice: str, model: str | None, observe: Any) -> tuple[OpenAIChatLLM, str]:
        llm = OpenAIChatLLM(
            api_key="test-key",
            model="m",
            retry_delays=(0.0,),
            transport=httpx.MockTransport(api),
            observe=observe,
        )
        return llm, "test LLM"

    writer = ListWriter()
    tracer = Tracer(writer)
    sessions = SessionRegistry(
        Config(session_dir=None, log_dir=None), make_llm=make_llm, tracer=tracer
    )
    server = SocketServer(build_dispatcher(sessions), port=0, tap=TraceTap(tracer))
    await server.start()
    finished = asyncio.Event()

    def on_chat_event(params: EventParams) -> None:
        if params.event.type == "turn.finished":
            finished.set()

    try:
        chat = await RpcClient.connect("127.0.0.1", server.port, on_event=on_chat_event)
        watcher = await RpcClient.connect("127.0.0.1", server.port, on_event=lambda _: None)
        async with chat, watcher:
            await watcher.call(
                CoreSubscribeCommand.METHOD, CoreSubscribeCommand(), CoreSubscribedResult
            )
            created = await chat.call(
                SessionCreateCommand.METHOD,
                SessionCreateCommand(workspace=str(workspace), llm="nim"),
                SessionCreatedResult,
            )
            session_id = created.session_id
            await chat.call(
                SessionSubscribeCommand.METHOD,
                SessionSubscribeCommand(session_id=session_id),
                SubscribedResult,
            )
            await chat.call(
                TurnStartCommand.METHOD,
                TurnStartCommand(session_id=session_id, text="hello"),
                TurnStartResult,
            )
            async with asyncio.timeout(5):
                await finished.wait()
    finally:
        await server.close()
        await sessions.aclose()
        tracer.close()
    return writer.entries, session_id, sent_to_api


def index(records: list[TraceRecord], match: Any) -> int:
    return next(i for i, record in enumerate(records) if match(record))


async def test_one_turn_on_one_timeline(tmp_path: Path) -> None:
    entries, session_id, sent_to_api = await run_one_turn(tmp_path)
    records = [entry.record for entry in entries]

    # The run starts and ends, and the end says how many came before it.
    started, *records, closed = records
    assert isinstance(started, TraceStarted)
    assert closed == TraceClosed(last_n=len(entries) - 1)

    # One numbering for everything, in order.
    assert [entry.n for entry in entries] == list(range(1, len(entries) + 1))
    assert [entry.t_ms for entry in entries] == sorted(entry.t_ms for entry in entries)

    # c1 connected first, then c2; both are seen leaving.
    assert records[:2] == [
        ConnOpened(conn="c1", peer=records[0].peer),  # type: ignore[union-attr]
        ConnOpened(conn="c2", peer=records[1].peer),  # type: ignore[union-attr]
    ]
    assert {r.conn for r in records if isinstance(r, ConnClosed)} == {"c1", "c2"}

    # The request reached hare-core, and its reply went back on the same connection.
    start = index(records, lambda r: isinstance(r, RpcRequest) and r.method == "turn.start")
    request = records[start]
    assert isinstance(request, RpcRequest)
    assert request.conn == "c1"
    assert request.params == {"session_id": session_id, "text": "hello"}
    reply = index(
        records, lambda r: isinstance(r, RpcResponse) and (r.conn, r.id) == ("c1", request.id)
    )
    assert reply > start
    assert records[reply] == RpcResponse(conn="c1", id=request.id, result={"turn": 1})

    # Every session event went to c1 only, after it happened. session.started came before
    # anyone could subscribe, so it went to nobody.
    events = [r for r in records if isinstance(r, EventRecord)]
    assert events[0].type == "session.started"
    assert [r.type for r in events] == [
        "session.started",
        "turn.started",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    for event in events[1:]:
        pushes = [
            i
            for i, r in enumerate(records)
            if isinstance(r, Push) and r.stream == "session" and r.seq == event.seq
        ]
        assert [records[i].conn for i in pushes] == ["c1"]  # type: ignore[union-attr]
        assert pushes[0] > records.index(event)

    # The overview went to c2 only, and a turn's start is traced before the push it causes.
    overview = [r for r in records if isinstance(r, Push) and r.stream == "overview"]
    assert {r.conn for r in overview} == {"c2"}
    assert [r.type for r in overview][:3] == [
        "session.created",
        "session.updated",
        "session.updated",
    ]
    first_update = index(records, lambda r: isinstance(r, Push) and r.type == "session.updated")
    assert first_update > records.index(events[0])

    # Both attempts at the LLM, in step 1, between llm.requested and llm.replied.
    http = [
        (i, r) for i, r in enumerate(records) if isinstance(r, LLMHttpRequest | LLMHttpResponse)
    ]
    assert [(type(r).__name__, r.attempt, getattr(r, "status", None)) for _, r in http] == [
        ("LLMHttpRequest", 1, None),
        ("LLMHttpResponse", 1, 503),
        ("LLMHttpRequest", 2, None),
        ("LLMHttpResponse", 2, 200),
    ]
    assert all((r.session_id, r.turn, r.step) == (session_id, 1, 1) for _, r in http)
    requested, replied = records.index(events[2]), records.index(events[3])
    assert all(requested < i < replied for i, _ in http)
    # What the trace says was sent is what the API got.
    assert [r.body for _, r in http if isinstance(r, LLMHttpRequest)] == sent_to_api
    assert json.loads(sent_to_api[0])["messages"][-1] == {"role": "user", "content": "hello"}

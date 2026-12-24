"""SessionRegistry: hare-core's sessions behind the session.* and turn.* methods."""

import asyncio
import gc
import hashlib
import json
import os
import re
import sys
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from hare_code.agent.compact import SUMMARY_PROMPT
from hare_code.agent.events import (
    HistoryCompacted,
    LLMReplied,
    MemoryLoaded,
    Record,
    SessionResumed,
    SkillsLoaded,
    SubagentFinished,
    SubagentStarted,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLM, LLMReply, ScriptedLLM, Usage
from hare_code.agent.mcp.hub import McpHub
from hare_code.agent.mcp.servers import ServerConfig
from hare_code.agent.messages import Message, ToolUseBlock, assistant, validate_history
from hare_code.agent.policy import Rule, parse_rules
from hare_code.agent.recorder import read_records
from hare_code.agent.tools import ToolSpec
from hare_code.agent_setup import MCP_PROMPT, system_prompt
from hare_code.config import Config
from hare_code.core.dispatch import DispatchTable, RpcError
from hare_code.core.sessions import SessionRegistry
from hare_code.core.trace import Tracer
from hare_code.protocol.commands import (
    PLANNED_METHODS,
    CoreSubscribeCommand,
    CoreUnsubscribeCommand,
    SessionCloseCommand,
    SessionCompactCommand,
    SessionCreateCommand,
    SessionResumeCommand,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    TurnCancelCommand,
    TurnStartCommand,
)
from hare_code.protocol.common import SessionSummary, TokenUsage
from hare_code.protocol.envelope import (
    CANNOT_COMPACT,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    LLM_UNAVAILABLE,
    SESSION_NOT_FOUND,
    SESSION_OPEN,
    TURN_IN_PROGRESS,
    JsonRpcResponse,
)
from hare_code.protocol.events import (
    EventParams,
    SessionClosedEvent,
)
from hare_code.protocol.trace import EventRecord, TraceEntry

AT = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


class FakeConnection:
    """Collects what a subscription sends, and the subscriptions it holds."""

    name = "c1"
    remote = False  # over TCP; a test sets True for WebSocket
    owner: str | None = None  # a test sets a name for a token's

    def __init__(self) -> None:
        self.records: list[Record] = []
        self.overview: list[EventParams] = []
        self.subscriptions: dict[str, Callable[[], None]] = {}
        self.dropped: list[str] = []
        self._changed = asyncio.Event()

    def follow(self, session_id: str) -> Callable[[Record], None]:
        def forward(record: Record) -> None:
            self.records.append(record)
            self._changed.set()

        return forward

    def send_event(self, params: EventParams) -> None:
        self.overview.append(params)
        self._changed.set()

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        if (old := self.subscriptions.pop(key, None)) is not None:
            old()
        self.subscriptions[key] = unsubscribe

    def hang_up(self) -> None:
        """What the end of a real connection does to its subscriptions."""
        subscriptions, self.subscriptions = self.subscriptions, {}
        for unsubscribe in subscriptions.values():
            unsubscribe()

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        raise NotImplementedError

    def drop_subscription(self, key: str) -> bool:
        self.dropped.append(key)
        unsubscribe = self.subscriptions.pop(key, None)
        if unsubscribe is not None:
            unsubscribe()
        return unsubscribe is not None

    @property
    def kinds(self) -> list[str]:
        return [r.event.type for r in self.records]

    @property
    def summaries(self) -> list[tuple[str, str, SessionSummary | None]]:
        """The overview so far: (type, session_id, summary or None for session.closed)."""
        return [
            (p.event.type, p.session_id, getattr(p.event, "summary", None)) for p in self.overview
        ]

    async def until(self, kind: str) -> None:
        async with asyncio.timeout(2):
            while kind not in self.kinds:
                self._changed.clear()
                await self._changed.wait()


class HangingLLM:
    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "README.md").write_text("a\nb\nc\n")
    return path


@pytest.fixture
def sessions_dir(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
async def registry(sessions_dir: Path) -> AsyncIterator[SessionRegistry]:
    registry = SessionRegistry(Config(session_dir=sessions_dir, log_dir=None))
    yield registry
    await registry.aclose()


@pytest.fixture
async def hanging(sessions_dir: Path) -> AsyncIterator[SessionRegistry]:
    """A registry whose every LLM never answers: its turns stay running."""

    def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
        return HangingLLM(), "hanging LLM"

    registry = SessionRegistry(Config(session_dir=sessions_dir, log_dir=None), make_llm=make_llm)
    yield registry
    await registry.aclose()


CONNECTION = FakeConnection()


async def create(registry: SessionRegistry, workspace: Path, **fields: object) -> str:
    command = SessionCreateCommand.model_validate({"workspace": str(workspace), **fields})
    return (await registry.create(command, CONNECTION)).session_id


async def error_code(call: Awaitable[Any]) -> int:
    with pytest.raises(RpcError) as caught:
        await call
    return caught.value.code


# ---- session.create ----


async def test_create_an_echo_session(
    registry: SessionRegistry, workspace: Path, sessions_dir: Path
) -> None:
    command = SessionCreateCommand(workspace=str(workspace))

    result = await registry.create(command, CONNECTION)

    assert result.session_id.startswith("s-")
    assert result.workspace == str(workspace.resolve())
    assert result.llm_name == "fake LLM"
    assert result.session_file is not None
    assert Path(result.session_file).parent == sessions_dir
    assert result.session_id in Path(result.session_file).name


async def test_session_ids_are_unique(registry: SessionRegistry, workspace: Path) -> None:
    ids = {await create(registry, workspace) for _ in range(5)}
    assert len(ids) == 5


async def test_record_false_writes_no_session_file(
    registry: SessionRegistry, workspace: Path, sessions_dir: Path
) -> None:
    result = await registry.create(
        SessionCreateCommand(workspace=str(workspace), record=False), CONNECTION
    )
    assert result.session_file is None
    assert not sessions_dir.exists()


async def test_no_session_dir_writes_no_session_file(workspace: Path) -> None:
    registry = SessionRegistry(Config(session_dir=None, log_dir=None))
    result = await registry.create(SessionCreateCommand(workspace=str(workspace)), CONNECTION)
    assert result.session_file is None
    await registry.aclose()


async def test_nim_without_a_key_is_llm_unavailable(
    registry: SessionRegistry, workspace: Path
) -> None:
    command = SessionCreateCommand(workspace=str(workspace), llm="nim")

    with pytest.raises(RpcError) as caught:
        await registry.create(command, CONNECTION)

    assert caught.value.code == LLM_UNAVAILABLE
    assert "NVIDIA_API_KEY" in caught.value.message


async def test_nim_with_a_key_names_its_model(workspace: Path) -> None:
    config = Config(session_dir=None, log_dir=None, nim_api_key=SecretStr("k"))
    registry = SessionRegistry(config)

    default = await registry.create(
        SessionCreateCommand(workspace=str(workspace), llm="nim"), CONNECTION
    )
    chosen = await registry.create(
        SessionCreateCommand(workspace=str(workspace), llm="nim", model="some/model"), CONNECTION
    )

    assert default.llm_name == f"NIM {config.nim_model}"
    assert chosen.llm_name == "NIM some/model"
    await registry.aclose()


@pytest.mark.parametrize(
    "where",
    [
        pytest.param("relative/path", id="relative"),
        pytest.param("/no/such/dir", id="missing"),
        pytest.param("README.md", id="a-file"),
    ],
)
async def test_a_bad_workspace_is_invalid_params(
    registry: SessionRegistry, workspace: Path, where: str
) -> None:
    path = str(workspace / where) if where == "README.md" else where
    command = SessionCreateCommand(workspace=path)

    with pytest.raises(RpcError) as caught:
        await registry.create(command, CONNECTION)

    assert caught.value.code == INVALID_PARAMS
    assert isinstance(caught.value.data, dict)
    assert caught.value.data["workspace"] == path


# ---- unknown sessions ----

UNKNOWN: list[Callable[[SessionRegistry], Awaitable[Any]]] = [
    lambda r: r.subscribe(SessionSubscribeCommand(session_id="s-x"), CONNECTION),
    lambda r: r.unsubscribe(SessionUnsubscribeCommand(session_id="s-x"), CONNECTION),
    lambda r: r.start_turn(TurnStartCommand(session_id="s-x", text="hi"), CONNECTION),
    lambda r: r.cancel_turn(TurnCancelCommand(session_id="s-x"), CONNECTION),
    lambda r: r.close(SessionCloseCommand(session_id="s-x"), CONNECTION),
]


@pytest.mark.parametrize(
    "call", UNKNOWN, ids=["subscribe", "unsubscribe", "turn-start", "turn-cancel", "close"]
)
async def test_an_unknown_session_is_session_not_found(
    registry: SessionRegistry, call: Callable[[SessionRegistry], Awaitable[Any]]
) -> None:
    assert await error_code(call(registry)) == SESSION_NOT_FOUND


# ---- turns and their events ----


async def test_a_turn_reaches_the_subscribed_connection(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id = await create(registry, workspace)
    connection = FakeConnection()

    subscribed = await registry.subscribe(
        SessionSubscribeCommand(session_id=session_id), connection
    )
    started = await registry.start_turn(
        TurnStartCommand(session_id=session_id, text="How long is README.md?"), connection
    )
    await connection.until("turn.finished")

    assert (subscribed.last_seq, subscribed.turn_running, subscribed.replay_from) == (
        1,  # session.started
        False,
        None,
    )
    assert started.turn == 1
    assert connection.kinds == [
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "tool.finished",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    assert set(connection.subscriptions) == {session_id}


async def test_max_steps_reaches_the_runner(registry: SessionRegistry, workspace: Path) -> None:
    session_id = await create(registry, workspace, max_steps=1)
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)

    # Echo needs two calls for a file question; one is all it gets.
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="README.md"), connection)
    await connection.until("turn.failed")


async def test_hare_max_steps_is_the_default(sessions_dir: Path, workspace: Path) -> None:
    registry = SessionRegistry(Config(session_dir=sessions_dir, log_dir=None, max_steps=1))
    try:
        session_id = await create(registry, workspace)
        connection = FakeConnection()
        await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
        await registry.start_turn(
            TurnStartCommand(session_id=session_id, text="README.md"), connection
        )
        await connection.until("turn.failed")  # Echo needs two calls for a file question
    finally:
        await registry.aclose()


async def test_max_steps_given_beats_hare_max_steps(sessions_dir: Path, workspace: Path) -> None:
    registry = SessionRegistry(Config(session_dir=sessions_dir, log_dir=None, max_steps=1))
    try:
        session_id = await create(registry, workspace, max_steps=2)
        connection = FakeConnection()
        await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
        await registry.start_turn(
            TurnStartCommand(session_id=session_id, text="README.md"), connection
        )
        await connection.until("turn.finished")
    finally:
        await registry.aclose()


async def test_subscribing_late_can_replay_the_turn(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id = await create(registry, workspace)
    first = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), first)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hello"), first)
    await first.until("turn.finished")

    late = FakeConnection()
    result = await registry.subscribe(
        SessionSubscribeCommand(session_id=session_id, since_seq=0), late
    )

    assert (result.last_seq, result.replay_from) == (5, 1)
    assert late.kinds[0] == "session.started"
    assert late.records[1:] == first.records


async def test_one_turn_at_a_time(hanging: SessionRegistry, workspace: Path) -> None:
    session_id = await create(hanging, workspace)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="first"), CONNECTION)

    code = await error_code(
        hanging.start_turn(TurnStartCommand(session_id=session_id, text="second"), CONNECTION)
    )

    assert code == TURN_IN_PROGRESS


async def test_subscribe_says_a_turn_is_running(hanging: SessionRegistry, workspace: Path) -> None:
    session_id = await create(hanging, workspace)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)

    result = await hanging.subscribe(
        SessionSubscribeCommand(session_id=session_id), FakeConnection()
    )

    assert result.turn_running


async def test_cancel_stops_the_running_turn(hanging: SessionRegistry, workspace: Path) -> None:
    session_id = await create(hanging, workspace)
    connection = FakeConnection()
    await hanging.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), connection)

    first = await hanging.cancel_turn(TurnCancelCommand(session_id=session_id), connection)
    await connection.until("turn.cancelled")
    second = await hanging.cancel_turn(TurnCancelCommand(session_id=session_id), connection)

    assert (first.cancelled, second.cancelled) == (True, False)


async def test_unsubscribe_drops_the_connections_subscription(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id = await create(registry, workspace)
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)

    await registry.unsubscribe(SessionUnsubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), connection)
    await asyncio.sleep(0.01)

    assert connection.dropped == [session_id]
    assert connection.records == []


# ---- closing ----


async def test_close_cancels_the_turn_closes_the_file_and_forgets_the_session(
    hanging: SessionRegistry, workspace: Path
) -> None:
    created = await hanging.create(SessionCreateCommand(workspace=str(workspace)), CONNECTION)
    session_id = created.session_id
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)

    await hanging.close(SessionCloseCommand(session_id=session_id), CONNECTION)

    assert created.session_file is not None
    records = list(read_records(Path(created.session_file)))
    assert records[-1].event.type == "turn.cancelled"
    code = await error_code(
        hanging.start_turn(TurnStartCommand(session_id=session_id, text="again"), CONNECTION)
    )
    assert code == SESSION_NOT_FOUND


async def test_a_closed_session_is_freed_while_its_watcher_stays_connected(
    workspace: Path,
) -> None:
    """The connection keeps its unsubscribe functions until it ends. They must not keep the
    sessions: a TUI left open would hold the history of every session it ever watched."""
    llms: list[weakref.ref[ScriptedLLM]] = []

    def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
        llm = ScriptedLLM([assistant("done")])
        llms.append(weakref.ref(llm))
        return llm, "scripted LLM"

    registry = SessionRegistry(Config(session_dir=None, log_dir=None), make_llm=make_llm)
    watcher = FakeConnection()
    created = await registry.create(SessionCreateCommand(workspace=str(workspace)), watcher)
    session_id = created.session_id
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), watcher)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), watcher)
    await watcher.until("turn.finished")

    await registry.close(SessionCloseCommand(session_id=session_id), watcher)
    await asyncio.sleep(0)  # the turn task's done callback, still queued, holds the runner
    gc.collect()  # a runner and its bus refer to each other

    assert session_id in watcher.subscriptions  # still held, as a real connection does
    assert [llm() for llm in llms] == [None]
    watcher.subscriptions[session_id]()  # what the connection does when it ends: harmless


async def test_aclose_closes_every_session(hanging: SessionRegistry, workspace: Path) -> None:
    ids = [await create(hanging, workspace) for _ in range(2)]
    connection = FakeConnection()
    for session_id in ids:
        await hanging.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
        await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), connection)

    await hanging.aclose()

    assert connection.kinds.count("turn.cancelled") == 2
    for session_id in ids:
        cancel = hanging.cancel_turn(TurnCancelCommand(session_id=session_id), CONNECTION)
        assert await error_code(cancel) == SESSION_NOT_FOUND


# ---- closing what nobody uses (session_idle_hours) ----

HOUR = 3600.0


class Expiring:
    """A registry with a clock to turn, sessions that expire after 24 hours, and one
    session made over a connection of its own."""

    def __init__(self, make_llm: LLM | None = None, hours: float = 24) -> None:
        self.now = 1000.0
        llm = make_llm or ScriptedLLM([assistant("done") for _ in range(5)])
        self.registry = SessionRegistry(
            Config(session_dir=None, log_dir=None, session_idle_hours=hours),
            make_llm=lambda choice, model, observe: (llm, "fake LLM"),
            clock=lambda: self.now,
        )
        self.creator = FakeConnection()
        self.session_id = ""

    async def create(self, workspace: Path) -> None:
        command = SessionCreateCommand(workspace=str(workspace))
        self.session_id = (await self.registry.create(command, self.creator)).session_id

    async def subscribe(self, connection: FakeConnection) -> None:
        command = SessionSubscribeCommand(session_id=self.session_id)
        await self.registry.subscribe(command, connection)

    async def start_turn(self, connection: FakeConnection) -> None:
        command = TurnStartCommand(session_id=self.session_id, text="hi")
        await self.registry.start_turn(command, connection)

    async def is_there_after(self, hours: float) -> bool:
        self.now += hours * HOUR
        await self.registry.close_unused()
        snapshot = await self.registry.subscribe_overview(CoreSubscribeCommand(), FakeConnection())
        return self.session_id in [s.session_id for s in snapshot.sessions]


@pytest.fixture
async def expiring(workspace: Path) -> AsyncIterator[Expiring]:
    expiring = Expiring()
    await expiring.create(workspace)
    yield expiring
    await expiring.registry.aclose()


async def test_a_session_nobody_uses_is_closed_after_the_limit(expiring: Expiring) -> None:
    watcher = FakeConnection()
    await expiring.registry.subscribe_overview(CoreSubscribeCommand(), watcher)
    expiring.creator.hang_up()

    assert await expiring.is_there_after(hours=23.9)
    assert not await expiring.is_there_after(hours=0.2)
    assert [(kind, id_) for kind, id_, _ in watcher.summaries] == [
        ("session.closed", expiring.session_id)
    ]


async def test_it_stays_while_its_creator_is_connected(expiring: Expiring) -> None:
    """hare tui subscribes to the chosen session only; its others are in use all the same."""
    assert await expiring.is_there_after(hours=1000)

    expiring.creator.hang_up()  # the time starts here
    assert await expiring.is_there_after(hours=23.9)
    assert not await expiring.is_there_after(hours=0.2)


async def test_it_stays_while_anyone_is_subscribed(expiring: Expiring) -> None:
    first, second = FakeConnection(), FakeConnection()
    await expiring.subscribe(first)
    await expiring.subscribe(first)  # again, which replaces the first one
    await expiring.subscribe(second)
    expiring.creator.hang_up()

    assert await expiring.is_there_after(hours=1000)
    first.hang_up()
    assert await expiring.is_there_after(hours=1000)

    command = SessionUnsubscribeCommand(session_id=expiring.session_id)
    await expiring.registry.unsubscribe(command, second)  # still connected, not watching
    assert await expiring.is_there_after(hours=23.9)
    assert not await expiring.is_there_after(hours=0.2)


async def test_coming_back_starts_the_time_again(expiring: Expiring) -> None:
    expiring.creator.hang_up()
    assert await expiring.is_there_after(hours=23)

    visitor = FakeConnection()
    await expiring.subscribe(visitor)
    visitor.hang_up()

    assert await expiring.is_there_after(hours=23)
    assert not await expiring.is_there_after(hours=1.1)


async def test_a_turn_starts_the_time_again(expiring: Expiring) -> None:
    """turn.start needs no subscription."""
    expiring.creator.hang_up()
    assert await expiring.is_there_after(hours=23)

    await expiring.start_turn(FakeConnection())
    await asyncio.sleep(0.01)

    assert await expiring.is_there_after(hours=23)
    assert not await expiring.is_there_after(hours=1.1)


async def test_a_running_turn_keeps_the_session(workspace: Path) -> None:
    expiring = Expiring(HangingLLM())
    await expiring.create(workspace)
    await expiring.start_turn(expiring.creator)
    expiring.creator.hang_up()

    assert await expiring.is_there_after(hours=1000)
    await expiring.registry.cancel_turn(
        TurnCancelCommand(session_id=expiring.session_id), FakeConnection()
    )
    await asyncio.sleep(0.01)

    assert await expiring.is_there_after(hours=23.9)
    assert not await expiring.is_there_after(hours=0.2)


async def test_zero_hours_keeps_every_session(workspace: Path) -> None:
    expiring = Expiring(hours=0)
    await expiring.create(workspace)
    expiring.creator.hang_up()

    assert await expiring.is_there_after(hours=100_000)
    async with asyncio.timeout(1):
        await expiring.registry.close_unused_forever()  # nothing to do: returns at once
    await expiring.registry.aclose()


# ---- the methods it serves ----


def test_it_registers_every_session_turn_and_overview_method(registry: SessionRegistry) -> None:
    table = DispatchTable()

    registry.register(table)

    assert table.methods() == {
        "core.subscribe",
        "core.unsubscribe",
        "session.create",
        "session.resume",
        "session.subscribe",
        "session.unsubscribe",
        "session.close",
        "session.compact",
        "turn.start",
        "turn.cancel",
        "tool.approve",
    }
    assert PLANNED_METHODS == {}


# ---- the overview (core.subscribe) ----


def summary(session_id: str, workspace: Path, **fields: object) -> SessionSummary:
    values: dict[str, object] = {
        "session_id": session_id,
        "workspace": str(workspace.resolve()),
        "llm_name": "fake LLM",
        "state": "idle",
        "turns": 0,
        "last_outcome": None,
        "usage": None,
    }
    return SessionSummary.model_validate(values | fields)


async def watch(registry: SessionRegistry) -> tuple[FakeConnection, list[SessionSummary], int]:
    connection = FakeConnection()
    result = await registry.subscribe_overview(CoreSubscribeCommand(), connection)
    return connection, result.sessions, result.last_seq


async def test_the_overview_of_no_sessions(registry: SessionRegistry) -> None:
    connection, sessions, last_seq = await watch(registry)

    assert (sessions, last_seq) == ([], 0)
    assert set(connection.subscriptions) == {"core"}


async def test_the_snapshot_has_every_session(registry: SessionRegistry, workspace: Path) -> None:
    first = await create(registry, workspace)
    second = await create(registry, workspace)

    _, sessions, last_seq = await watch(registry)

    assert sessions == [summary(first, workspace), summary(second, workspace)]
    assert last_seq == 2  # one session.created each


async def test_a_new_session_is_announced(registry: SessionRegistry, workspace: Path) -> None:
    connection, _, _ = await watch(registry)

    session_id = await create(registry, workspace)

    assert connection.summaries == [("session.created", session_id, summary(session_id, workspace))]
    assert [p.seq for p in connection.overview] == [1]


async def test_a_turn_updates_the_summary_twice(registry: SessionRegistry, workspace: Path) -> None:
    session_id = await create(registry, workspace)
    connection, _, _ = await watch(registry)

    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), connection)
    async with asyncio.timeout(2):
        while len(connection.overview) < 2:
            connection._changed.clear()
            await connection._changed.wait()

    assert connection.summaries == [
        ("session.updated", session_id, summary(session_id, workspace, state="running", turns=1)),
        (
            "session.updated",
            session_id,
            summary(session_id, workspace, turns=1, last_outcome="finished"),
        ),
    ]
    # The overview does not carry the turn itself.
    assert connection.records == []


async def test_the_snapshot_shows_a_running_turn(hanging: SessionRegistry, workspace: Path) -> None:
    session_id = await create(hanging, workspace)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)

    _, sessions, _ = await watch(hanging)

    assert sessions == [
        summary(session_id, workspace, llm_name="hanging LLM", state="running", turns=1)
    ]


async def test_close_ends_the_turn_then_announces_the_close(
    hanging: SessionRegistry, workspace: Path
) -> None:
    session_id = await create(hanging, workspace)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)
    connection, _, _ = await watch(hanging)

    await hanging.close(SessionCloseCommand(session_id=session_id), CONNECTION)

    cancelled = summary(
        session_id, workspace, llm_name="hanging LLM", turns=1, last_outcome="cancelled"
    )
    assert connection.summaries == [
        ("session.updated", session_id, cancelled),
        ("session.closed", session_id, None),
    ]
    assert isinstance(connection.overview[-1].event, SessionClosedEvent)
    _, sessions, _ = await watch(hanging)
    assert sessions == []


async def test_aclose_announces_every_close_and_refuses_new_sessions(
    registry: SessionRegistry, workspace: Path
) -> None:
    ids = [await create(registry, workspace) for _ in range(2)]
    connection, _, _ = await watch(registry)

    await registry.aclose()

    assert sorted(connection.summaries) == sorted(("session.closed", i, None) for i in ids)
    command = SessionCreateCommand(workspace=str(workspace))
    assert await error_code(registry.create(command, CONNECTION)) == INTERNAL_ERROR


async def test_unsubscribe_stops_the_overview(registry: SessionRegistry, workspace: Path) -> None:
    connection, _, _ = await watch(registry)

    await registry.unsubscribe_overview(CoreUnsubscribeCommand(), connection)
    await create(registry, workspace)

    assert connection.dropped == ["core"]
    assert connection.overview == []


async def test_usage_adds_up_over_turns(sessions_dir: Path, workspace: Path) -> None:
    usage = Usage(input_tokens=10, output_tokens=3, reasoning_tokens=1)

    def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
        return ScriptedLLM([assistant("one"), assistant("two")], usage=usage), "scripted"

    registry = SessionRegistry(Config(session_dir=None, log_dir=None), make_llm=make_llm)
    session_id = await create(registry, workspace)
    connection, _, _ = await watch(registry)
    for text in ("first", "second"):
        await registry.start_turn(TurnStartCommand(session_id=session_id, text=text), CONNECTION)
        async with asyncio.timeout(2):
            while (
                connection.summaries[-1][2] is None or connection.summaries[-1][2].state != "idle"
            ):
                connection._changed.clear()
                await connection._changed.wait()

    last = connection.summaries[-1][2]
    assert last is not None
    assert last.usage == TokenUsage(
        input_tokens=20, output_tokens=6, cache_read_tokens=None, reasoning_tokens=2
    )
    await registry.aclose()


# ---- session.compact ----


async def two_turns(registry: SessionRegistry, workspace: Path) -> tuple[str, FakeConnection]:
    connection = FakeConnection()
    session_id = await create(registry, workspace)
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    # The first is longer than a summary and its mark: summarizing it makes room.
    for done, text in enumerate(("first " + "word " * 60, "second"), start=1):
        await registry.start_turn(TurnStartCommand(session_id=session_id, text=text), connection)
        async with asyncio.timeout(2):
            while connection.kinds.count("turn.finished") < done:
                connection._changed.clear()
                await connection._changed.wait()
    return session_id, connection


async def test_compact_summarizes_the_earlier_turns(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id, connection = await two_turns(registry, workspace)

    result = await registry.compact(
        SessionCompactCommand(session_id=session_id, focus="the README"), connection
    )
    await connection.until("history.compacted")

    assert result.turns_summarized == 1
    event = connection.records[-1].event
    assert isinstance(event, HistoryCompacted)
    assert (event.turn, event.focus, event.error) == (None, "the README", None)


async def test_compact_with_one_turn_is_cannot_compact(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id = await run_one_turn(registry, workspace)

    code = await error_code(
        registry.compact(SessionCompactCommand(session_id=session_id), CONNECTION)
    )

    assert code == CANNOT_COMPACT


async def test_compact_with_compaction_off_is_cannot_compact(
    sessions_dir: Path, workspace: Path
) -> None:
    config = Config(session_dir=sessions_dir, log_dir=None, context_tokens=0)
    registry = SessionRegistry(config)
    session_id, _ = await two_turns(registry, workspace)

    with pytest.raises(RpcError) as caught:
        await registry.compact(SessionCompactCommand(session_id=session_id), CONNECTION)

    assert caught.value.code == CANNOT_COMPACT
    assert "HARE_CONTEXT_TOKENS=0" in str(caught.value)
    await registry.aclose()


async def test_compact_during_a_turn_is_turn_in_progress(
    hanging: SessionRegistry, workspace: Path
) -> None:
    session_id = await create(hanging, workspace)
    await hanging.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)

    code = await error_code(
        hanging.compact(SessionCompactCommand(session_id=session_id), CONNECTION)
    )

    assert code == TURN_IN_PROGRESS


async def test_compact_an_unknown_session_is_session_not_found(registry: SessionRegistry) -> None:
    code = await error_code(
        registry.compact(SessionCompactCommand(session_id="s-nope"), CONNECTION)
    )
    assert code == SESSION_NOT_FOUND


class SummaryHangs:
    """Answers turns at once; never answers a summary call."""

    def __init__(self) -> None:
        self.summarizing = asyncio.Event()

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        if system == SUMMARY_PROMPT:
            self.summarizing.set()
            await asyncio.Event().wait()
        validate_history(messages)
        return LLMReply(message=assistant("ok"), stop_reason="end_turn")


async def test_turn_cancel_stops_a_compaction_and_no_turn_starts_meanwhile(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = SummaryHangs()
    registry = SessionRegistry(
        Config(session_dir=sessions_dir, log_dir=None),
        make_llm=lambda choice, model, observe: (llm, "summary hangs"),
    )
    session_id, connection = await two_turns(registry, workspace)
    await registry.compact(SessionCompactCommand(session_id=session_id), connection)
    await llm.summarizing.wait()

    busy = await error_code(
        registry.start_turn(TurnStartCommand(session_id=session_id, text="third"), connection)
    )
    subscribed = await registry.subscribe(
        SessionSubscribeCommand(session_id=session_id), FakeConnection()
    )
    cancelled = await registry.cancel_turn(TurnCancelCommand(session_id=session_id), connection)
    await connection.until("history.compacted")

    assert busy == TURN_IN_PROGRESS
    assert subscribed.turn_running
    assert cancelled.cancelled
    event = connection.records[-1].event
    assert isinstance(event, HistoryCompacted)
    assert event.error == "cancelled"
    await registry.aclose()


async def test_a_compactions_usage_counts_in_the_sessions(
    sessions_dir: Path, workspace: Path
) -> None:
    usage = Usage(input_tokens=10, output_tokens=3)
    llm = ScriptedLLM([assistant("one"), assistant("two"), assistant("S")], usage=usage)
    registry = SessionRegistry(
        Config(session_dir=sessions_dir, log_dir=None),
        make_llm=lambda choice, model, observe: (llm, "scripted"),
    )
    session_id, _ = await two_turns(registry, workspace)
    overview, _, _ = await watch(registry)

    await registry.compact(SessionCompactCommand(session_id=session_id), CONNECTION)
    async with asyncio.timeout(2):
        while not overview.summaries:
            overview._changed.clear()
            await overview._changed.wait()

    last = overview.summaries[-1][2]
    assert last is not None
    assert last.usage == TokenUsage(
        input_tokens=30, output_tokens=9, cache_read_tokens=None, reasoning_tokens=None
    )
    await registry.aclose()


# ---- trace ----


class TraceList:
    def __init__(self) -> None:
        self.entries: list[TraceEntry] = []

    def write(self, entry: TraceEntry) -> None:
        self.entries.append(entry)

    def close(self) -> None:
        pass


async def test_with_a_tracer_a_session_traces_its_events_and_hands_its_llm_an_observer(
    workspace: Path,
) -> None:
    observers: list[object] = []

    def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
        observers.append(observe)
        return ScriptedLLM([assistant("done")]), "scripted LLM"

    writer = TraceList()
    registry = SessionRegistry(
        Config(session_dir=None, log_dir=None), make_llm=make_llm, tracer=Tracer(writer)
    )
    session_id = await create(registry, workspace)
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)
    await connection.until("turn.finished")
    await registry.aclose()

    (observe,) = observers
    assert callable(observe)
    events = [e.record for e in writer.entries if isinstance(e.record, EventRecord)]
    assert [(r.session_id, r.type) for r in events] == [
        (session_id, "session.started"),  # emitted before the trace subscribed: replayed
        (session_id, "turn.started"),
        (session_id, "llm.requested"),
        (session_id, "llm.replied"),
        (session_id, "turn.finished"),
    ]


async def test_without_a_tracer_the_llm_gets_no_observer(workspace: Path) -> None:
    observers: list[object] = []

    def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
        observers.append(observe)
        return ScriptedLLM([]), "scripted LLM"

    registry = SessionRegistry(Config(session_dir=None, log_dir=None), make_llm=make_llm)
    await create(registry, workspace)
    await registry.aclose()

    assert observers == [None]


async def test_a_session_gets_the_tools_of_the_mcp_servers(workspace: Path) -> None:
    server = Path(__file__).parents[2] / "fixtures" / "fake_mcp_server.py"
    hub = McpHub(
        (ServerConfig(name="fake", command=sys.executable, args=(str(server),)),),
        close_grace_s=0.5,
    )
    await asyncio.to_thread(hub.start)
    llm = ScriptedLLM([assistant("done")])
    registry = SessionRegistry(
        Config(session_dir=None, log_dir=None),
        make_llm=lambda choice, model, observe: (llm, "scripted"),
        rules=(Rule("deny", "mcp__fake__crash"),),
        mcp=hub,
    )
    try:
        session_id = await create(registry, workspace)
        connection = FakeConnection()
        await registry.subscribe(
            SessionSubscribeCommand(session_id=session_id, since_seq=0), connection
        )
        await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), CONNECTION)
        await connection.until("turn.finished")
    finally:
        await registry.aclose()
        await asyncio.to_thread(hub.close)

    assert connection.kinds[connection.kinds.index("mcp.loaded") + 1] == "turn.started"
    names = [tool.name for tool in llm.calls[0].tools]
    assert names[-1] == "mcp__fake__structured"
    assert "mcp__fake__echo" in names
    assert "mcp__fake__crash" not in names  # denied whole: not given
    assert MCP_PROMPT in llm.calls[0].system


# ---- the task list (docs/design/tasks.md) ----


def scripted(*script: Message) -> tuple[ScriptedLLM, Callable[..., tuple[LLM | None, str]]]:
    llm = ScriptedLLM(script)
    return llm, lambda choice, model, observe: (llm, "scripted LLM")


async def run_one_turn(registry: SessionRegistry, workspace: Path) -> str:
    connection = FakeConnection()
    session_id = await create(registry, workspace)
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="hi"), connection)
    await connection.until("turn.finished")
    return session_id


async def test_each_session_gets_its_own_task_list(tmp_path: Path, workspace: Path) -> None:
    llm, make_llm = scripted(
        assistant(ToolUseBlock(id="t1", name="task_create", input={"subject": "Plan"})),
        assistant("done"),
    )
    config = Config(
        session_dir=None, log_dir=None, task_dir=tmp_path / "tasks", bash="off", write="off"
    )
    registry = SessionRegistry(config, make_llm=make_llm)
    try:
        session_id = await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()

    (task_file,) = (tmp_path / "tasks").glob("*/1.json")
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}-{session_id}", task_file.parent.name)
    assert json.loads(task_file.read_text())["subject"] == "Plan"
    first = llm.calls[0]
    assert [t.name for t in first.tools] == [
        "read_file",
        "list_dir",
        "task_create",
        "task_get",
        "task_update",
        "task_list",
        "agent",
        "agent_result",
    ]
    assert first.system == system_prompt(tasks=True, subagents=True)


async def test_no_task_dir_means_no_task_tools(workspace: Path) -> None:
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(
        Config(session_dir=None, log_dir=None, task_dir=None, bash="off", write="off"),
        make_llm=make_llm,
    )
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    assert [t.name for t in llm.calls[0].tools] == [
        "read_file",
        "list_dir",
        "agent",
        "agent_result",
    ]
    assert llm.calls[0].system == system_prompt(tasks=False, subagents=True)


async def test_with_subagents_off_a_session_has_no_agent_tools(workspace: Path) -> None:
    llm, make_llm = scripted(assistant("done"))
    config = Config(
        session_dir=None, log_dir=None, task_dir=None, bash="off", write="off", subagents=False
    )
    registry = SessionRegistry(config, make_llm=make_llm)
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    assert [t.name for t in llm.calls[0].tools] == ["read_file", "list_dir"]
    assert llm.calls[0].system == system_prompt(tasks=False)


async def test_a_session_starts_with_the_users_and_its_projects_instructions(
    tmp_path: Path, workspace: Path
) -> None:
    mine = tmp_path / "HARE.md"
    mine.write_text("answer in Traditional Chinese\n")
    (workspace / "HARE.md").write_text("run tests with make verify\n")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(
        Config(session_dir=None, log_dir=None, task_dir=None, bash="off", write="off"),
        make_llm=make_llm,
        instructions=mine,
    )
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    system = llm.calls[0].system
    assert system.startswith(system_prompt(tasks=False, subagents=True) + "\n\n# Instructions")
    assert system.index("Traditional Chinese") < system.index("make verify")


async def test_a_session_with_a_memory_directory_gets_the_memory_tools(
    tmp_path: Path, workspace: Path
) -> None:
    root = tmp_path / "memory"
    (root / "global").mkdir(parents=True)
    (root / "global" / "MEMORY.md").write_text("- preferences.md: short answers\n")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(
        Config(session_dir=None, log_dir=None, task_dir=None, bash="off", write="off"),
        make_llm=make_llm,
        memory_dir=root,
    )
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    first = llm.calls[0]
    assert [t.name for t in first.tools] == [
        "read_file",
        "list_dir",
        "memory_read",
        "memory_write",
        "agent",
        "agent_result",
    ]
    assert "## global/MEMORY.md\n- preferences.md: short answers" in first.system


def add_skill(directory: Path, name: str, description: str = "use it for x") -> None:
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n\nDo it.\n")


def no_files_config() -> Config:
    return Config(session_dir=None, log_dir=None, task_dir=None, bash="off", write="off")


async def test_a_session_with_skills_gets_the_skill_tool_and_the_index(
    tmp_path: Path, workspace: Path
) -> None:
    mine = tmp_path / "skills"
    add_skill(mine, "pdf-report", "for PDFs")
    add_skill(workspace / ".hare" / "skills", "release", "for releases")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(no_files_config(), make_llm=make_llm, skills_dir=mine)
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    first = llm.calls[0]
    assert [t.name for t in first.tools] == [
        "read_file",
        "list_dir",
        "skill",
        "agent",
        "agent_result",
    ]
    assert "- pdf-report (global): for PDFs\n- release (project): for releases" in first.system


async def test_a_session_without_a_skills_dir_has_no_skills_not_even_the_projects(
    workspace: Path,
) -> None:
    add_skill(workspace / ".hare" / "skills", "release")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(no_files_config(), make_llm=make_llm)
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    first = llm.calls[0]
    assert "skill" not in [t.name for t in first.tools]
    assert "# Skills" not in first.system


async def test_a_registry_reads_no_users_skills_unless_told(
    tmp_path: Path, workspace: Path
) -> None:
    # The config names a skills folder that exists, but only hare-core passes it on.
    mine = tmp_path / "skills"
    add_skill(mine, "pdf-report")
    llm, make_llm = scripted(assistant("done"))
    config = no_files_config().model_copy(update={"skills_dir": mine})
    registry = SessionRegistry(config, make_llm=make_llm)
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    assert "pdf-report" not in llm.calls[0].system


async def test_two_workspaces_see_their_own_project_skills(tmp_path: Path, workspace: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    add_skill(workspace / ".hare" / "skills", "release", "this project's")
    add_skill(other / ".hare" / "skills", "deploy", "the other project's")
    llm, make_llm = scripted(assistant("done"), assistant("done"))
    registry = SessionRegistry(no_files_config(), make_llm=make_llm, skills_dir=tmp_path / "skills")
    try:
        await run_one_turn(registry, workspace)
        await run_one_turn(registry, other)
    finally:
        await registry.aclose()
    first, second = llm.calls
    assert "release (project)" in first.system and "deploy" not in first.system
    assert "deploy (project)" in second.system and "release" not in second.system


async def test_a_skill_deny_rule_keeps_the_skill_out_of_the_session(
    tmp_path: Path, workspace: Path
) -> None:
    mine = tmp_path / "skills"
    add_skill(mine, "db-migration")
    add_skill(mine, "pdf-report")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(
        no_files_config(),
        make_llm=make_llm,
        skills_dir=mine,
        rules=parse_rules(deny=["skill(db-migration)"]),
    )
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    system = llm.calls[0].system
    assert "pdf-report" in system and "db-migration" not in system


async def test_a_registry_reads_no_users_instructions_unless_told(
    tmp_path: Path, workspace: Path
) -> None:
    # The config names a HARE.md that exists, but only hare-core passes it on (memory.md 12).
    mine = tmp_path / "HARE.md"
    mine.write_text("answer in Traditional Chinese\n")
    llm, make_llm = scripted(assistant("done"))
    registry = SessionRegistry(
        Config(
            session_dir=None,
            log_dir=None,
            task_dir=None,
            bash="off",
            write="off",
            instructions=mine,
        ),
        make_llm=make_llm,
    )
    try:
        await run_one_turn(registry, workspace)
    finally:
        await registry.aclose()
    assert llm.calls[0].system == system_prompt(tasks=False, subagents=True)


# ---- session.resume ----


class Remembering:
    """An LLM factory whose sessions reply from one script and keep every call."""

    def __init__(self, *replies: Message) -> None:
        self.llm = ScriptedLLM(replies, usage=Usage(input_tokens=5, output_tokens=1))
        self.asked: list[tuple[str, str | None]] = []

    def __call__(self, choice: str, model: str | None, observe: object) -> tuple[LLM, str]:
        self.asked.append((choice, model))
        return self.llm, "scripted LLM"


def resuming(sessions_dir: Path, llm: Remembering, **config: Any) -> SessionRegistry:
    return SessionRegistry(
        Config(session_dir=sessions_dir, log_dir=None, task_dir=None, **config), make_llm=llm
    )


async def one_turn(registry: SessionRegistry, session_id: str, text: str) -> FakeConnection:
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text=text), connection)
    await connection.until("turn.finished")
    return connection


async def resume(registry: SessionRegistry, **fields: object) -> str:
    command = SessionResumeCommand.model_validate(fields)
    return (await registry.resume(command, CONNECTION)).session_id


async def test_a_closed_session_goes_on_from_its_file(sessions_dir: Path, workspace: Path) -> None:
    llm = Remembering(assistant("first answer"), assistant("second answer"))
    first = resuming(sessions_dir, llm)
    session_id = await create(first, workspace, bash="allow")
    await one_turn(first, session_id, "first")
    await first.aclose()  # hare-core stops: the session is gone from memory

    second = resuming(sessions_dir, llm)
    watcher = FakeConnection()
    await second.subscribe_overview(CoreSubscribeCommand(), watcher)
    assert await resume(second, session_id=session_id) == session_id
    connection = await one_turn(second, session_id, "second")
    await second.aclose()

    assert [m.text for m in llm.llm.calls[1].messages] == ["first", "first answer", "second"]
    assert connection.kinds[0] == "turn.started"
    assert connection.records[0].event.turn == 2  # type: ignore[union-attr]
    (path,) = sessions_dir.glob("*.jsonl")  # the same file, appended to
    events = [r.event for r in read_records(path)]
    resumed = events[5]
    assert isinstance(resumed, SessionResumed)
    assert (resumed.session_id, resumed.bash) == (session_id, "allow")  # as recorded
    (_, _, summary) = watcher.summaries[0]
    assert summary is not None
    assert (summary.turns, summary.last_outcome, summary.state) == (1, "finished", "idle")
    assert summary.usage == TokenUsage(input_tokens=5, output_tokens=1)


async def test_a_resumed_session_reads_the_instructions_as_they_are_now(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering(assistant("first answer"), assistant("second answer"))
    (workspace / "HARE.md").write_text("old rule\n")
    first = resuming(sessions_dir, llm)
    session_id = await create(first, workspace)
    await one_turn(first, session_id, "first")
    await first.aclose()

    (workspace / "HARE.md").write_text("new rule\n")
    second = resuming(sessions_dir, llm)
    await resume(second, session_id=session_id)
    await one_turn(second, session_id, "second")
    await second.aclose()

    assert "old rule" in llm.llm.calls[0].system
    assert "new rule" in llm.llm.calls[1].system
    assert "old rule" not in llm.llm.calls[1].system
    # Each opening is followed by what it read: the file as it was then (memory.md 6).
    (path,) = sessions_dir.glob("*.jsonl")
    events = [r.event for r in read_records(path)]
    opened = [n for n, e in enumerate(events) if e.type in ("session.started", "session.resumed")]
    loaded = [e for e in events if isinstance(e, MemoryLoaded)]
    assert [events[n + 1].type for n in opened] == ["memory.loaded", "memory.loaded"]
    assert [s.sha256 for e in loaded for s in e.sources] == [
        hashlib.sha256(b"old rule\n").hexdigest(),
        hashlib.sha256(b"new rule\n").hexdigest(),
    ]


async def test_create_and_resume_say_where_the_session_opened(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering(assistant("answer"))
    first = resuming(sessions_dir, llm)
    created = await first.create(SessionCreateCommand(workspace=str(workspace)), CONNECTION)
    assert created.opened_seq == 1  # session.started is the first record
    await one_turn(first, created.session_id, "hi")
    await first.aclose()

    second = resuming(sessions_dir, llm)
    resumed = await second.resume(SessionResumeCommand(session_id=created.session_id), CONNECTION)
    await second.aclose()
    (path,) = sessions_dir.glob("*.jsonl")
    (opening,) = (r for r in read_records(path) if isinstance(r.event, SessionResumed))
    assert resumed.opened_seq == opening.seq


async def test_a_session_with_no_instructions_records_no_memory_loaded(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering(assistant("answer"))
    registry = resuming(sessions_dir, llm)
    session_id = await create(registry, workspace)
    await one_turn(registry, session_id, "hi")
    await registry.aclose()
    (path,) = sessions_dir.glob("*.jsonl")
    assert "memory.loaded" not in [r.event.type for r in read_records(path)]


async def test_a_resumed_session_reads_the_skills_as_they_are_now(
    sessions_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    mine = tmp_path / "skills"
    add_skill(mine, "pdf-report", "the old way")
    llm = Remembering(assistant("first answer"), assistant("second answer"))

    def registry() -> SessionRegistry:
        config = Config(session_dir=sessions_dir, log_dir=None, task_dir=None)
        return SessionRegistry(config, make_llm=llm, skills_dir=mine)

    first = registry()
    session_id = await create(first, workspace)
    await one_turn(first, session_id, "first")
    await first.aclose()

    (mine / "pdf-report" / "SKILL.md").write_text(
        "---\nname: pdf-report\ndescription: the new way\n---\n\nDo it.\n"
    )
    second = registry()
    await resume(second, session_id=session_id)
    await one_turn(second, session_id, "second")
    await second.aclose()

    assert "the old way" in llm.llm.calls[0].system
    assert "the new way" in llm.llm.calls[1].system
    assert "the old way" not in llm.llm.calls[1].system
    # Each opening is followed by what it found: skills.loaded, after memory.loaded if any.
    (path,) = sessions_dir.glob("*.jsonl")
    events = [r.event for r in read_records(path)]
    opened = [n for n, e in enumerate(events) if e.type in ("session.started", "session.resumed")]
    assert [events[n + 1].type for n in opened] == ["skills.loaded", "skills.loaded"]
    loaded = [e for e in events if isinstance(e, SkillsLoaded)]
    assert [(s.name, s.status) for e in loaded for s in e.sources] == [("pdf-report", "listed")] * 2
    assert loaded[0].sources[0].sha256 != loaded[1].sources[0].sha256


async def test_a_broken_skill_is_recorded_and_the_session_still_starts(
    sessions_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    mine = tmp_path / "skills"
    add_skill(mine, "good")
    (mine / "bad").mkdir()
    (mine / "bad" / "SKILL.md").write_text("no frontmatter\n")
    llm = Remembering(assistant("answer"))
    config = Config(session_dir=sessions_dir, log_dir=None, task_dir=None)
    registry = SessionRegistry(config, make_llm=llm, skills_dir=mine)
    session_id = await create(registry, workspace)
    await one_turn(registry, session_id, "hi")
    await registry.aclose()
    (path,) = sessions_dir.glob("*.jsonl")
    (loaded,) = (r.event for r in read_records(path) if isinstance(r.event, SkillsLoaded))
    assert [(s.name, s.status) for s in loaded.sources] == [("bad", "error"), ("good", "listed")]
    assert "- good (global)" in llm.llm.calls[0].system
    assert "bad" not in llm.llm.calls[0].system


async def test_a_session_with_no_skills_records_no_skills_loaded(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering(assistant("answer"))
    registry = resuming(sessions_dir, llm)
    session_id = await create(registry, workspace)
    await one_turn(registry, session_id, "hi")
    await registry.aclose()
    (path,) = sessions_dir.glob("*.jsonl")
    assert "skills.loaded" not in [r.event.type for r in read_records(path)]


async def test_without_an_id_the_newest_session_not_open_is_resumed(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering()
    registry = resuming(sessions_dir, llm)
    older = await create(registry, workspace)
    newer = await create(registry, workspace)
    await registry.close(SessionCloseCommand(session_id=older), CONNECTION)

    # The newer one is open, so the older one is the newest that can be resumed.
    assert await resume(registry) == older
    assert await error_code(resume(registry)) == SESSION_NOT_FOUND  # both open now
    await registry.close(SessionCloseCommand(session_id=newer), CONNECTION)
    assert await resume(registry) == newer
    await registry.aclose()


async def test_without_an_id_a_session_another_hare_core_has_open_is_skipped(
    sessions_dir: Path, workspace: Path
) -> None:
    # Two hare-cores (two ports) share one session_dir.
    llm = Remembering()
    first, second = resuming(sessions_dir, llm), resuming(sessions_dir, llm)
    older = await create(first, workspace)
    await first.close(SessionCloseCommand(session_id=older), CONNECTION)
    newer = await create(first, workspace)
    (newer_file,) = sessions_dir.glob(f"*-{newer}.jsonl")
    os.utime(newer_file, (time.time() + 5, time.time() + 5))  # newest, whatever the clock

    # The newest is open in the first hare-core: the second goes on with the older one.
    assert await resume(second) == older
    # Now both are open somewhere: nothing is left to resume.
    assert await error_code(resume(second)) == SESSION_NOT_FOUND
    # Asked for by id, it still says the session is open.
    assert await error_code(resume(second, session_id=newer)) == SESSION_OPEN
    await first.aclose()
    await second.aclose()


async def test_the_settings_asked_for_change_the_recorded_ones(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering()
    registry = resuming(sessions_dir, llm, nim_api_key=SecretStr("k"), nim_model="configured")
    session_id = await create(registry, workspace, max_steps=7, write="allow")
    await registry.close(SessionCloseCommand(session_id=session_id), CONNECTION)

    await resume(registry, session_id=session_id, llm="nim", bash="off")
    await registry.aclose()

    assert llm.asked[-1] == ("nim", "configured")
    (path,) = sessions_dir.glob("*.jsonl")
    resumed = [r.event for r in read_records(path)][-1]
    assert isinstance(resumed, SessionResumed)
    assert (resumed.llm, resumed.model, resumed.bash, resumed.write, resumed.max_steps) == (
        "nim",
        "configured",
        "off",
        "allow",
        7,
    )


async def test_an_open_session_is_not_resumed_again(sessions_dir: Path, workspace: Path) -> None:
    registry = resuming(sessions_dir, Remembering())
    session_id = await create(registry, workspace)
    with pytest.raises(RpcError) as caught:
        await resume(registry, session_id=session_id)
    assert (caught.value.code, caught.value.data) == (SESSION_OPEN, {"session_id": session_id})
    await registry.aclose()


@pytest.mark.parametrize("session_id", ["s-nothere", "../s-1", "s-*", "local-123"])
async def test_only_a_session_file_of_session_dir_is_resumed(
    sessions_dir: Path, workspace: Path, session_id: str
) -> None:
    registry = resuming(sessions_dir, Remembering())
    await create(registry, workspace)  # a file, of another session
    assert await error_code(resume(registry, session_id=session_id)) == SESSION_NOT_FOUND
    await registry.aclose()


async def test_a_file_from_before_resuming_is_refused(sessions_dir: Path) -> None:
    sessions_dir.mkdir()
    (sessions_dir / "20261207-160000-s-old.jsonl").write_text(
        '{"seq":1,"at":"2026-12-07T16:00:00+00:00","event":'
        '{"type":"turn.started","turn":1,"text":"hi"}}\n'
    )
    registry = resuming(sessions_dir, Remembering())
    with pytest.raises(RpcError) as caught:
        await resume(registry, session_id="s-old")
    assert caught.value.code == INVALID_PARAMS
    assert "recorded before sessions could be resumed" in str(caught.value.data)
    await registry.aclose()


async def test_without_session_files_nothing_is_resumed(workspace: Path) -> None:
    registry = SessionRegistry(Config(session_dir=None, log_dir=None), make_llm=Remembering())
    assert await error_code(resume(registry, session_id="s-1")) == INVALID_PARAMS
    await registry.aclose()


async def test_a_turn_a_crash_left_open_counts_as_failed(
    sessions_dir: Path, workspace: Path
) -> None:
    registry = resuming(sessions_dir, Remembering())
    session_id = await create(registry, workspace)
    await registry.close(SessionCloseCommand(session_id=session_id), CONNECTION)
    (path,) = sessions_dir.glob("*.jsonl")
    with path.open("a") as file:  # as if hare-core died during the next turn
        file.write(
            Record(seq=2, at=AT, event=TurnStarted(turn=1, text="go")).model_dump_json() + "\n"
        )

    watcher = FakeConnection()
    await registry.subscribe_overview(CoreSubscribeCommand(), watcher)
    await resume(registry, session_id=session_id)
    await registry.aclose()

    (kind, _, summary) = watcher.summaries[0]
    assert kind == "session.created"
    assert summary is not None
    assert (summary.turns, summary.last_outcome, summary.state) == (1, "failed", "idle")
    assert [r.event.type for r in read_records(path)][2:] == ["turn.failed", "session.resumed"]


# ---- a session's summary while subagents run (subagents.md 8.1) ----


def test_the_summary_counts_the_root_s_turns_and_waits_for_any_agent() -> None:
    from typing import cast

    from hare_code.agent.events import (
        AgentEvent,
        ApprovalRequested,
        ApprovalResolved,
        Record,
        TurnCancelled,
        TurnFinished,
        TurnStarted,
    )
    from hare_code.core.sessions import _Session

    session = _Session("s1", None, cast(Any, None), cast(Any, None), cast(Any, None), "/w", "llm")
    states: list[tuple[str, int]] = []

    def seen(event: AgentEvent) -> None:
        session.observe(Record(seq=len(states) + 1, at=AT, event=event))
        states.append((session.summary().state, session.turns))

    asked = ApprovalRequested(turn=1, call_id="t1", tool="bash", command="ls", description="d")
    seen(TurnStarted(turn=1, text="go"))
    seen(TurnStarted(agent="1", turn=4, text="look"))  # not the session's turn
    seen(asked.model_copy(update={"agent": "1"}))
    seen(asked.model_copy(update={"agent": "2"}))  # same call id, another agent
    seen(ApprovalResolved(agent="1", turn=1, call_id="t1", decision="allow", by="c1"))
    seen(TurnCancelled(agent="2", turn=1))  # cancelled while it waited
    seen(TurnFinished(agent="1", turn=1, steps=1))
    seen(TurnFinished(turn=1, steps=2))

    assert states == [
        ("running", 1),
        ("running", 1),
        ("waiting", 1),
        ("waiting", 1),
        ("waiting", 1),  # 2 still waits
        ("running", 1),
        ("running", 1),
        ("idle", 1),
    ]
    assert session.last_outcome == "finished"


# ---- subagents (docs/design/subagents.md 9) ----


def hand_off(id: str, role: str, prompt: str) -> Message:
    return assistant(
        ToolUseBlock(
            id=id, name="agent", input={"role": role, "description": role, "prompt": prompt}
        )
    )


async def root_turn(registry: SessionRegistry, session_id: str, text: str) -> FakeConnection:
    """One turn, to the root's own turn.finished: a subagent's comes first."""
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text=text), connection)
    async with asyncio.timeout(2):
        while not any(
            isinstance(r.event, TurnFinished) and r.event.agent is None for r in connection.records
        ):
            await asyncio.sleep(0.01)
    return connection


async def test_a_session_hands_work_to_a_subagent_and_resumes_after_it(
    sessions_dir: Path, workspace: Path
) -> None:
    llm = Remembering(
        hand_off("t1", "planner", "Look around"),
        assistant("the plan"),  # the planner
        assistant("planned"),
        hand_off("t2", "reviewer", "Review it"),
        assistant("no findings"),  # the reviewer
        assistant("reviewed"),
    )
    first = resuming(sessions_dir, llm, bash="off")
    session_id = await create(first, workspace)
    connection = await root_turn(first, session_id, "plan it")
    await first.aclose()

    events = [r.event for r in connection.records]
    [started] = [e for e in events if isinstance(e, SubagentStarted)]
    assert (started.id, started.role, started.tools) == ("1", "planner", ("read_file", "list_dir"))
    assert [e.turn for e in events if isinstance(e, TurnStarted) and e.agent == "1"] == [1]
    [finished] = [e for e in events if isinstance(e, SubagentFinished)]
    assert (finished.outcome, finished.result) == ("finished", "the plan")
    planner = llm.llm.calls[1]
    assert [m.text for m in planner.messages] == ["Look around"]  # nothing of the root's

    second = resuming(sessions_dir, llm, bash="off")
    await resume(second, session_id=session_id)
    connection = await root_turn(second, session_id, "review it")
    await second.aclose()

    [started] = [r.event for r in connection.records if isinstance(r.event, SubagentStarted)]
    assert started.id == "2"  # numbered after the one in the file
    replies = [r.event for r in connection.records if isinstance(r.event, LLMReplied)]
    assert [(e.agent, e.message.text) for e in replies] == [
        (None, ""),
        ("2", "no findings"),
        (None, "reviewed"),
    ]


# ---- turn.start with a skill (skills.md 6.2)


def skilled(sessions_dir: Path, llm: Remembering, skills_dir: Path) -> SessionRegistry:
    config = Config(session_dir=sessions_dir, log_dir=None, task_dir=None)
    return SessionRegistry(config, make_llm=llm, skills_dir=skills_dir)


async def test_a_turn_that_asks_for_a_skill_sends_the_model_the_skill(
    sessions_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    add_skill(tmp_path / "skills", "release")
    llm = Remembering(assistant("done"))
    registry = skilled(sessions_dir, llm, tmp_path / "skills")
    session_id = await create(registry, workspace)
    connection = FakeConnection()
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    command = TurnStartCommand(session_id=session_id, text=" v1.2 ", skill="release")
    await registry.start_turn(command, connection)
    await connection.until("turn.finished")
    await registry.aclose()

    sent = repr(llm.llm.calls[0].messages)
    assert "Do it." in sent and "v1.2" in sent  # the skill's body, then the user's words
    (started,) = (r.event for r in connection.records if r.event.type == "turn.started")
    assert isinstance(started, TurnStarted)
    assert (started.skill, started.typed) == ("release", "v1.2")
    assert "Do it." in started.text  # what the model was sent, which a resume rebuilds from


async def test_a_skill_the_session_does_not_have_is_refused_and_starts_no_turn(
    sessions_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    add_skill(tmp_path / "skills", "release")
    llm = Remembering(assistant("done"))
    registry = skilled(sessions_dir, llm, tmp_path / "skills")
    session_id = await create(registry, workspace)
    connection = FakeConnection()
    command = TurnStartCommand(session_id=session_id, text="", skill="nope")
    with pytest.raises(RpcError) as caught:
        await registry.start_turn(command, connection)
    assert caught.value.code == INVALID_PARAMS
    assert isinstance(caught.value.data, dict) and "no skill named 'nope'" in str(
        caught.value.data["error"]
    )
    # Nothing started: the next turn is turn 1.
    started = await registry.start_turn(
        TurnStartCommand(session_id=session_id, text="hi"), connection
    )
    assert started.turn == 1
    await registry.aclose()


async def test_a_resumed_session_remembers_the_skill_it_was_asked_for(
    sessions_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    add_skill(tmp_path / "skills", "release")
    llm = Remembering(assistant("first"), assistant("second"))
    first = skilled(sessions_dir, llm, tmp_path / "skills")
    session_id = await create(first, workspace)
    connection = FakeConnection()
    await first.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await first.start_turn(
        TurnStartCommand(session_id=session_id, text="", skill="release"), connection
    )
    await connection.until("turn.finished")
    await first.aclose()

    second = skilled(sessions_dir, llm, tmp_path / "skills")
    await resume(second, session_id=session_id)
    await one_turn(second, session_id, "and then?")
    await second.aclose()
    assert "Do it." in repr(llm.llm.calls[1].messages)  # the skill is still in the history

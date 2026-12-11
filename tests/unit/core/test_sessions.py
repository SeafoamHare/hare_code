"""SessionRegistry: hare-core's sessions behind the session.* and turn.* methods."""

import asyncio
import gc
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from hare_code.agent.events import Record
from hare_code.agent.llm import LLM, LLMReply, ScriptedLLM, Usage
from hare_code.agent.messages import Message, assistant, validate_history
from hare_code.agent.recorder import read_records
from hare_code.agent.tools import ToolSpec
from hare_code.config import Config
from hare_code.core.dispatch import DispatchTable, RpcError
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    PLANNED_METHODS,
    CoreSubscribeCommand,
    CoreUnsubscribeCommand,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    TurnCancelCommand,
    TurnStartCommand,
)
from hare_code.protocol.common import SessionSummary, TokenUsage
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    LLM_UNAVAILABLE,
    SESSION_NOT_FOUND,
    TURN_IN_PROGRESS,
)
from hare_code.protocol.events import (
    EventParams,
    SessionClosedEvent,
)


class FakeConnection:
    """Collects what a subscription sends, and the subscriptions it holds."""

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
        self.subscriptions[key] = unsubscribe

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

    def make_llm(choice: str, model: str | None) -> tuple[LLM | None, str]:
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
        0,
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

    assert (result.last_seq, result.replay_from) == (4, 1)
    assert late.records == first.records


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

    def make_llm(choice: str, model: str | None) -> tuple[LLM | None, str]:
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


# ---- the methods it serves ----


def test_it_registers_every_session_turn_and_overview_method(registry: SessionRegistry) -> None:
    table = DispatchTable()

    registry.register(table)

    assert table.methods() == {
        "core.subscribe",
        "core.unsubscribe",
        "session.create",
        "session.subscribe",
        "session.unsubscribe",
        "session.close",
        "turn.start",
        "turn.cancel",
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

    def make_llm(choice: str, model: str | None) -> tuple[LLM | None, str]:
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

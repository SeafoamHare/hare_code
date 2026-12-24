"""Whose a session is, and what others see of it: nothing (ADR 0014)."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.events import Record, SessionResumed, SessionStarted
from hare_code.agent.llm import LLM
from hare_code.agent.messages import Message, TextBlock, ToolUseBlock, assistant
from hare_code.agent.recorder import read_records
from hare_code.config import Config
from hare_code.core.dispatch import RpcError
from hare_code.core.sessions import SessionRegistry
from hare_code.core.workspaces import Cloned, GitCloner, RepoSpec
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    SessionCloseCommand,
    SessionCompactCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    ToolApproveCommand,
    TurnCancelCommand,
    TurnStartCommand,
)
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    SESSION_NOT_FOUND,
    SESSION_OPEN,
    JsonRpcResponse,
)
from hare_code.protocol.events import EventParams

REPO = {"url": "https://example.com/r.git"}


class Connection:
    """A WebSocket connection that showed `owner`'s token; None: a TCP one."""

    def __init__(self, owner: str | None) -> None:
        self.name = "c1"
        self.owner = owner
        self.remote = owner is not None
        self.records: list[Record] = []
        self.overview: list[EventParams] = []
        self._changed = asyncio.Event()

    def follow(self, session_id: str) -> Callable[[Record], None]:
        def forward(record: Record) -> None:
            self.records.append(record)
            self._changed.set()

        return forward

    def send_event(self, params: EventParams) -> None:
        self.overview.append(params)

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        pass

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        raise NotImplementedError

    def drop_subscription(self, key: str) -> bool:
        return False

    async def until(self, kind: str) -> None:
        async with asyncio.timeout(2):
            while kind not in [r.event.type for r in self.records]:
                self._changed.clear()
                await self._changed.wait()


class DirectoryCloner(GitCloner):
    """Makes <root>/<session id>/repo and nothing else."""

    async def clone(self, session_id: str, repo: RepoSpec) -> Cloned:
        path = self.home(session_id) / "repo"
        path.mkdir(parents=True)
        return Cloned(path, "0" * 40)


class AsksForBash:
    """Calls bash once in each turn, and remembers the system prompts it was given."""

    def __init__(self) -> None:
        self.systems: list[str] = []

    async def complete(self, *, system: str, messages: Any, tools: Any) -> Any:
        from hare_code.agent.llm import LLMReply

        self.systems.append(system)
        asked = any(isinstance(block, ToolUseBlock) for m in messages[-2:] for block in m.content)
        reply: Message = (
            assistant(TextBlock(text="done"))
            if asked
            else assistant(
                ToolUseBlock(id="t1", name="bash", input={"command": "ls", "description": "d"})
            )
        )
        return LLMReply(message=reply, stop_reason="end_turn" if asked else "tool_use")


@pytest.fixture
def amy() -> Connection:
    return Connection("amy")


@pytest.fixture
def bob() -> Connection:
    return Connection("bob")


@pytest.fixture
def admin() -> Connection:
    return Connection(None)


@pytest.fixture
def llm() -> AsksForBash:
    return AsksForBash()


@pytest.fixture
def make_registry(tmp_path: Path, llm: AsksForBash) -> Callable[[], SessionRegistry]:
    """Each is hare-core started anew on the same directories."""

    def make() -> SessionRegistry:
        config = Config(
            session_dir=tmp_path / "sessions",
            log_dir=None,
            task_dir=None,
            clone_dir=tmp_path / "clones",
        )

        def make_llm(choice: str, model: str | None, observe: object) -> tuple[LLM | None, str]:
            return llm, "scripted LLM"

        return SessionRegistry(
            config,
            make_llm=make_llm,
            cloner=DirectoryCloner(tmp_path / "clones", 5.0),
            memory_dir=tmp_path / "memory",
        )

    return make


@pytest.fixture
async def registry(make_registry: Callable[[], SessionRegistry]) -> AsyncIterator[SessionRegistry]:
    registry = make_registry()
    yield registry
    await registry.aclose()


async def create(registry: SessionRegistry, connection: Connection) -> SessionCreatedResult:
    command = SessionCreateCommand.model_validate({"repo": REPO})
    return await registry.create(command, connection)


async def refusal(call: Awaitable[Any]) -> RpcError:
    with pytest.raises(RpcError) as caught:
        await call
    return caught.value


def openings(created: SessionCreatedResult) -> list[SessionStarted | SessionResumed]:
    assert created.session_file is not None
    return [
        r.event
        for r in read_records(Path(created.session_file))
        if isinstance(r.event, SessionStarted | SessionResumed)
    ]


# ---- every method that names a session ----

CALLS: dict[str, Callable[[SessionRegistry, str, Connection], Awaitable[Any]]] = {
    "subscribe": lambda r, s, c: r.subscribe(SessionSubscribeCommand(session_id=s), c),
    "unsubscribe": lambda r, s, c: r.unsubscribe(SessionUnsubscribeCommand(session_id=s), c),
    "turn.start": lambda r, s, c: r.start_turn(TurnStartCommand(session_id=s, text="hi"), c),
    "turn.cancel": lambda r, s, c: r.cancel_turn(TurnCancelCommand(session_id=s), c),
    "compact": lambda r, s, c: r.compact(SessionCompactCommand(session_id=s), c),
    "approve": lambda r, s, c: r.approve(
        ToolApproveCommand(session_id=s, call_id="t1", decision="allow"), c
    ),
    "close": lambda r, s, c: r.close(SessionCloseCommand(session_id=s), c),
    "resume": lambda r, s, c: r.resume(SessionResumeCommand(session_id=s), c),
}


@pytest.mark.parametrize("method", CALLS)
@pytest.mark.parametrize("whose", ["amy", None], ids=["another-s", "created-over-tcp"])
async def test_a_session_of_someone_else_is_as_if_it_did_not_exist(
    registry: SessionRegistry, bob: Connection, method: str, whose: str | None
) -> None:
    session_id = (await create(registry, Connection(whose))).session_id
    missing = "s-00000000"

    refused = await refusal(CALLS[method](registry, session_id, bob))
    unknown = await refusal(CALLS[method](registry, missing, bob))

    assert refused.code == unknown.code == SESSION_NOT_FOUND
    assert refused.message == unknown.message
    assert json.dumps(refused.data).replace(session_id, missing) == json.dumps(unknown.data)
    # Nothing happened to it: whoever it belongs to still has it, idle.
    overview = await registry.subscribe_overview(CoreSubscribeCommand(), Connection(whose))
    assert [(s.session_id, s.state) for s in overview.sessions] == [(session_id, "idle")]


async def test_only_the_owner_answers_an_approval(
    registry: SessionRegistry, amy: Connection, bob: Connection
) -> None:
    session_id = (await create(registry, amy)).session_id
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), amy)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="go"), amy)
    await amy.until("approval.requested")

    assert (await refusal(CALLS["approve"](registry, session_id, bob))).code == SESSION_NOT_FOUND
    assert "approval.resolved" not in [r.event.type for r in amy.records]

    answered = await registry.approve(
        ToolApproveCommand(session_id=session_id, call_id="t1", decision="deny"), amy
    )
    assert answered.accepted
    await amy.until("turn.finished")


async def test_another_connection_of_the_same_owner_reaches_it(
    registry: SessionRegistry, amy: Connection
) -> None:
    session_id = (await create(registry, amy)).session_id

    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), Connection("amy"))


async def test_a_local_connection_reaches_every_session(
    registry: SessionRegistry, amy: Connection, bob: Connection, admin: Connection
) -> None:
    ids = [(await create(registry, c)).session_id for c in (amy, bob, admin)]

    overview = await registry.subscribe_overview(CoreSubscribeCommand(), admin)

    assert [s.session_id for s in overview.sessions] == ids
    for session_id in ids:
        await registry.close(SessionCloseCommand(session_id=session_id), admin)
    assert [(p.event.type, p.session_id) for p in admin.overview] == [
        ("session.closed", session_id) for session_id in ids
    ]


# ---- the overview ----


async def test_the_overview_has_ones_own_sessions_and_no_gap_for_others(
    registry: SessionRegistry, amy: Connection, bob: Connection
) -> None:
    first = (await create(registry, amy)).session_id
    await create(registry, bob)
    snapshot = await registry.subscribe_overview(CoreSubscribeCommand(), amy)
    await registry.subscribe_overview(CoreSubscribeCommand(), bob)

    await create(registry, bob)
    second = (await create(registry, amy)).session_id
    await registry.close(SessionCloseCommand(session_id=first), amy)

    assert ([s.session_id for s in snapshot.sessions], snapshot.last_seq) == ([first], 1)
    assert [(p.seq, p.event.type, p.session_id) for p in amy.overview] == [
        (2, "session.created", second),
        (3, "session.closed", first),
    ]
    assert {p.session_id for p in bob.overview}.isdisjoint({first, second})


# ---- the session file, and resuming ----


async def test_the_owner_is_recorded_and_survives_a_restart(
    make_registry: Callable[[], SessionRegistry], amy: Connection, bob: Connection
) -> None:
    before = make_registry()
    created = await create(before, amy)
    await before.aclose()
    after = make_registry()

    refused = await refusal(CALLS["resume"](after, created.session_id, bob))
    resumed = await after.resume(SessionResumeCommand(session_id=created.session_id), amy)
    await after.aclose()

    assert refused.code == SESSION_NOT_FOUND
    assert resumed.session_id == created.session_id
    assert [(type(e), e.owner) for e in openings(created)] == [
        (SessionStarted, "amy"),
        (SessionResumed, "amy"),
    ]


async def test_resumed_over_tcp_it_stays_its_owner_s(
    make_registry: Callable[[], SessionRegistry],
    amy: Connection,
    bob: Connection,
    admin: Connection,
) -> None:
    before = make_registry()
    created = await create(before, amy)
    await before.aclose()
    after = make_registry()

    await after.resume(SessionResumeCommand(session_id=created.session_id), admin)

    assert openings(created)[-1].owner == "amy"
    await after.subscribe(SessionSubscribeCommand(session_id=created.session_id), amy)
    assert (await refusal(CALLS["subscribe"](after, created.session_id, bob))).code == (
        SESSION_NOT_FOUND
    )
    # Its owner is told it is open; anyone else, that there is none (test above).
    assert (await refusal(CALLS["resume"](after, created.session_id, amy))).code == SESSION_OPEN
    await after.aclose()


async def test_without_an_id_the_newest_of_ones_own_is_resumed(
    make_registry: Callable[[], SessionRegistry], amy: Connection, bob: Connection
) -> None:
    before = make_registry()
    mine = await create(before, amy)
    await create(before, bob)  # newer
    await before.aclose()
    after = make_registry()

    resumed = await after.resume(SessionResumeCommand(), amy)
    nothing_left = await refusal(after.resume(SessionResumeCommand(), amy))
    await after.aclose()

    assert resumed.session_id == mine.session_id
    assert nothing_left.code == SESSION_NOT_FOUND


async def test_a_session_file_from_before_owners_is_resumed_over_tcp_only(
    make_registry: Callable[[], SessionRegistry], amy: Connection, admin: Connection
) -> None:
    before = make_registry()
    created = await create(before, amy)
    await before.aclose()
    assert created.session_file is not None
    path = Path(created.session_file)
    first, *rest = path.read_text().splitlines()
    record = json.loads(first)
    del record["event"]["owner"]
    path.write_text("\n".join([json.dumps(record), *rest]) + "\n")
    after = make_registry()

    assert (await refusal(CALLS["resume"](after, created.session_id, amy))).code == (
        SESSION_NOT_FOUND
    )
    resumed = await after.resume(SessionResumeCommand(session_id=created.session_id), admin)
    await after.aclose()

    assert resumed.session_id == created.session_id


async def test_a_damaged_file_of_someone_else_is_not_told_apart(
    make_registry: Callable[[], SessionRegistry], amy: Connection, bob: Connection
) -> None:
    before = make_registry()
    created = await create(before, amy)
    await before.aclose()
    assert created.session_file is not None
    path = Path(created.session_file)
    path.write_text(path.read_text() + "not json\n{}\n")
    after = make_registry()

    refused = await refusal(CALLS["resume"](after, created.session_id, bob))
    await after.aclose()

    assert refused.code == SESSION_NOT_FOUND


# ---- memory ----


def remember(directory: Path, text: str) -> None:
    (directory / "global").mkdir(parents=True)
    (directory / "global" / "MEMORY.md").write_text(text)


async def system_prompt_of(
    registry: SessionRegistry, llm: AsksForBash, session_id: str, connection: Connection
) -> str:
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), connection)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="go"), connection)
    await connection.until("approval.requested")
    return llm.systems[-1]


async def test_global_memory_reaches_only_its_owner_s_system_prompt(
    registry: SessionRegistry,
    llm: AsksForBash,
    tmp_path: Path,
    amy: Connection,
    bob: Connection,
    admin: Connection,
) -> None:
    remember(tmp_path / "memory", "- the admin's note")
    remember(tmp_path / "memory/owners/amy", "- amy's note")
    remember(tmp_path / "memory/owners/bob", "- bob's note")
    notes = {"amy": "amy's note", "bob": "bob's note", None: "the admin's note"}

    for connection in (amy, bob, admin):
        session_id = (await create(registry, connection)).session_id
        prompt = await system_prompt_of(registry, llm, session_id, connection)
        assert [note for note in notes.values() if note in prompt] == [notes[connection.owner]]


async def test_resumed_over_tcp_it_keeps_its_owner_s_memory(
    make_registry: Callable[[], SessionRegistry],
    llm: AsksForBash,
    tmp_path: Path,
    amy: Connection,
    admin: Connection,
) -> None:
    remember(tmp_path / "memory", "- the admin's note")
    remember(tmp_path / "memory/owners/amy", "- amy's note")
    before = make_registry()
    session_id = (await create(before, amy)).session_id
    await before.aclose()
    after = make_registry()
    await after.resume(SessionResumeCommand(session_id=session_id), admin)

    prompt = await system_prompt_of(after, llm, session_id, admin)
    await after.aclose()

    assert "amy's note" in prompt
    assert "the admin's note" not in prompt


async def test_an_owner_that_is_no_name_never_becomes_a_path(
    make_registry: Callable[[], SessionRegistry], amy: Connection, admin: Connection
) -> None:
    """Only a session file changed by hand has one."""
    before = make_registry()
    created = await create(before, amy)
    await before.aclose()
    assert created.session_file is not None
    path = Path(created.session_file)
    path.write_text(path.read_text().replace('"owner":"amy"', '"owner":"../../amy"'))
    after = make_registry()

    refused = await refusal(CALLS["resume"](after, created.session_id, admin))
    await after.aclose()

    assert refused.code == INTERNAL_ERROR

"""Approvals in hare-core: PendingApprovals on its own, then tool.approve through a session.

No command runs here: every bash call is denied, times out or is cancelled before it would
start a process. Approved commands that really run are in tests/integration/core/test_bash.py.
"""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.events import ApprovalRequested, ApprovalResolved, Record, ToolFinished
from hare_code.agent.llm import LLM, ScriptedLLM
from hare_code.agent.messages import Message, ToolUseBlock, assistant
from hare_code.agent_setup import BASH_PROMPT
from hare_code.config import Config
from hare_code.core.approvals import PendingApprovals
from hare_code.core.dispatch import RpcError
from hare_code.core.sessions import SessionRegistry
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    SessionCreateCommand,
    SessionSubscribeCommand,
    ToolApproveCommand,
    TurnCancelCommand,
    TurnStartCommand,
)
from hare_code.protocol.envelope import SESSION_NOT_FOUND, JsonRpcResponse

REQUEST = ApprovalRequest(1, "t1", "bash", "ls", "list")


# ---- PendingApprovals ----


async def test_the_first_answer_counts() -> None:
    approvals = PendingApprovals(timeout_s=5)
    waiting = asyncio.create_task(approvals.ask(REQUEST))
    await asyncio.sleep(0)
    assert approvals.waiting == {(None, "t1")}
    assert approvals.answer("t1", Approval("allow", by="c1"))
    assert not approvals.answer("t1", Approval("deny", by="c2"))
    assert await waiting == Approval("allow", by="c1")
    assert approvals.waiting == frozenset()


async def test_an_answer_for_nothing_is_not_accepted() -> None:
    assert not PendingApprovals(timeout_s=5).answer("t9", Approval("allow", by="c1"))


async def test_calls_of_two_agents_with_one_id_are_two_calls() -> None:
    """Each agent's LLM picks its own ids (docs/design/subagents.md 8.1)."""
    approvals = PendingApprovals(timeout_s=5)
    root = asyncio.create_task(approvals.ask(REQUEST))
    child = asyncio.create_task(approvals.ask(replace(REQUEST, agent="1.2")))
    await asyncio.sleep(0)
    assert approvals.waiting == {(None, "t1"), ("1.2", "t1")}

    assert approvals.answer("t1", Approval("deny", by="c1"), agent="1.2")
    assert not approvals.answer("t1", Approval("deny", by="c1"), agent="1")
    assert approvals.waiting == {(None, "t1")}
    assert approvals.answer("t1", Approval("allow", by="c2"))

    assert await child == Approval("deny", by="c1")
    assert await root == Approval("allow", by="c2")


async def test_nobody_answering_is_a_deny() -> None:
    approvals = PendingApprovals(timeout_s=0.05)
    got = await approvals.ask(REQUEST)
    assert got == Approval("deny", by="timeout", reason="no one approved it within 0.05s")
    assert approvals.waiting == frozenset()


async def test_a_cancelled_wait_leaves_nothing_behind() -> None:
    approvals = PendingApprovals(timeout_s=5)
    waiting = asyncio.create_task(approvals.ask(REQUEST))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert approvals.waiting == frozenset()
    assert not approvals.answer("t1", Approval("allow", by="c1"))


@pytest.mark.parametrize(("seconds", "span"), [(600, "10m"), (7200, "2h"), (90, "90s")])
def test_the_timeout_reads_naturally(seconds: float, span: str) -> None:
    from hare_code.core.approvals import _span

    assert _span(seconds) == span


# ---- through a session ----


class Connection:
    """What a client sees of one session, and of the overview."""

    remote = False
    owner: str | None = None

    def __init__(self, name: str = "c1") -> None:
        self.name = name
        self.records: list[Record] = []
        self.states: list[str] = []
        self.subscriptions: dict[str, Callable[[], None]] = {}
        self._changed = asyncio.Event()

    def follow(self, session_id: str) -> Callable[[Record], None]:
        def handler(record: Record) -> None:
            self.records.append(record)
            self._changed.set()

        return handler

    def send_event(self, params: object) -> None:
        summary = getattr(getattr(params, "event", None), "summary", None)
        if summary is not None:
            self.states.append(summary.state)

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        self.subscriptions[key] = unsubscribe

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        raise NotImplementedError

    def drop_subscription(self, key: str) -> bool:
        return self.subscriptions.pop(key, None) is not None

    async def until(self, kind: str) -> None:
        async with asyncio.timeout(2):
            while kind not in [r.event.type for r in self.records]:
                self._changed.clear()
                await self._changed.wait()

    def events[E](self, kind: type[E]) -> list[E]:
        return [r.event for r in self.records if isinstance(r.event, kind)]


def bash_call(command: str = "rm -rf build", id: str = "t1") -> Message:
    return assistant(
        ToolUseBlock(id=id, name="bash", input={"command": command, "description": "clean"})
    )


def registry_with(llm: LLM, **config: object) -> SessionRegistry:
    settings: dict[str, object] = {
        "session_dir": None,
        "log_dir": None,
        "task_dir": None,
        "write": "off",
    }
    return SessionRegistry(
        Config.model_validate(settings | config),
        make_llm=lambda choice, model, observe: (llm, "scripted LLM"),
    )


async def start(
    registry: SessionRegistry, workspace: Path, watcher: Connection, **create: object
) -> str:
    await registry.subscribe_overview(CoreSubscribeCommand(), watcher)
    command = SessionCreateCommand.model_validate({"workspace": str(workspace)} | create)
    created = await registry.create(command, watcher)
    session_id = created.session_id
    await registry.subscribe(SessionSubscribeCommand(session_id=session_id), watcher)
    await registry.start_turn(TurnStartCommand(session_id=session_id, text="clean up"), watcher)
    return session_id


async def test_a_client_denies_a_command(tmp_path: Path) -> None:
    llm = ScriptedLLM([bash_call(), assistant("ok, I will not")])
    registry = registry_with(llm)
    watcher, other = Connection("c1"), Connection("c2")
    try:
        session_id = await start(registry, tmp_path, watcher)
        await watcher.until("approval.requested")
        deny = ToolApproveCommand(
            session_id=session_id,
            call_id="t1",
            decision="deny",
            reason="the user denied it: keep build",
        )
        assert (await registry.approve(deny, other)).accepted
        assert not (await registry.approve(deny, watcher)).accepted  # too late
        await watcher.until("turn.finished")
    finally:
        await registry.aclose()

    assert watcher.events(ApprovalRequested) == [
        ApprovalRequested(
            turn=1, call_id="t1", tool="bash", command="rm -rf build", description="clean"
        )
    ]
    assert watcher.events(ApprovalResolved) == [
        ApprovalResolved(
            turn=1, call_id="t1", decision="deny", by="c2", reason="the user denied it: keep build"
        )
    ]
    (finished,) = watcher.events(ToolFinished)
    assert finished.result.content == "bash was not run: the user denied it: keep build"
    assert watcher.states == ["idle", "running", "waiting", "running", "idle"]
    assert BASH_PROMPT in llm.calls[0].system
    assert "bash" in [tool.name for tool in llm.calls[0].tools]


async def test_an_answer_names_the_agent_whose_call_it_is(tmp_path: Path) -> None:
    """tool.approve answers (agent, call_id): the same id in another agent is another call."""
    llm = ScriptedLLM([bash_call(), assistant("ok, I will not")])
    registry = registry_with(llm)
    watcher = Connection("c1")
    try:
        session_id = await start(registry, tmp_path, watcher)
        await watcher.until("approval.requested")
        for_a_subagent = ToolApproveCommand(
            session_id=session_id, agent="1", call_id="t1", decision="allow"
        )
        assert not (await registry.approve(for_a_subagent, watcher)).accepted
        for_the_session = ToolApproveCommand(session_id=session_id, call_id="t1", decision="deny")
        assert (await registry.approve(for_the_session, watcher)).accepted
        await watcher.until("turn.finished")
    finally:
        await registry.aclose()
    (resolved,) = watcher.events(ApprovalResolved)
    assert resolved.decision == "deny"


def test_tool_approve_takes_only_an_agent_path() -> None:
    with pytest.raises(ValidationError):
        ToolApproveCommand(session_id="s", agent="0.1", call_id="t1", decision="allow")


async def test_nobody_approving_in_time_is_a_deny(tmp_path: Path) -> None:
    llm = ScriptedLLM([bash_call(), assistant("I could not")])
    registry = registry_with(llm, approval_timeout_s=0.05)
    watcher = Connection()
    try:
        await start(registry, tmp_path, watcher)
        await watcher.until("turn.finished")
    finally:
        await registry.aclose()
    (resolved,) = watcher.events(ApprovalResolved)
    assert (resolved.decision, resolved.by) == ("deny", "timeout")
    (finished,) = watcher.events(ToolFinished)
    assert finished.result.content == "bash was not run: no one approved it within 0.05s"


async def test_cancelling_the_turn_ends_the_wait(tmp_path: Path) -> None:
    registry = registry_with(ScriptedLLM([bash_call()]))
    watcher = Connection()
    try:
        session_id = await start(registry, tmp_path, watcher)
        await watcher.until("approval.requested")
        await registry.cancel_turn(TurnCancelCommand(session_id=session_id), watcher)
        await watcher.until("turn.cancelled")
        allow = ToolApproveCommand(session_id=session_id, call_id="t1", decision="allow")
        assert not (await registry.approve(allow, watcher)).accepted
    finally:
        await registry.aclose()
    assert watcher.events(ApprovalResolved) == []
    assert watcher.states[-1] == "idle"


async def test_closing_the_session_ends_the_wait(tmp_path: Path) -> None:
    registry = registry_with(ScriptedLLM([bash_call()]))
    watcher = Connection()
    await start(registry, tmp_path, watcher)
    await watcher.until("approval.requested")
    async with asyncio.timeout(2):
        await registry.aclose()
    assert watcher.states[-1] == "idle"


async def test_an_unknown_session_is_not_found() -> None:
    registry = registry_with(ScriptedLLM([]))
    allow = ToolApproveCommand(session_id="s-none", call_id="t1", decision="allow")
    with pytest.raises(RpcError) as caught:
        await registry.approve(allow, Connection())
    assert caught.value.code == SESSION_NOT_FOUND


@pytest.mark.parametrize(("config", "create"), [({"bash": "off"}, {}), ({}, {"bash": "off"})])
async def test_bash_off_has_no_bash_tool(
    tmp_path: Path, config: dict[str, object], create: dict[str, object]
) -> None:
    llm = ScriptedLLM([assistant("hi")])
    registry = registry_with(llm, **config)
    watcher = Connection()
    try:
        await start(registry, tmp_path, watcher, **create)
        await watcher.until("turn.finished")
    finally:
        await registry.aclose()
    assert "bash" not in [tool.name for tool in llm.calls[0].tools]
    assert BASH_PROMPT not in llm.calls[0].system


async def test_session_create_overrides_the_config(tmp_path: Path) -> None:
    llm = ScriptedLLM([assistant("hi")])
    registry = registry_with(llm, bash="off")
    watcher = Connection()
    try:
        await start(registry, tmp_path, watcher, bash="ask")
        await watcher.until("turn.finished")
    finally:
        await registry.aclose()
    assert "bash" in [tool.name for tool in llm.calls[0].tools]

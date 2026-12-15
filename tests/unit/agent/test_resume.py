"""agent.resume: the history rebuilt from a session's records is the one the loop built.

Each scenario runs a real AgentRunner (the loop, the tool registry, approvals), records
every event, and checks rebuild_history against runner.history. Then every prefix of the
records stands for a crash at that point: it still restores to a valid history, and the
events that close its open turn change nothing in it.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.events import (
    LLMReplied,
    Record,
    SessionResumed,
    SessionStarted,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLMReply, Usage
from hare_code.agent.loop import CUT_OFF, INTERRUPTED, NOT_STARTED
from hare_code.agent.messages import (
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
    validate_history,
)
from hare_code.agent.resume import (
    PROCESS_ENDED,
    OpenTurn,
    ResumeError,
    closing_events,
    rebuild_history,
    restore,
)
from hare_code.agent.runner import AgentRunner
from hare_code.agent.tools import Tool, ToolContext, ToolRegistry, ToolSpec, default_tools

AT = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
SETTINGS: dict[str, Any] = dict(
    session_id="s-1",
    workspace="/work",
    llm="echo",
    model=None,
    bash="ask",
    write="ask",
    max_steps=20,
    task_list=None,
)
STARTED = SessionStarted(**SETTINGS)
USAGE = Usage(input_tokens=10, output_tokens=2)


def call(call_id: str, name: str, **tool_input: Any) -> ToolUseBlock:
    return ToolUseBlock(id=call_id, name=name, input=tool_input)


def result(call_id: str, content: str, *, is_error: bool = False) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=call_id, content=content, is_error=is_error)


# ---- a session that can hang, be cut off, or fail where the scenario says ----

HANG = "hang"
type Step = Message | tuple[str, Message] | str | Exception


class Script:
    """An LLM: each call takes the next step. A message is a reply; ("max_tokens", m) a
    reply cut off; HANG never answers; an exception is raised."""

    def __init__(self, steps: Sequence[Step]) -> None:
        self.steps = list(steps)
        self.waiting = asyncio.Event()

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)  # what a real API would refuse
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        if step == HANG:
            self.waiting.set()
            await asyncio.Event().wait()
        if isinstance(step, tuple):
            return LLMReply(message=step[1], stop_reason="max_tokens", usage=USAGE)
        assert isinstance(step, Message)
        if step.tool_uses:
            return LLMReply(message=step, stop_reason="tool_use", usage=USAGE)
        return LLMReply(message=step, stop_reason="end_turn", usage=USAGE)


class NoInput(BaseModel):
    pass


class Session:
    """An AgentRunner with tools that run, hang, or need approval, and every record kept."""

    def __init__(self, tmp_path: Path, steps: Sequence[Step], *, max_steps: int = 20) -> None:
        self.tool_running = asyncio.Event()
        self.approval_asked = asyncio.Event()
        self.answers: list[Approval | None] = []  # None: never answer
        (tmp_path / "README.md").write_text("a\n")
        tools = ToolRegistry(
            [
                *default_tools(),
                Tool("quick", "quick", NoInput, self._quick),
                Tool("hang", "hang", NoInput, self._hang),
                Tool("guarded", "guarded", NoInput, self._quick, needs_approval=True),
            ],
            ToolContext(tmp_path, approver=self._approve),
        )
        self.llm = Script(steps)
        self.runner = AgentRunner(
            llm=self.llm, tools=tools, system="sys", max_steps=max_steps, opening=STARTED
        )
        self.records: list[Record] = []
        self.runner.subscribe(self.records.append, since_seq=0)

    async def turn(self, text: str) -> None:
        self.runner.start_turn(text)
        await self.runner.wait()

    async def cancelled_turn(self, text: str, when: Callable[[], Awaitable[Any]]) -> None:
        self.runner.start_turn(text)
        await when()
        self.runner.cancel()
        await self.runner.wait()

    async def _quick(self, _: NoInput, __: ToolContext) -> str:
        return "fast"

    async def _hang(self, _: NoInput, __: ToolContext) -> str:
        self.tool_running.set()
        await asyncio.Event().wait()
        return "never"

    async def _approve(self, _: ApprovalRequest) -> Approval:
        self.approval_asked.set()
        answer = self.answers.pop(0)
        if answer is None:
            await asyncio.Event().wait()
        assert answer is not None
        return answer


# ---- the scenarios: each leaves the session as a real run would ----


async def tool_rounds(s: Session) -> None:
    await s.turn("read it")
    await s.turn("and again")


async def parallel_calls_and_an_error(s: Session) -> None:
    await s.turn("both")


async def cancel_while_a_tool_runs(s: Session) -> None:
    await s.cancelled_turn("go", s.tool_running.wait)
    await s.turn("go on")


async def cancel_while_waiting_for_approval(s: Session) -> None:
    s.answers = [Approval("deny", by="c1", reason="no"), None]
    await s.turn("guarded once")  # denied: an error result
    await s.cancelled_turn("guarded again", s.approval_asked.wait)
    await s.turn("go on")


async def cancel_while_waiting_for_the_llm(s: Session) -> None:
    await s.cancelled_turn("hello", s.llm.waiting.wait)
    await s.turn("still there?")  # joins the user message the cancel left


async def cut_off_by_max_tokens(s: Session) -> None:
    await s.turn("write a lot")
    await s.turn("say a lot")


async def the_same_error_three_times(s: Session) -> None:
    await s.turn("read the missing file")  # fails: RepeatedToolFailureError
    await s.turn("go on")


async def too_many_steps(s: Session) -> None:
    await s.turn("loop")  # fails: MaxStepsExceededError
    await s.turn("go on")


async def an_llm_error(s: Session) -> None:
    await s.turn("hi")  # fails before any reply
    await s.turn("hi again")


async def a_reused_tool_use_id(s: Session) -> None:
    await s.turn("read twice")  # the second reply is refused
    await s.turn("go on")


MISSING = call("m", "read_file", path="missing.md")

# name -> (what it does, the LLM's steps, max_steps, how each turn ends)
SCENARIOS: dict[str, tuple[Callable[[Session], Awaitable[None]], list[Step], int, list[str]]] = {
    "tool rounds": (
        tool_rounds,
        [
            assistant("Reading", call("t1", "read_file", path="README.md")),
            assistant("1 line"),
            assistant(call("t2", "quick")),
            assistant("done"),
        ],
        20,
        ["finished", "finished"],
    ),
    "parallel calls and an error": (
        parallel_calls_and_an_error,
        [
            assistant(call("t1", "quick"), call("t2", "read_file", path="missing.md")),
            assistant("one of two"),
        ],
        20,
        ["finished"],
    ),
    "cancel while a tool runs": (
        cancel_while_a_tool_runs,
        [assistant(call("t1", "quick"), call("t2", "hang"), call("t3", "quick")), assistant("ok")],
        20,
        ["cancelled", "finished"],
    ),
    "cancel while waiting for approval": (
        cancel_while_waiting_for_approval,
        [
            assistant(call("t1", "guarded")),
            assistant("denied"),
            assistant(call("t2", "guarded"), call("t3", "quick")),
            assistant("ok"),
        ],
        20,
        ["finished", "cancelled", "finished"],
    ),
    "cancel while waiting for the llm": (
        cancel_while_waiting_for_the_llm,
        [HANG, assistant("yes")],
        20,
        ["cancelled", "finished"],
    ),
    "cut off by max_tokens": (
        cut_off_by_max_tokens,
        [
            ("max_tokens", assistant(call("t1", "quick"), call("t2", "quick"))),
            assistant(call("t3", "quick")),
            assistant("written"),
            ("max_tokens", assistant("The answer is")),
        ],
        20,
        ["finished", "finished"],
    ),
    "the same error three times": (
        the_same_error_three_times,
        [
            assistant(MISSING.model_copy(update={"id": "m1"})),
            assistant(MISSING.model_copy(update={"id": "m2"})),
            assistant(MISSING.model_copy(update={"id": "m3"}), call("q", "quick")),
            assistant("ok"),
        ],
        20,
        ["failed", "finished"],
    ),
    "too many steps": (
        too_many_steps,
        [assistant(call("t1", "quick")), assistant(call("t2", "quick")), assistant("ok")],
        2,
        ["failed", "finished"],
    ),
    "an llm error": (
        an_llm_error,
        [RuntimeError("503"), assistant("hello")],
        20,
        ["failed", "finished"],
    ),
    "a reused tool_use id": (
        a_reused_tool_use_id,
        [
            assistant(call("t1", "quick")),
            assistant(call("t1", "quick")),
            assistant("ok"),
        ],
        20,
        ["failed", "finished"],
    ),
}


async def run_scenario(name: str, tmp_path: Path) -> Session:
    scenario, steps, max_steps, ends = SCENARIOS[name]
    session = Session(tmp_path, steps, max_steps=max_steps)
    await scenario(session)
    await session.runner.aclose()
    # It went as the scenario says: a step left over or one too few would fail a turn that
    # rebuilds just as well, and the test would prove less than it claims.
    assert session.llm.steps == []
    assert [
        r.event.type.removeprefix("turn.")
        for r in session.records
        if isinstance(r.event, TurnFinished | TurnFailed | TurnCancelled)
    ] == ends
    return session


@pytest.mark.parametrize("name", SCENARIOS)
async def test_the_rebuilt_history_is_the_one_the_loop_built(name: str, tmp_path: Path) -> None:
    session = await run_scenario(name, tmp_path)

    assert rebuild_history(session.records) == list(session.runner.history)
    restored = restore(session.records, tail_size=1000)
    assert restored.history == session.runner.history
    assert restored.turns == session.runner.turns
    assert restored.open_turn is None  # every turn ended
    assert restored.last_seq == session.records[-1].seq


@pytest.mark.parametrize("name", SCENARIOS)
async def test_a_crash_at_any_record_still_restores(name: str, tmp_path: Path) -> None:
    records = (await run_scenario(name, tmp_path)).records

    for end in range(1, len(records) + 1):
        crashed = records[:end]
        restored = restore(crashed, tail_size=1000)  # raises when the history is not valid
        if restored.open_turn is None:
            continue
        closing = [
            Record(seq=crashed[-1].seq + i, at=AT, event=event)
            for i, event in enumerate(closing_events(restored.open_turn), start=1)
        ]
        assert rebuild_history(crashed + closing) == list(restored.history)
        closed = restore(crashed + closing, tail_size=1000)
        assert closed.open_turn is None
        assert closed.history == restored.history


# ---- the rules, one at a time ----


def records(*events: Any) -> list[Record]:
    return [Record(seq=i, at=AT, event=e) for i, e in enumerate([STARTED, *events], start=1)]


def test_a_cut_off_reply_with_calls_is_answered_with_cut_off() -> None:
    reply = assistant(call("t1", "quick"))
    history = rebuild_history(
        records(
            TurnStarted(turn=1, text="go"),
            LLMReplied(turn=1, step=1, message=reply, stop_reason="max_tokens"),
        )
    )
    assert history == [user("go"), reply, user(result("t1", CUT_OFF, is_error=True))]


def test_calls_without_a_result_are_interrupted_if_they_started() -> None:
    reply = assistant(call("t1", "quick"), call("t2", "hang"), call("t3", "quick"))
    history = rebuild_history(
        records(
            TurnStarted(turn=1, text="go"),
            LLMReplied(turn=1, step=1, message=reply, stop_reason="tool_use"),
            ToolStarted(turn=1, call=call("t1", "quick")),
            ToolFinished(turn=1, name="quick", result=result("t1", "fast"), duration_ms=1),
            ToolStarted(turn=1, call=call("t2", "hang")),
        )
    )
    assert history[-1] == user(
        result("t1", "fast"),
        result("t2", INTERRUPTED, is_error=True),
        result("t3", NOT_STARTED, is_error=True),
    )


def test_an_open_turn_is_closed_as_a_cancel_would_with_turn_failed() -> None:
    reply = assistant(call("t1", "quick"), call("t2", "hang"), call("t3", "quick"))
    restored = restore(
        records(
            TurnStarted(turn=1, text="go"),
            LLMReplied(turn=1, step=1, message=reply, stop_reason="tool_use", usage=USAGE),
            ToolStarted(turn=1, call=call("t1", "quick")),
            ToolFinished(turn=1, name="quick", result=result("t1", "fast"), duration_ms=1),
            ToolStarted(turn=1, call=call("t2", "hang")),
        ),
        tail_size=1000,
    )

    assert restored.open_turn == OpenTurn(turn=1, unfinished=(call("t2", "hang"),), usage=USAGE)
    assert closing_events(restored.open_turn) == [
        ToolFinished(
            turn=1, name="hang", result=result("t2", INTERRUPTED, is_error=True), duration_ms=0
        ),
        TurnFailed(turn=1, error=PROCESS_ENDED, usage=USAGE),
    ]


def test_a_turn_that_ended_is_not_open() -> None:
    for end in (
        TurnFinished(turn=1, steps=1),
        TurnFailed(turn=1, error="x"),
        TurnCancelled(turn=1),
    ):
        restored = restore(records(TurnStarted(turn=1, text="go"), end), tail_size=10)
        assert restored.open_turn is None


def test_the_settings_are_the_last_ones() -> None:
    resumed = SessionResumed(**{**SETTINGS, "llm": "nim", "model": "m", "max_steps": 5})
    restored = restore(records(TurnStarted(turn=1, text="go"), resumed), tail_size=10)
    assert restored.settings == resumed.settings()
    assert restored.turns == 1


def test_the_tail_is_the_last_records() -> None:
    recorded = records(*(TurnStarted(turn=i, text="go") for i in range(1, 6)))
    assert restore(recorded, tail_size=2).tail == tuple(recorded[-2:])


def test_a_file_without_session_started_cannot_be_resumed() -> None:
    recorded = [Record(seq=1, at=AT, event=TurnStarted(turn=1, text="go"))]
    with pytest.raises(ResumeError, match="recorded before sessions could be resumed"):
        restore(recorded, tail_size=10)
    with pytest.raises(ResumeError):
        restore([], tail_size=10)


def test_a_history_the_llm_would_refuse_is_not_resumed() -> None:
    """Only a file edited by hand, or rules out of step with the loop, can do this."""
    reply = assistant(call("t1", "quick"))
    recorded = records(
        TurnStarted(turn=1, text="go"),
        LLMReplied(turn=1, step=1, message=reply, stop_reason="tool_use"),
        TurnFinished(turn=1, steps=1),
        LLMReplied(turn=1, step=2, message=reply, stop_reason="end_turn"),  # t1 again
    )
    with pytest.raises(ResumeError, match="not valid"):
        restore(recorded, tail_size=10)

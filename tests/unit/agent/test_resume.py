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
from hare_code.agent.compact import SUMMARY_MARK, Budget, Compactor, compacted
from hare_code.agent.events import (
    HistoryCleared,
    HistoryCompacted,
    LLMReplied,
    McpLoaded,
    McpServer,
    Record,
    SessionResumed,
    SessionStarted,
    SubagentFinished,
    SubagentStarted,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLMReply, ScriptedLLM, Usage
from hare_code.agent.loop import CUT_OFF, INTERRUPTED, INTERRUPTED_IDEMPOTENT, NOT_STARTED
from hare_code.agent.messages import (
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
    validate_history,
)
from hare_code.agent.recorder import FileInUseError, JsonlRecorder, read_records
from hare_code.agent.resume import (
    PROCESS_ENDED,
    SUBAGENT_LOST,
    LostSubagent,
    OpenTurn,
    Restored,
    ResumeError,
    closing_events,
    open_to_resume,
    rebuild_history,
    restore,
)
from hare_code.agent.runner import AgentRunner
from hare_code.agent.tools import Effect, Tool, ToolContext, ToolRegistry, ToolSpec, default_tools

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

    def __init__(
        self,
        tmp_path: Path,
        steps: Sequence[Step],
        *,
        max_steps: int = 20,
        compactor: Compactor | None = None,
    ) -> None:
        self.tool_running = asyncio.Event()
        self.approval_asked = asyncio.Event()
        self.answers: list[Approval | None] = []  # None: never answer
        (tmp_path / "README.md").write_text("a\n")
        tools = ToolRegistry(
            [
                *default_tools(),
                Tool("quick", "quick", NoInput, self._quick, effect=Effect.READ),
                Tool("big", "big", NoInput, self._big, effect=Effect.READ),
                Tool("hang", "hang", NoInput, self._hang, effect=Effect.READ),
                Tool("guarded", "guarded", NoInput, self._quick),  # undeclared: asked
            ],
            ToolContext(tmp_path, approver=self._approve),
        )
        self.llm = Script(steps)
        self.runner = AgentRunner(
            llm=self.llm,
            tools=tools,
            system="sys",
            max_steps=max_steps,
            opening=STARTED,
            compactor=compactor,
        )
        self.records: list[Record] = []
        self.runner.subscribe(self.records.append, since_seq=0)

    async def turn(self, text: str) -> None:
        await self.runner.start_turn(text)
        await self.runner.wait()

    async def cancelled_turn(self, text: str, when: Callable[[], Awaitable[Any]]) -> None:
        await self.runner.start_turn(text)
        await when()
        self.runner.cancel()
        await self.runner.wait()

    async def _quick(self, _: NoInput, __: ToolContext) -> str:
        return "fast"

    async def _big(self, _: NoInput, __: ToolContext) -> str:
        return "b" * BIG_CHARS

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


async def old_results_cleared(s: Session) -> None:
    await s.turn("read them all")
    await s.turn("one more")


MISSING = call("m", "read_file", path="missing.md")
BIG_CHARS = 600  # over compact.CLEAR_MIN_CHARS
# A call after a big result is about 312 tokens: over clear_at (288), under compact_at (384).
CLEAR_ONLY = Budget(context_tokens=580, reply_tokens=100)
# So small that any turn of LONG text is summarized: clear_at 60 tokens, compact_at 80.
TIGHT = Budget(context_tokens=200, reply_tokens=100)
LONG = 300  # characters of a turn's text


async def earlier_turns_summarized(s: Session) -> None:
    for letter in "abcd":
        await s.turn(letter * LONG)
    await s.cancelled_turn("e" * LONG, s.llm.waiting.wait)  # while summarizing
    await s.turn("f" * LONG)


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
    "old results cleared": (
        old_results_cleared,
        [
            *(assistant(call(f"b{n}", "big")) for n in range(1, 9)),
            assistant("read 8"),
            assistant(call("b9", "big")),
            assistant("read 9"),
        ],
        20,
        ["finished", "finished"],
    ),
    "earlier turns summarized": (
        earlier_turns_summarized,
        [
            assistant("one"),
            assistant("SUMMARY 1"),
            assistant("two"),
            assistant("SUMMARY 2"),
            assistant("three"),
            RuntimeError("503"),  # the summary fails; the turn goes on
            assistant("four"),
            HANG,
            assistant("SUMMARY 3"),
            assistant("six"),
        ],
        20,
        ["finished", "finished", "finished", "finished", "cancelled", "finished"],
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
    compactor = {
        "old results cleared": Compactor(CLEAR_ONLY),
        "earlier turns summarized": Compactor(TIGHT),
    }.get(name)
    session = Session(tmp_path, steps, max_steps=max_steps, compactor=compactor)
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
            assert closing_events(restored) == []
            continue
        closing = [
            Record(seq=crashed[-1].seq + i, at=AT, event=event)
            for i, event in enumerate(closing_events(restored), start=1)
        ]
        assert rebuild_history(crashed + closing) == list(restored.history)
        closed = restore(crashed + closing, tail_size=1000)
        assert closed.open_turn is None
        assert closed.history == restored.history


async def test_clearing_is_rebuilt_from_the_ids_alone(tmp_path: Path) -> None:
    session = await run_scenario("old results cleared", tmp_path)
    cleared = [r.event for r in session.records if isinstance(r.event, HistoryCleared)]
    # Results 1 to 6 are the newest until the 7th; each later one pushes one out.
    assert [event.call_ids for event in cleared] == [("b1",), ("b2",), ("b3",)]
    history = session.runner.history
    notes = [r.content for m in history for r in m.tool_results if r.content.startswith("[")]
    assert len(notes) == 3
    assert rebuild_history(session.records) == list(history)


async def test_a_summary_is_rebuilt_from_its_text_and_where_it_cut(tmp_path: Path) -> None:
    session = await run_scenario("earlier turns summarized", tmp_path)
    compactions = [r.event for r in session.records if isinstance(r.event, HistoryCompacted)]
    assert [e.summary for e in compactions] == ["SUMMARY 1", "SUMMARY 2", None, "SUMMARY 3"]
    first = session.runner.history[0]
    assert first.text.startswith(SUMMARY_MARK)
    assert "SUMMARY 3" in first.text
    assert rebuild_history(session.records) == list(session.runner.history)


async def test_a_summary_asked_for_between_turns_is_rebuilt_and_counted() -> None:
    cost = Usage(input_tokens=7, output_tokens=2)
    reply = Usage(input_tokens=100, output_tokens=10)
    events = [
        TurnStarted(turn=1, text="a"),
        LLMReplied(turn=1, step=1, message=assistant("one"), stop_reason="end_turn"),
        TurnFinished(turn=1, steps=1, usage=reply),
        TurnStarted(turn=2, text="b"),
        LLMReplied(turn=2, step=1, message=assistant("two"), stop_reason="end_turn"),
        TurnFinished(turn=2, steps=1, usage=reply),
        HistoryCompacted(
            turn=None,
            summary="S",
            kept_from=2,
            turns_summarized=1,
            tokens_before=50,
            tokens_after=20,
            usage=cost,
        ),
    ]

    restored = restore(records(*events), tail_size=10)

    assert list(restored.history) == compacted(
        [user("a"), assistant("one"), user("b"), assistant("two")], "S", 2
    )
    assert (restored.turns, restored.open_turn) == (2, None)
    assert restored.usage == reply + reply + cost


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
    assert closing_events(restored) == [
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


def test_mcp_loaded_belongs_to_no_turn_and_is_passed_over() -> None:
    loaded = McpLoaded(
        servers=(
            McpServer(
                name="fetch",
                status="error",
                protocol_version=None,
                server=None,
                tools=(),
                skipped=(),
                error="MCP server fetch exited (code 1)",
            ),
        )
    )
    restored = restore(records(loaded, TurnStarted(turn=1, text="go")), tail_size=10)
    assert restored.turns == 1
    assert (
        restored.history == restore(records(TurnStarted(turn=1, text="go")), tail_size=10).history
    )


# ---- subagents: their events are in the file, their history is not the session's ----

AGENT_CALL = call("t1", "agent", role="reviewer", description="Review", prompt="Review loop.py")
ROOT_REPLY = assistant("Asking a reviewer", AGENT_CALL)
CHILD_CALL = call("t1", "read_file", path="src/loop.py")  # the same id as the root's call
CHILD_USAGE = Usage(input_tokens=900, output_tokens=90)


def with_a_subagent(*, ended: bool = True) -> list[Any]:
    """Turn 2 of a session: the root's agent call runs subagent 1, which reads a file and
    answers; a background subagent 2 started earlier ends in between. ended=False: the
    file stops while subagent 1 reads."""
    before = [
        TurnStarted(turn=1, text="hi"),
        LLMReplied(turn=1, step=1, message=assistant("hello"), stop_reason="end_turn", usage=USAGE),
        TurnFinished(turn=1, steps=1, usage=USAGE),
        TurnStarted(turn=2, text="review it"),
        LLMReplied(turn=2, step=1, message=ROOT_REPLY, stop_reason="tool_use", usage=USAGE),
        SubagentFinished(turn=1, id="2", outcome="finished", result="old plan", steps=2),
        ToolStarted(turn=2, call=AGENT_CALL),
        SubagentStarted(
            turn=2,
            id="1",
            call_id="t1",
            role="reviewer",
            description="Review",
            prompt="Review loop.py",
            background=False,
            tools=("read_file",),
        ),
        TurnStarted(turn=1, agent="1", text="Review loop.py"),
        LLMReplied(
            turn=1,
            agent="1",
            step=1,
            message=assistant(CHILD_CALL),
            stop_reason="tool_use",
            usage=CHILD_USAGE,
        ),
        ToolStarted(turn=1, agent="1", call=CHILD_CALL),
    ]
    if not ended:
        return before
    return [
        *before,
        ToolFinished(
            turn=1, agent="1", name="read_file", result=result("t1", "x = 1"), duration_ms=1
        ),
        LLMReplied(
            turn=1,
            agent="1",
            step=2,
            message=assistant("No findings."),
            stop_reason="end_turn",
            usage=CHILD_USAGE,
        ),
        TurnFinished(turn=1, agent="1", steps=2, usage=CHILD_USAGE + CHILD_USAGE),
        SubagentFinished(
            turn=2, id="1", outcome="finished", result="No findings.", steps=2, usage=CHILD_USAGE
        ),
        ToolFinished(turn=2, name="agent", result=result("t1", "No findings."), duration_ms=9),
        LLMReplied(
            turn=2, step=2, message=assistant("Clean."), stop_reason="end_turn", usage=USAGE
        ),
        TurnFinished(turn=2, steps=2, usage=USAGE + USAGE),
    ]


def test_a_subagent_s_events_leave_the_history_as_the_root_built_it() -> None:
    events = with_a_subagent()
    restored = restore(records(*events), tail_size=1000)

    assert list(restored.history) == [
        user("hi"),
        assistant("hello"),
        user("review it"),
        ROOT_REPLY,
        user(result("t1", "No findings.")),
        assistant("Clean."),
    ]
    assert (restored.turns, restored.open_turn) == (2, None)
    assert restored.usage == USAGE + USAGE + USAGE  # the root's turns only
    assert len(restored.tail) == len(events) + 1  # the subagents' records are replayed too


def test_a_crash_while_a_subagent_runs_leaves_the_root_s_call_open() -> None:
    restored = restore(records(*with_a_subagent(ended=False)), tail_size=1000)

    assert restored.open_turn == OpenTurn(turn=2, unfinished=(AGENT_CALL,), usage=USAGE)
    # agent is not idempotent: the model is told to check what the subagent did first.
    assert restored.history[-1] == user(result("t1", INTERRUPTED, is_error=True))


def test_a_subagent_a_crash_left_running_is_lost_before_the_call_that_waited() -> None:
    """Subagent 2 had finished; subagent 1 was reading a file (subagents.md 6.5)."""
    restored = restore(records(*with_a_subagent(ended=False)), tail_size=1000)

    [lost] = restored.lost
    assert lost.started.id == "1"
    assert lost.open_turn == OpenTurn(
        turn=1, unfinished=(CHILD_CALL,), usage=CHILD_USAGE, agent="1"
    )
    assert closing_events(restored) == [
        ToolFinished(
            turn=1,
            agent="1",
            name="read_file",
            result=result("t1", INTERRUPTED_IDEMPOTENT, is_error=True),
            duration_ms=0,
        ),
        TurnFailed(turn=1, agent="1", error=PROCESS_ENDED, usage=CHILD_USAGE),
        SubagentFinished(
            turn=2, id="1", outcome="lost", error=SUBAGENT_LOST, steps=1, usage=CHILD_USAGE
        ),
        ToolFinished(
            turn=2, name="agent", result=result("t1", INTERRUPTED, is_error=True), duration_ms=0
        ),
        TurnFailed(turn=2, error=PROCESS_ENDED, usage=USAGE),
    ]


def ends(events: Sequence[Any]) -> tuple[list[Any], list[Any]]:
    """The turns and subagents that started and have no end, as (agent, turn) and ids."""
    open_turns: list[Any] = []
    running: list[Any] = []
    for event in events:
        match event:
            case TurnStarted(agent=agent, turn=turn):
                open_turns.append((agent, turn))
            case (
                TurnFinished(agent=agent, turn=turn)
                | TurnFailed(agent=agent, turn=turn)
                | TurnCancelled(agent=agent, turn=turn)
            ):
                open_turns.remove((agent, turn))
            case SubagentStarted(id=id):
                running.append(id)
            case SubagentFinished(id=id) if id in running:
                running.remove(id)  # subagent 2 started before these records
            case _:
                pass
    return open_turns, running


def test_a_crash_at_any_record_with_a_subagent_ends_everything_once() -> None:
    every = records(*with_a_subagent())
    for end in range(1, len(every) + 1):
        crashed = every[:end]
        restored = restore(crashed, tail_size=1000)
        closing = closing_events(restored)
        assert ends([r.event for r in crashed] + closing) == ([], []), end
        closed = restore(
            crashed + [Record(seq=end + i, at=AT, event=e) for i, e in enumerate(closing, 1)],
            tail_size=1000,
        )
        assert (closed.open_turn, closed.lost) == (None, ())
        assert closed.history == restored.history
        assert closing_events(closed) == []


BACKGROUND = SubagentStarted(
    turn=1,
    id="1",
    call_id="t1",
    role="executor",
    description="Fix",
    prompt="Fix it",
    background=True,
    tools=("read_file", "agent"),
)
GRANDCHILD_CALL = call("c1", "agent", role="reviewer", description="Check", prompt="Check it")


def test_a_background_subagent_ends_after_its_own_subagents_and_its_turn() -> None:
    """Subagent 1 outlived the root's turn 1, and was waiting for 1.1 to start."""
    restored = restore(
        records(
            TurnStarted(turn=1, text="fix it"),
            BACKGROUND,
            TurnStarted(turn=1, agent="1", text="Fix it"),
            LLMReplied(
                turn=1,
                agent="1",
                step=1,
                message=assistant(GRANDCHILD_CALL),
                stop_reason="tool_use",
                usage=CHILD_USAGE,
            ),
            TurnFinished(turn=1, steps=1),
            ToolStarted(turn=1, agent="1", call=GRANDCHILD_CALL),
            SubagentStarted(
                turn=1,
                agent="1",
                id="1.1",
                call_id="c1",
                role="reviewer",
                description="Check",
                prompt="Check it",
                background=False,
                tools=("read_file",),
            ),
        ),
        tail_size=1000,
    )

    assert restored.open_turn is None
    assert [sub.started.id for sub in restored.lost] == ["1", "1.1"]
    assert restored.lost[1] == LostSubagent(
        restored.lost[1].started, steps=0, usage=None, open_turn=None
    )
    assert closing_events(restored) == [
        SubagentFinished(turn=1, agent="1", id="1.1", outcome="lost", error=SUBAGENT_LOST, steps=0),
        ToolFinished(
            turn=1,
            agent="1",
            name="agent",
            result=result("c1", INTERRUPTED, is_error=True),
            duration_ms=0,
        ),
        TurnFailed(turn=1, agent="1", error=PROCESS_ENDED, usage=CHILD_USAGE),
        SubagentFinished(
            turn=1, id="1", outcome="lost", error=SUBAGENT_LOST, steps=1, usage=CHILD_USAGE
        ),
    ]


def test_a_subagent_left_running_by_one_that_ended_still_ends() -> None:
    """Never written by a Spawner, which ends its subagents first; still closed if seen."""
    restored = restore(
        records(
            TurnStarted(turn=1, text="fix it"),
            BACKGROUND,
            BACKGROUND.model_copy(update={"agent": "1", "id": "1.1", "background": True}),
            SubagentFinished(turn=1, id="1", outcome="cancelled", steps=0),
            TurnFinished(turn=1, steps=1),
        ),
        tail_size=1000,
    )
    assert closing_events(restored) == [
        SubagentFinished(turn=1, agent="1", id="1.1", outcome="lost", error=SUBAGENT_LOST, steps=0)
    ]


async def test_resuming_writes_the_lost_subagent_s_end_to_the_file(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    with JsonlRecorder(path) as recorder:
        for record in records(*with_a_subagent(ended=False)):
            recorder(record)

    recorder, restored = open_to_resume(path, tail_size=1000)
    resumed = runner_on(readme_tools(tmp_path), ScriptedLLM([]), recorder, restored=restored)
    await resumed.aclose()

    written = [r.event for r in read_records(path)]
    assert ends(written) == ([], [])
    assert [e for e in written if isinstance(e, SubagentFinished)][-1].outcome == "lost"
    assert restore(list(read_records(path)), tail_size=10).lost == ()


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


# ---- resuming a runner from its session file ----


def runner_on(
    tools: ToolRegistry,
    llm: ScriptedLLM,
    recorder: JsonlRecorder,
    *,
    restored: Restored | None = None,
) -> AgentRunner:
    opening = STARTED if restored is None else SessionResumed(**restored.settings.model_dump())
    return AgentRunner(
        llm=llm, tools=tools, system="sys", recorder=recorder, opening=opening, restored=restored
    )


def readme_tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "README.md").write_text("a\n")
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


async def test_a_resumed_runner_goes_on_where_its_file_ends(tmp_path: Path) -> None:
    path, tools = tmp_path / "s.jsonl", readme_tools(tmp_path)
    first = runner_on(
        tools,
        ScriptedLLM([assistant(call("t1", "read_file", path="README.md")), assistant("1 line")]),
        JsonlRecorder(path),
    )
    await first.start_turn("first")
    await first.wait()
    await first.aclose()
    before = list(read_records(path))

    recorder, restored = open_to_resume(path, tail_size=1000)
    llm = ScriptedLLM([assistant("again")])
    resumed = runner_on(tools, llm, recorder, restored=restored)
    seen: list[Record] = []
    resumed.subscribe(seen.append, since_seq=0)
    await resumed.start_turn("second")
    await resumed.wait()
    await resumed.aclose()

    assert resumed.turns == 2
    assert llm.calls[0].messages == (*first.history, user("second"))
    after = list(read_records(path))
    assert after[: len(before)] == before  # appended to, nothing rewritten
    assert [r.seq for r in after] == list(range(1, len(after) + 1))
    assert [r.event.type for r in after[len(before) :]] == [
        "session.resumed",
        "turn.started",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    assert after[len(before) + 1].event == TurnStarted(turn=2, text="second")
    assert rebuild_history(after) == list(resumed.history)
    # A late subscriber sees what came before the resume too, from the replay buffer.
    assert seen == after


async def test_a_turn_a_crash_left_open_is_ended_before_the_resume(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    reply = assistant(call("t1", "read_file", path="README.md"), call("t2", "list_dir"))
    with JsonlRecorder(path) as recorder:
        for record in records(
            TurnStarted(turn=1, text="go"),
            LLMReplied(turn=1, step=1, message=reply, stop_reason="tool_use", usage=USAGE),
            ToolStarted(turn=1, call=call("t1", "read_file", path="README.md")),
        ):
            recorder(record)

    recorder, restored = open_to_resume(path, tail_size=1000)
    llm = ScriptedLLM([assistant("fine")])
    resumed = runner_on(readme_tools(tmp_path), llm, recorder, restored=restored)
    await resumed.start_turn("go on")
    await resumed.wait()
    await resumed.aclose()

    events = [r.event for r in read_records(path)][4:]
    assert events[:3] == [
        ToolFinished(
            turn=1,
            name="read_file",
            result=result("t1", INTERRUPTED_IDEMPOTENT, is_error=True),
            duration_ms=0,
        ),
        TurnFailed(turn=1, error=PROCESS_ENDED, usage=USAGE),
        SessionResumed(**SETTINGS),
    ]
    assert llm.calls[0].messages[-1] == user(
        result("t1", INTERRUPTED_IDEMPOTENT, is_error=True),
        result("t2", NOT_STARTED, is_error=True),
        "go on",
    )


def write_lines(path: Path, *events: Any, tail: bytes) -> None:
    with path.open("wb") as file:
        for record in records(*events):
            file.write(record.model_dump_json().encode() + b"\n")
        file.write(tail)


async def test_a_last_line_cut_off_by_a_crash_is_dropped_before_appending(
    tmp_path: Path,
) -> None:
    path = tmp_path / "s.jsonl"
    write_lines(path, TurnStarted(turn=1, text="go"), tail=b'{"seq":3,"at":"2026-')

    recorder, restored = open_to_resume(path, tail_size=1000)
    recorder.close()

    assert path.read_bytes().endswith(b"\n")
    assert len(list(read_records(path))) == 2  # read whole, with nothing skipped
    assert restored.last_seq == 2


async def test_a_whole_last_record_without_its_newline_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    last = Record(seq=3, at=AT, event=TurnFinished(turn=1, steps=1))
    write_lines(path, TurnStarted(turn=1, text="go"), tail=last.model_dump_json().encode())

    recorder, restored = open_to_resume(path, tail_size=1000)
    recorder.close()

    assert list(read_records(path))[-1] == last
    assert (restored.last_seq, restored.open_turn) == (3, None)


def test_a_file_another_process_records_to_cannot_be_resumed(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    with JsonlRecorder(path) as recorder:
        recorder(records()[0])
        with pytest.raises(FileInUseError):
            open_to_resume(path, tail_size=10)


def test_a_missing_or_damaged_file_cannot_be_resumed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        open_to_resume(tmp_path / "none.jsonl", tail_size=10)
    damaged = tmp_path / "damaged.jsonl"
    write_lines(damaged, tail=b"not json\n" + records()[0].model_dump_json().encode() + b"\n")
    with pytest.raises(ResumeError, match="damaged session file"):
        open_to_resume(damaged, tail_size=10)
    # The lock was given back: the file can be opened again.
    JsonlRecorder(damaged).close()


@pytest.mark.parametrize(
    ("name", "running"),
    [
        ("read_file", INTERRUPTED_IDEMPOTENT),
        ("task_update", INTERRUPTED_IDEMPOTENT),
        ("bash", INTERRUPTED),
        ("write_file", INTERRUPTED),
        ("not_a_built_in_tool", INTERRUPTED),
    ],
)
def test_a_call_a_crash_cut_off_says_whether_it_is_safe_to_run_again(
    name: str, running: str
) -> None:
    # docs/design/tool-safety.md 7.3: from the built-in tools' own declarations.
    reply = assistant(call("t1", name))
    restored = restore(
        records(
            TurnStarted(turn=1, text="go"),
            LLMReplied(turn=1, step=1, message=reply, stop_reason="tool_use"),
            ToolStarted(turn=1, call=call("t1", name)),
        ),
        tail_size=1000,
    )
    assert restored.history[-1] == user(result("t1", running, is_error=True))
    assert restored.open_turn is not None
    finished = closing_events(restored)[0]
    assert isinstance(finished, ToolFinished)
    assert finished.result == result("t1", running, is_error=True)

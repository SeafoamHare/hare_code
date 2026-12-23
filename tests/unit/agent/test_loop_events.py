"""The exact events run_turn emits, however the turn ends."""

import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import BaseModel

from hare_code.agent.compact import (
    CLEARED_PREFIX,
    SUMMARY_MARK,
    SUMMARY_PROMPT,
    Budget,
    Compactor,
    compacted,
)
from hare_code.agent.events import (
    AgentEvent,
    EventBus,
    HistoryCleared,
    LLMReplied,
    LLMRequested,
    McpLoaded,
    MemoryLoaded,
    Record,
    RecordingSink,
    SandboxChanged,
    SessionSettings,
    SkillsLoaded,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLMReply, ScriptedLLM, ScriptExhaustedError, Usage
from hare_code.agent.loop import INTERRUPTED, MaxStepsExceededError, run_turn
from hare_code.agent.messages import (
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
)
from hare_code.agent.tools import Effect, Tool, ToolContext, ToolRegistry, ToolSpec, default_tools

SYSTEM = "You are hare."
README = "     1\ta\n     2\tb\n     3\tc"


def read(tool_use_id: str, path: str) -> ToolUseBlock:
    return ToolUseBlock(id=tool_use_id, name="read_file", input={"path": path})


def untimed(events: Sequence[AgentEvent]) -> list[AgentEvent]:
    """duration_ms depends on the machine; set it to 0 to compare events exactly."""
    return [
        event.model_copy(update={"duration_ms": 0}) if isinstance(event, ToolFinished) else event
        for event in events
    ]


def kinds(sink: RecordingSink) -> list[str]:
    return [event.type for event in sink.events]


@pytest.fixture
def tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


async def test_answer_without_tools(tools: ToolRegistry) -> None:
    sink = RecordingSink()
    await run_turn(
        [],
        "hi",
        llm=ScriptedLLM([assistant("hello")]),
        tools=tools,
        system=SYSTEM,
        events=sink,
        turn=1,
    )
    assert sink.events == [
        TurnStarted(turn=1, text="hi"),
        LLMRequested(turn=1, step=1),
        LLMReplied(turn=1, step=1, message=assistant("hello"), stop_reason="end_turn"),
        TurnFinished(turn=1, steps=1),
    ]


async def test_tool_round(tools: ToolRegistry) -> None:
    ask = assistant("Reading", read("t1", "README.md"))
    llm = ScriptedLLM([ask, assistant("3 lines")])
    sink = RecordingSink()

    await run_turn([], "README?", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    assert untimed(sink.events) == [
        TurnStarted(turn=1, text="README?"),
        LLMRequested(turn=1, step=1),
        LLMReplied(turn=1, step=1, message=ask, stop_reason="tool_use"),
        ToolStarted(turn=1, call=read("t1", "README.md")),
        ToolFinished(
            turn=1,
            name="read_file",
            result=ToolResultBlock(tool_use_id="t1", content=README),
            duration_ms=0,
        ),
        LLMRequested(turn=1, step=2),
        LLMReplied(turn=1, step=2, message=assistant("3 lines"), stop_reason="end_turn"),
        TurnFinished(turn=1, steps=2),
    ]


async def test_tool_error_is_a_finished_tool_not_a_failed_turn(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant(read("t1", "missing.md")), assistant("No such file")])
    sink = RecordingSink()

    await run_turn([], "read it", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    (finished,) = [e for e in sink.events if isinstance(e, ToolFinished)]
    assert finished.result.is_error
    assert finished.result.content == "file not found: missing.md"
    assert sink.events[-1] == TurnFinished(turn=1, steps=2)


async def test_turns_are_numbered(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant("one"), assistant("two")])
    history: list[Message] = []
    sink = RecordingSink()

    await run_turn(history, "first", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    await run_turn(history, "second", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=2)

    no_turn = (
        SessionSettings | MemoryLoaded | SkillsLoaded | McpLoaded | SandboxChanged
    )  # the runner's own
    assert [e.turn for e in sink.events if not isinstance(e, no_turn)] == [1] * 4 + [2] * 4
    assert not any(isinstance(e, no_turn) for e in sink.events)


async def test_step_limit_fails_the_turn_and_the_next_turn_is_numbered_on(
    tools: ToolRegistry,
) -> None:
    llm = ScriptedLLM([assistant(read("t1", "README.md")), assistant("done")])
    history: list[Message] = []
    sink = RecordingSink()

    with pytest.raises(MaxStepsExceededError):
        await run_turn(
            history, "go", llm=llm, tools=tools, system=SYSTEM, events=sink, max_steps=1, turn=1
        )
    assert sink.events[-1] == TurnFailed(
        turn=1, error="MaxStepsExceededError: no final answer after 1 LLM calls"
    )
    assert "turn.finished" not in kinds(sink)

    # the next turn's text joins the leftover user message; it is still turn 2
    await run_turn(history, "stop", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=2)
    assert sink.events[-1:] == [TurnFinished(turn=2, steps=1)]


async def test_llm_error_fails_the_turn(tools: ToolRegistry) -> None:
    sink = RecordingSink()
    with pytest.raises(ScriptExhaustedError):
        await run_turn(
            [], "hi", llm=ScriptedLLM([]), tools=tools, system=SYSTEM, events=sink, turn=1
        )
    assert kinds(sink) == ["turn.started", "llm.requested", "turn.failed"]


async def test_bad_max_steps_emits_nothing(tools: ToolRegistry) -> None:
    sink = RecordingSink()
    with pytest.raises(ValueError, match="max_steps"):
        await run_turn(
            [],
            "hi",
            llm=ScriptedLLM([]),
            tools=tools,
            system=SYSTEM,
            events=sink,
            max_steps=0,
            turn=1,
        )
    assert sink.events == []


async def test_bad_turn_number_emits_nothing(tools: ToolRegistry) -> None:
    sink = RecordingSink()
    history: list[Message] = []
    with pytest.raises(ValueError, match="turn"):
        await run_turn(
            history, "hi", llm=ScriptedLLM([]), tools=tools, system=SYSTEM, events=sink, turn=0
        )
    assert sink.events == []
    assert history == []


async def test_the_turn_number_is_the_callers_not_the_historys(tools: ToolRegistry) -> None:
    # After compaction the history no longer holds one text block per turn.
    sink = RecordingSink()
    llm = ScriptedLLM([assistant("hello")])
    await run_turn([], "hi", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=7)
    assert sink.events == [
        TurnStarted(turn=7, text="hi"),
        LLMRequested(turn=7, step=1),
        LLMReplied(turn=7, step=1, message=assistant("hello"), stop_reason="end_turn"),
        TurnFinished(turn=7, steps=1),
    ]


async def test_cancel_mid_tool(tmp_path: Path) -> None:
    started = asyncio.Event()

    class NoInput(BaseModel):
        pass

    async def hang(_: NoInput, __: ToolContext) -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    async def quick(_: NoInput, __: ToolContext) -> str:
        return "fast"

    tools = ToolRegistry(
        [
            Tool("quick", "quick", NoInput, quick, effect=Effect.READ),
            Tool("hang", "hang", NoInput, hang, effect=Effect.READ),
        ],
        ToolContext(tmp_path),
    )
    calls = [
        ToolUseBlock(id="t1", name="quick", input={}),
        ToolUseBlock(id="t2", name="hang", input={}),
        ToolUseBlock(id="t3", name="quick", input={}),
    ]
    sink = RecordingSink()
    task = asyncio.create_task(
        run_turn(
            [],
            "go",
            llm=ScriptedLLM([assistant(*calls)]),
            tools=tools,
            system=SYSTEM,
            events=sink,
            turn=1,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert kinds(sink) == [
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "tool.finished",
        "tool.started",
        "tool.finished",
        "turn.cancelled",
    ]
    interrupted = sink.events[6]
    assert isinstance(interrupted, ToolFinished)
    assert interrupted.name == "hang"
    assert interrupted.result == ToolResultBlock(
        tool_use_id="t2", content=INTERRUPTED, is_error=True
    )
    # t3 never started, so it has no events (its NOT_STARTED result is only in the history)
    assert all(e.call.id != "t3" for e in sink.events if isinstance(e, ToolStarted))


async def test_cancel_while_waiting_for_the_llm(tools: ToolRegistry) -> None:
    waiting = asyncio.Event()

    class HangingLLM:
        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            waiting.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    sink = RecordingSink()
    task = asyncio.create_task(
        run_turn([], "hi", llm=HangingLLM(), tools=tools, system=SYSTEM, events=sink, turn=1)
    )
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert kinds(sink) == ["turn.started", "llm.requested", "turn.cancelled"]


async def test_what_the_history_holds_when_each_event_arrives(tools: ToolRegistry) -> None:
    history: list[Message] = []
    seen: list[tuple[str, bool]] = []

    class Checker:
        def emit(self, event: AgentEvent) -> None:
            if isinstance(event, LLMReplied):
                seen.append(("reply in history", history[-1] == event.message))
            if isinstance(event, ToolFinished):
                seen.append(("result in history", event.result in history[-1].tool_results))
            if isinstance(event, LLMRequested) and event.step > 1:
                seen.append(("results in history", len(history[-1].tool_results) == 2))

    llm = ScriptedLLM(
        [
            assistant(read("t1", "README.md"), read("t2", "README.md")),
            assistant("3 lines"),
        ]
    )
    await run_turn(
        history, "README?", llm=llm, tools=tools, system=SYSTEM, events=Checker(), turn=1
    )

    assert seen == [
        ("reply in history", True),
        ("result in history", False),  # emitted at once; the step's results join together
        ("result in history", False),
        ("results in history", True),  # in by the next LLM call
        ("reply in history", True),
    ]


async def test_a_broken_observer_does_not_break_the_turn(tools: ToolRegistry) -> None:
    bus = EventBus()
    got: list[Record] = []

    def broken(_: Record) -> None:
        raise RuntimeError("display bug")

    bus.subscribe(broken)
    bus.subscribe(got.append)

    final = await run_turn(
        [],
        "hi",
        llm=ScriptedLLM([assistant("hello")]),
        tools=tools,
        system=SYSTEM,
        events=bus,
        turn=1,
    )

    assert final == assistant("hello")
    assert [r.seq for r in got] == [1, 2, 3, 4]


# ---- token totals

STEP = Usage(input_tokens=100, output_tokens=10, cache_read_tokens=40, reasoning_tokens=3)


async def test_a_finished_turn_carries_the_sum_of_its_steps(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant(read("t1", "README.md")), assistant("3 lines")], usage=STEP)
    sink = RecordingSink()
    await run_turn([], "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    assert sink.events[-1] == TurnFinished(turn=1, steps=2, usage=STEP + STEP)


async def test_each_turn_has_its_own_total(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read("t1", "README.md")), assistant("a"), assistant("b")], usage=STEP
    )
    history: list[Message] = []
    sink = RecordingSink()
    await run_turn(history, "one", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    await run_turn(history, "two", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=2)
    finished = [event for event in sink.events if isinstance(event, TurnFinished)]
    assert [event.usage for event in finished] == [STEP + STEP, STEP]


async def test_no_total_when_the_llm_does_not_count_tokens(tools: ToolRegistry) -> None:
    sink = RecordingSink()
    await run_turn(
        [],
        "hi",
        llm=ScriptedLLM([assistant("hello")]),
        tools=tools,
        system=SYSTEM,
        events=sink,
        turn=1,
    )
    assert sink.events[-1] == TurnFinished(turn=1, steps=1, usage=None)


async def test_a_failed_turn_carries_what_the_replies_before_it_cost(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant(read("t1", "README.md"))], usage=STEP)  # step 2 has no reply
    sink = RecordingSink()
    with pytest.raises(ScriptExhaustedError):
        await run_turn([], "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    failed = sink.events[-1]
    assert isinstance(failed, TurnFailed)
    assert failed.usage == STEP


async def test_a_cancelled_turn_carries_what_the_replies_before_it_cost(
    tools: ToolRegistry,
) -> None:
    waiting = asyncio.Event()

    class OneThenHang:
        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            if len(messages) == 1:
                return LLMReply(assistant(read("t1", "README.md")), "tool_use", usage=STEP)
            waiting.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    sink = RecordingSink()
    task = asyncio.create_task(
        run_turn([], "go", llm=OneThenHang(), tools=tools, system=SYSTEM, events=sink, turn=1)
    )
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sink.events[-1] == TurnCancelled(turn=1, usage=STEP)


# ---- compaction


def big_reads(count: int) -> list[Message]:
    return [
        assistant(ToolUseBlock(id=f"t{n}", name="read_file", input={"path": "big.txt"}))
        for n in range(1, count + 1)
    ]


@pytest.fixture
def big_tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "big.txt").write_text("line\n" * 200)  # read_file returns ~2000 characters
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


async def test_old_results_are_cleared_right_before_the_call(big_tools: ToolRegistry) -> None:
    # Each call after a result is about 12 + 1100 tokens: over clear_at (960), and under
    # compact_at (1280) even before anything is cleared.
    llm = ScriptedLLM(
        [*big_reads(8), assistant("done")], usage=Usage(input_tokens=10, output_tokens=2)
    )
    sink = RecordingSink()
    history: list[Message] = []
    compactor = Compactor(Budget(context_tokens=1700, reply_tokens=100))
    await run_turn(
        history,
        "read",
        turn=1,
        llm=llm,
        tools=big_tools,
        system=SYSTEM,
        events=sink,
        compactor=compactor,
    )
    # Six results are the newest until the 7th comes, before call 8; the 8th, before call 9.
    cleared = [(n, e) for n, e in enumerate(sink.events) if isinstance(e, HistoryCleared)]
    assert [e.call_ids for _, e in cleared] == [("t1",), ("t2",)]
    for n, _ in cleared:
        assert isinstance(sink.events[n + 1], LLMRequested)
    assert [e.step for e in sink.events if isinstance(e, LLMRequested)] == list(range(1, 10))

    def first_result(call: int) -> str:
        return llm.calls[call].messages[2].tool_results[0].content

    assert not first_result(6).startswith(CLEARED_PREFIX)  # call 7
    assert first_result(7).startswith(f"{CLEARED_PREFIX}read_file path=big.txt returned ")
    assert history[:-1] == list(llm.calls[8].messages)


async def test_below_the_threshold_the_llm_gets_what_it_got_without(
    big_tools: ToolRegistry,
) -> None:
    plain = ScriptedLLM([*big_reads(8), assistant("done")])
    roomy = ScriptedLLM([*big_reads(8), assistant("done")])
    await run_turn([], "read", turn=1, llm=plain, tools=big_tools, system=SYSTEM)
    await run_turn(
        [],
        "read",
        turn=1,
        llm=roomy,
        tools=big_tools,
        system=SYSTEM,
        compactor=Compactor(Budget(context_tokens=128_000, reply_tokens=4096)),
    )
    assert roomy.calls == plain.calls


async def test_a_summary_comes_before_the_call_and_counts_in_the_turn(tmp_path: Path) -> None:
    no_tools = ToolRegistry([], ToolContext(tmp_path))
    llm = ScriptedLLM([assistant("one"), assistant("SUMMARY"), assistant("two")], usage=STEP)
    compactor = Compactor(Budget(context_tokens=200, reply_tokens=100))  # compact_at 80
    history: list[Message] = []
    first, second = RecordingSink(), RecordingSink()
    common = dict(llm=llm, tools=no_tools, system=SYSTEM, compactor=compactor)
    await run_turn(history, "a" * 300, turn=1, events=first, **common)  # type: ignore[arg-type]
    await run_turn(history, "b", turn=2, events=second, **common)  # type: ignore[arg-type]

    assert kinds(first) == ["turn.started", "llm.requested", "llm.replied", "turn.finished"]
    assert kinds(second) == [
        "turn.started",
        "history.compacted",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    assert llm.calls[1].system == SUMMARY_PROMPT
    assert history[0].text.startswith(SUMMARY_MARK)
    assert list(llm.calls[2].messages) == [
        compacted([user("a" * 300), assistant("one"), user("b")], "SUMMARY", 2)[0]
    ]
    assert second.events[-1] == TurnFinished(turn=2, steps=1, usage=STEP + STEP)


async def test_a_cancel_while_summarizing_cancels_the_turn(tmp_path: Path) -> None:
    asked = asyncio.Event()

    class HangsOnSummary:
        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            if system == SUMMARY_PROMPT:
                asked.set()
                await asyncio.Event().wait()
            return LLMReply(assistant("one"), "end_turn", usage=STEP)

    no_tools = ToolRegistry([], ToolContext(tmp_path))
    compactor = Compactor(Budget(context_tokens=200, reply_tokens=100))
    history: list[Message] = []
    llm = HangsOnSummary()
    await run_turn(
        history, "a" * 300, turn=1, llm=llm, tools=no_tools, system=SYSTEM, compactor=compactor
    )
    before = list(history)
    sink = RecordingSink()
    task = asyncio.create_task(
        run_turn(
            history,
            "b",
            turn=2,
            llm=llm,
            tools=no_tools,
            system=SYSTEM,
            events=sink,
            compactor=compactor,
        )
    )
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(sink) == ["turn.started", "turn.cancelled"]
    assert history == [*before, user("b")]

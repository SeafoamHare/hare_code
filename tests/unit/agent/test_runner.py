"""AgentRunner: one session's history, LLM, tools and event bus, with its turn in the background."""

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

import pytest

from hare_code.agent.compact import (
    CANCELLED,
    SUMMARY_MARK,
    SUMMARY_PROMPT,
    Budget,
    CompactionError,
    Compactor,
)
from hare_code.agent.events import (
    HistoryCompacted,
    McpLoaded,
    McpServer,
    MemoryLoaded,
    MemorySource,
    Record,
    SessionStarted,
    SkillsLoaded,
    SkillSource,
    TurnStarted,
)
from hare_code.agent.llm import LLMReply, ScriptedLLM
from hare_code.agent.messages import (
    Message,
    TextBlock,
    ToolUseBlock,
    assistant,
    validate_history,
)
from hare_code.agent.recorder import JsonlRecorder, read_records
from hare_code.agent.runner import AgentRunner, RunnerClosedError, TurnInProgressError
from hare_code.agent.skills import SkillError, SkillSet
from hare_code.agent.tools import ToolContext, ToolRegistry, ToolSpec, default_tools, skill_tools
from hare_code.agent.tools.executor import LocalExecutor

SYSTEM = "You are hare."


class HangingLLM:
    """Never answers: a turn that is still running."""

    def __init__(self) -> None:
        self.waiting = asyncio.Event()

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)
        self.waiting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class Collect:
    def __init__(self) -> None:
        self.records: list[Record] = []

    def __call__(self, record: Record) -> None:
        self.records.append(record)

    @property
    def kinds(self) -> list[str]:
        return [r.event.type for r in self.records]

    @property
    def seqs(self) -> list[int]:
        return [r.seq for r in self.records]


@pytest.fixture
def tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


def scripted(
    tools: ToolRegistry,
    *replies: Message,
    replay_size: int = 1000,
    recorder: JsonlRecorder | None = None,
) -> AgentRunner:
    return AgentRunner(
        llm=ScriptedLLM(replies),
        tools=tools,
        system=SYSTEM,
        replay_size=replay_size,
        recorder=recorder,
    )


def hanging(tools: ToolRegistry, llm: HangingLLM | None = None) -> AgentRunner:
    return AgentRunner(llm=llm or HangingLLM(), tools=tools, system=SYSTEM)


async def run(runner: AgentRunner, *texts: str) -> None:
    for text in texts:
        await runner.start_turn(text)
        await runner.wait()


# ---- turns ----


async def test_start_turn_returns_once_the_turn_has_started(tools: ToolRegistry) -> None:
    runner = hanging(tools)
    seen = Collect()
    runner.subscribe(seen)

    turn = await runner.start_turn("hi")

    # No await yet, and turn.started is already out: a cancel now still gets turn.cancelled.
    assert turn == 1
    assert seen.kinds == ["turn.started", "llm.requested"]
    assert runner.turn_running
    await runner.aclose()


async def test_the_caller_does_not_wait_for_the_turn(tools: ToolRegistry) -> None:
    # In hare-core the caller is a request handler: turn.start must answer at once.
    llm = HangingLLM()
    runner = hanging(tools, llm)

    await runner.start_turn("hi")
    await asyncio.wait_for(llm.waiting.wait(), timeout=1)

    assert runner.turn_running
    await runner.aclose()


async def test_turns_are_numbered_and_share_the_history(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"))

    assert await runner.start_turn("first") == 1
    await runner.wait()
    assert await runner.start_turn("second") == 2
    await runner.wait()

    assert runner.turns == 2
    assert not runner.turn_running
    assert [m.role for m in runner.history] == ["user", "assistant", "user", "assistant"]


async def test_one_turn_at_a_time(tools: ToolRegistry) -> None:
    runner = hanging(tools)
    await runner.start_turn("first")

    with pytest.raises(TurnInProgressError):
        await runner.start_turn("second")

    assert runner.turns == 1
    await runner.aclose()


async def test_cancel_stops_the_turn_and_the_session_goes_on(tools: ToolRegistry) -> None:
    llm = HangingLLM()
    runner = hanging(tools, llm)
    seen = Collect()
    runner.subscribe(seen)
    await runner.start_turn("first")
    await llm.waiting.wait()

    assert runner.cancel()
    await runner.wait()

    assert seen.kinds[-1] == "turn.cancelled"
    assert not runner.turn_running
    assert not runner.cancel()  # nothing left to cancel
    validate_history(runner.history)
    await runner.aclose()


async def test_cancel_right_after_start_still_ends_the_turn(tools: ToolRegistry) -> None:
    runner = hanging(tools)
    seen = Collect()
    runner.subscribe(seen)

    await runner.start_turn("hi")
    runner.cancel()
    await runner.wait()

    assert seen.kinds == ["turn.started", "llm.requested", "turn.cancelled"]


async def test_a_failed_turn_is_logged_not_raised(
    tools: ToolRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    failing = scripted(tools)  # an empty script: the first call fails
    seen = Collect()
    failing.subscribe(seen)

    await failing.start_turn("hi")
    await failing.wait()  # does not raise
    await asyncio.sleep(0)  # let the task's done callback run

    assert seen.kinds[-1] == "turn.failed"
    assert any(r.message == "turn failed" and r.exc_info for r in caplog.records)
    assert not failing.turn_running


async def test_the_session_survives_a_failed_turn(tools: ToolRegistry) -> None:
    runner = scripted(tools)  # the script runs out at once: every turn fails
    seen = Collect()
    runner.subscribe(seen)

    await run(runner, "first", "second")

    assert seen.kinds.count("turn.failed") == 2
    assert runner.turns == 2


async def test_wait_without_a_turn_returns(tools: ToolRegistry) -> None:
    await scripted(tools).wait()


def test_bad_settings_are_refused(tools: ToolRegistry) -> None:
    with pytest.raises(ValueError, match="max_steps"):
        AgentRunner(llm=ScriptedLLM([]), tools=tools, system=SYSTEM, max_steps=0)
    with pytest.raises(ValueError, match="replay_size"):
        scripted(tools, replay_size=0)


# ---- subscribe and replay ----
# Each finished turn emits 4 events: turn.started, llm.requested, llm.replied, turn.finished.


async def test_subscribe_without_since_seq_gets_only_new_events(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"))
    await run(runner, "first", "second")
    seen = Collect()

    sub = runner.subscribe(seen)

    assert (sub.last_seq, sub.replay_from) == (8, None)
    assert seen.records == []


async def test_since_seq_zero_replays_everything_then_goes_live(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"), assistant("three"))
    await run(runner, "first", "second")
    seen = Collect()

    sub = runner.subscribe(seen, since_seq=0)
    await run(runner, "third")

    assert (sub.last_seq, sub.replay_from) == (8, 1)
    assert seen.seqs == list(range(1, 13))  # each event once, in order, no gap


async def test_since_seq_replays_only_what_came_after(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"))
    await run(runner, "first", "second")
    seen = Collect()

    sub = runner.subscribe(seen, since_seq=5)

    assert sub.replay_from == 6
    assert seen.seqs == [6, 7, 8]


async def test_replay_from_shows_what_left_the_buffer(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"), replay_size=3)
    await run(runner, "first", "second")
    seen = Collect()

    sub = runner.subscribe(seen, since_seq=0)

    # Asked from 1, got from 6: events 1..5 are only in the session file now.
    assert sub.replay_from == 6
    assert seen.seqs == [6, 7, 8]


async def test_since_seq_at_or_past_the_end_replays_nothing(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"))
    await run(runner, "first")
    for since_seq in (4, 99):
        seen = Collect()
        assert runner.subscribe(seen, since_seq=since_seq).replay_from is None
        assert seen.records == []


async def test_unsubscribe_stops_the_events(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("one"))
    seen = Collect()
    runner.subscribe(seen).unsubscribe()

    await run(runner, "hi")

    assert seen.records == []


async def test_a_broken_subscriber_does_not_stop_the_replay_or_the_turn(
    tools: ToolRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    runner = scripted(tools, assistant("one"), assistant("two"))
    await run(runner, "first")

    def broken(_: Record) -> None:
        raise RuntimeError("display crashed")

    later = Collect()
    runner.subscribe(broken, since_seq=0)  # does not raise
    runner.subscribe(later)
    await run(runner, "second")

    assert later.kinds[-1] == "turn.finished"
    assert any(r.message == "event handler failed" for r in caplog.records)


# ---- session file and closing ----


async def test_every_event_goes_to_the_session_file(tools: ToolRegistry, tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    read = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md"})
    runner = scripted(
        tools, assistant("Reading", read), assistant("3 lines"), recorder=JsonlRecorder(path)
    )
    seen = Collect()
    runner.subscribe(seen)

    await run(runner, "How long is README.md?")
    await runner.aclose()

    assert list(read_records(path)) == seen.records


async def test_memory_loaded_comes_right_after_the_opening(tools: ToolRegistry) -> None:
    opening = SessionStarted(
        session_id="s-1",
        workspace="/work",
        llm="echo",
        model=None,
        bash="off",
        write="off",
        max_steps=20,
        task_list=None,
    )
    loaded = MemoryLoaded(
        sources=(
            MemorySource(
                layer="project",
                kind="instructions",
                path="/work/HARE.md",
                size=5,
                sha256="0" * 64,
                truncated=False,
                error=None,
            ),
        )
    )
    runner = AgentRunner(
        llm=ScriptedLLM([assistant("hi")]),
        tools=tools,
        system=SYSTEM,
        opening=opening,
        memory=loaded,
    )
    assert runner.opening_seq == 1
    seen = Collect()
    runner.subscribe(seen, since_seq=runner.opening_seq)  # what a chat shows at its start
    await run(runner, "hello")
    await runner.aclose()
    assert [r.event.type for r in seen.records][:2] == ["memory.loaded", "turn.started"]


async def test_skills_then_mcp_loaded_come_after_memory_loaded_and_before_any_turn(
    tools: ToolRegistry,
) -> None:
    opening = SessionStarted(
        session_id="s-1",
        workspace="/work",
        llm="echo",
        model=None,
        bash="off",
        write="off",
        max_steps=20,
        task_list=None,
    )
    memory = MemoryLoaded(
        sources=(
            MemorySource(
                layer="project",
                kind="instructions",
                path="/work/HARE.md",
                size=5,
                sha256="0" * 64,
                truncated=False,
                error=None,
            ),
        )
    )
    skills = SkillsLoaded(
        sources=(
            SkillSource(
                layer="global",
                name="pdf-report",
                path="~/.hare/skills/pdf-report/SKILL.md",
                status="listed",
                size=90,
                sha256="1" * 64,
                error=None,
            ),
        )
    )
    runner = AgentRunner(
        llm=ScriptedLLM([assistant("hi")]),
        tools=tools,
        system=SYSTEM,
        opening=opening,
        memory=memory,
        skills=skills,
        mcp=McpLoaded(
            servers=(
                McpServer(
                    name="fetch",
                    status="ready",
                    protocol_version="2025-11-25",
                    server=None,
                    tools=("mcp__fetch__fetch",),
                    skipped=(),
                    error=None,
                ),
            )
        ),
    )
    seen = Collect()
    runner.subscribe(seen, since_seq=runner.opening_seq)
    await run(runner, "hello")
    await runner.aclose()
    assert [r.event.type for r in seen.records][:4] == [
        "memory.loaded",
        "skills.loaded",
        "mcp.loaded",
        "turn.started",
    ]


def test_without_an_opening_there_is_no_opening_seq(tools: ToolRegistry) -> None:
    assert scripted(tools).opening_seq is None


async def test_aclose_cancels_the_turn_and_closes_the_session_file(
    tools: ToolRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "session.jsonl"
    llm = HangingLLM()
    runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM, recorder=JsonlRecorder(path))
    await runner.start_turn("hi")
    await llm.waiting.wait()

    with caplog.at_level(logging.WARNING):
        await runner.aclose()
        await runner.aclose()  # twice is harmless

    assert [r.event.type for r in read_records(path)][-1] == "turn.cancelled"
    assert not runner.turn_running
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]  # closing is normal
    with pytest.raises(RunnerClosedError):
        await runner.start_turn("again")


# ---- compaction asked for ----

ROOMY = Budget(context_tokens=128_000, reply_tokens=100)  # never compacts by itself


class SummaryHangs:
    """Answers each turn with a line; never answers a summary call."""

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


def compacting(tools: ToolRegistry, llm: object, *, compactor: bool = True) -> AgentRunner:
    return AgentRunner(
        llm=llm,  # type: ignore[arg-type]
        tools=tools,
        system=SYSTEM,
        compactor=Compactor(ROOMY) if compactor else None,
    )


async def test_start_compaction_summarizes_all_but_the_last_turn(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant("one"), assistant("two"), assistant("S"), assistant("three")])
    runner = compacting(tools, llm)
    seen = Collect()
    runner.subscribe(seen)
    await run(runner, "a" * 300, "b")  # longer than the summary and its mark, so it pays

    assert runner.start_compaction("the API") == 1
    await runner.wait()

    [event] = [r.event for r in seen.records if isinstance(r.event, HistoryCompacted)]
    assert (event.turn, event.summary, event.focus) == (None, "S", "the API")
    first = runner.history[0].content[0]
    assert isinstance(first, TextBlock) and first.text.startswith(SUMMARY_MARK)
    assert len(runner.history) == 2  # the summary with b, and two
    validate_history([*runner.history[:1]])

    assert await runner.start_turn("c") == 3  # numbered on from the turns, not the history
    await runner.wait()
    assert seen.kinds[-1] == "turn.finished"


async def test_no_turn_starts_while_compacting_and_cancel_stops_it(tools: ToolRegistry) -> None:
    llm = SummaryHangs()
    runner = compacting(tools, llm)
    seen = Collect()
    runner.subscribe(seen)
    await run(runner, "a", "b")
    before = runner.history

    runner.start_compaction()
    await llm.summarizing.wait()
    assert runner.turn_running
    with pytest.raises(TurnInProgressError, match="compacting"):
        await runner.start_turn("c")
    with pytest.raises(TurnInProgressError, match="compacting"):
        runner.start_compaction()

    assert runner.cancel()
    await runner.wait()

    [event] = [r.event for r in seen.records if isinstance(r.event, HistoryCompacted)]
    assert (event.turn, event.error) == (None, CANCELLED)
    assert runner.history == before
    assert await runner.start_turn("c") == 3
    await runner.wait()
    await runner.aclose()


async def test_start_compaction_is_refused_when_it_cannot_run(tools: ToolRegistry) -> None:
    off = compacting(tools, ScriptedLLM([assistant("one"), assistant("two")]), compactor=False)
    await run(off, "a", "b")
    with pytest.raises(CompactionError, match="HARE_CONTEXT_TOKENS=0"):
        off.start_compaction()

    alone = compacting(tools, ScriptedLLM([assistant("one")]))
    await run(alone, "a")
    with pytest.raises(CompactionError, match="nothing to compact yet"):
        alone.start_compaction()
    assert not alone.turn_running

    busy = hanging(tools)
    await busy.start_turn("a")
    with pytest.raises(TurnInProgressError, match="turn 1"):
        busy.start_compaction()
    await busy.aclose()
    with pytest.raises(RunnerClosedError):
        busy.start_compaction()


async def test_aclose_stops_a_compaction(
    tools: ToolRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    llm = SummaryHangs()
    runner = compacting(tools, llm)
    await run(runner, "a", "b")
    runner.start_compaction()
    await llm.summarizing.wait()

    with caplog.at_level(logging.WARNING):
        await runner.aclose()

    assert not runner.turn_running
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_subagent_s_turn_is_not_a_turn_of_the_session(tools: ToolRegistry) -> None:
    """A subagent's events go through the session's bus, its turn 1 among them
    (docs/design/subagents.md 6): the session's turns are its own agent's."""
    from hare_code.agent.events import TurnStarted

    runner = scripted(tools, assistant("hi"))
    runner._bus.emit(TurnStarted(agent="1", turn=1, text="look"))
    assert runner.turns == 0
    assert await runner.start_turn("hello") == 1
    await runner.wait()
    assert runner.turns == 1
    await runner.aclose()


def test_a_bus_from_outside_must_go_on_from_the_restored_seq(tools: ToolRegistry) -> None:
    """The root Spawner is given the bus before the runner exists (agent_setup)."""
    from hare_code.agent.events import EventBus, TurnStarted

    with pytest.raises(ValueError, match="the bus goes on from seq 3, not 0"):
        AgentRunner(llm=ScriptedLLM([]), tools=tools, system=SYSTEM, bus=EventBus(last_seq=3))
    bus = EventBus()
    runner = AgentRunner(llm=ScriptedLLM([]), tools=tools, system=SYSTEM, bus=bus)
    seen: list[Record] = []
    runner.subscribe(seen.append)
    bus.emit(TurnStarted(agent="1", turn=1, text="a subagent's"))
    assert [r.seq for r in seen] == [1]


async def test_a_turn_for_a_skill_sends_it_and_records_what_was_typed(tmp_path: Path) -> None:
    folder = tmp_path / "skills" / "release"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: release\ndescription: cut one\n---\n\nTag it.\n")
    skills = SkillSet.load(skills_dir=tmp_path / "skills", workspace=tmp_path)
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path, skills=skills))
    runner = scripted(tools, assistant("done"))
    seen = Collect()
    runner.subscribe(seen)
    await runner.start_turn(" v1.2 ", skill="release")
    await runner.wait()
    await runner.aclose()
    (started,) = (r.event for r in seen.records if isinstance(r.event, TurnStarted))
    assert (started.skill, started.typed) == ("release", "v1.2")
    assert "Tag it." in started.text and started.text.endswith("v1.2")


async def test_a_skill_the_session_lacks_starts_no_turn(tools: ToolRegistry) -> None:
    runner = scripted(tools, assistant("done"))
    with pytest.raises(SkillError):
        await runner.start_turn("", skill="release")
    assert not runner.turn_running
    await runner.start_turn("hi")  # still turn 1: the refused one did not count
    await runner.wait()
    await runner.aclose()


def _release_skills(tmp_path: Path) -> SkillSet:
    folder = tmp_path / "skills" / "release"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: release\ndescription: cut one\n---\n\nTag it.\n")
    return SkillSet.load(skills_dir=tmp_path / "skills", workspace=tmp_path)


async def test_the_llm_is_sent_the_skill_and_the_typed_words(tmp_path: Path) -> None:
    skills = _release_skills(tmp_path)
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path, skills=skills))
    llm = ScriptedLLM([assistant("done")])
    runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM)
    await runner.start_turn(" v1.2 ", skill="release")
    await runner.wait()
    await runner.aclose()
    (call,) = llm.calls
    (first,) = call.messages
    assert first.role == "user"
    assert first.text.startswith('The user asked you to use the skill "release".')
    assert "Tag it." in first.text
    assert first.text.endswith("v1.2")
    assert "/release" not in first.text and "$ARGUMENTS" not in first.text


async def test_a_turn_without_the_skill_argument_sends_the_text_as_typed(tmp_path: Path) -> None:
    skills = _release_skills(tmp_path)
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path, skills=skills))
    llm = ScriptedLLM([assistant("done")])
    runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM)
    await runner.start_turn("/release v1.2")
    await runner.wait()
    await runner.aclose()
    (first,) = llm.calls[0].messages
    assert first.text == "/release v1.2"


async def test_a_skill_the_model_loads_reaches_its_next_call(tmp_path: Path) -> None:
    skills = _release_skills(tmp_path)
    tools = ToolRegistry([*default_tools(), *skill_tools()], ToolContext(tmp_path, skills=skills))
    llm = ScriptedLLM(
        [
            assistant(ToolUseBlock(id="t1", name="skill", input={"name": "release"})),
            assistant("done"),
        ]
    )
    runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM + "\n\n" + skills.render())
    await runner.start_turn("cut a release")
    await runner.wait()
    await runner.aclose()
    first, second = llm.calls
    assert "- release (global): cut one" in first.system
    assert "skill" in {spec.name for spec in first.tools}
    (result,) = second.messages[-1].tool_results
    assert result.tool_use_id == "t1" and not result.is_error
    assert "Tag it." in result.content


# ---- while a turn's skill is being read, which a sandbox may take a while to do


class SlowSkills(LocalExecutor):
    """Reads a skill only once `go` is set."""

    def __init__(self) -> None:
        self.reading = asyncio.Event()
        self.go = asyncio.Event()

    async def read_skill(self, name: str, context: ToolContext) -> str:
        self.reading.set()
        await self.go.wait()
        return await super().read_skill(name, context)


async def start_reading(
    tmp_path: Path,
) -> tuple[AgentRunner, SlowSkills, asyncio.Task[int], Collect]:
    slow = SlowSkills()
    context = ToolContext(tmp_path, skills=_release_skills(tmp_path), executor=slow)
    runner = scripted(ToolRegistry(default_tools(), context), assistant("done"))
    seen = Collect()
    runner.subscribe(seen)
    starting = asyncio.create_task(runner.start_turn("", skill="release"))
    await slow.reading.wait()
    return runner, slow, starting, seen


async def test_nothing_else_starts_while_a_skill_is_read(tmp_path: Path) -> None:
    runner, slow, starting, _ = await start_reading(tmp_path)
    assert runner.turn_running
    with pytest.raises(TurnInProgressError, match="turn 1 is starting"):
        await runner.start_turn("me first")
    with pytest.raises(TurnInProgressError, match="turn 1 is starting"):
        runner.start_compaction()
    slow.go.set()
    assert await starting == 1
    await runner.wait()
    assert runner.turns == 1
    await runner.aclose()


@pytest.mark.parametrize("read_already", [False, True])
async def test_a_cancel_while_the_skill_is_read_starts_no_turn(
    tmp_path: Path, read_already: bool
) -> None:
    runner, slow, starting, seen = await start_reading(tmp_path)
    if read_already:  # the reading is over, but start_turn has not gone on yet
        cancelled: list[bool] = []
        assert runner._reading is not None
        runner._reading.add_done_callback(lambda _: cancelled.append(runner.cancel()))
        slow.go.set()
        await asyncio.wait({starting})
        assert cancelled == [True]
    else:
        assert runner.cancel()
    with pytest.raises(SkillError, match="the turn was cancelled"):
        await starting
    assert not runner.turn_running
    assert [r for r in seen.records if isinstance(r.event, TurnStarted)] == []
    await runner.aclose()


async def test_closing_while_the_skill_is_read_starts_no_turn(tmp_path: Path) -> None:
    runner, _, starting, seen = await start_reading(tmp_path)
    async with asyncio.timeout(1):
        await runner.aclose()
        with pytest.raises(RunnerClosedError):
            await starting
    assert [r for r in seen.records if isinstance(r.event, TurnStarted)] == []


async def test_cancelling_whoever_starts_the_turn_ends_the_reading(tmp_path: Path) -> None:
    runner, slow, starting, _ = await start_reading(tmp_path)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert not runner.turn_running
    slow.go.set()
    assert await runner.start_turn("", skill="release") == 1
    await runner.wait()
    await runner.aclose()

"""The same tool failure again and again in one turn: a hint the second time, the end of the
turn the third (docs/design/tasks.md 4.4, point 2)."""

from pathlib import Path

import pytest

from hare_code.agent.events import RecordingSink, ToolFinished, TurnFailed, TurnFinished
from hare_code.agent.llm import ScriptedLLM
from hare_code.agent.loop import (
    REPEATED_HINT,
    REPEATED_STOP,
    RepeatedToolFailureError,
    run_turn,
)
from hare_code.agent.messages import Message, ToolUseBlock, assistant, validate_history
from hare_code.agent.tools import ToolContext, ToolRegistry, default_tools

SYSTEM = "You are hare."
MISSING = "file not found: missing.md"


def read(tool_use_id: str, path: str) -> ToolUseBlock:
    return ToolUseBlock(id=tool_use_id, name="read_file", input={"path": path})


def results(sink: RecordingSink) -> list[str]:
    return [e.result.content for e in sink.events if isinstance(e, ToolFinished)]


@pytest.fixture
def tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "README.md").write_text("a\n")
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


async def test_second_identical_failure_gets_a_hint(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read("t1", "missing.md")), assistant(read("t2", "missing.md")), assistant("ok")]
    )
    sink = RecordingSink()
    await run_turn([], "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    assert results(sink) == [MISSING, f"{MISSING}\n{REPEATED_HINT}"]
    assert sink.events[-1] == TurnFinished(turn=1, steps=3)


async def test_third_identical_failure_ends_the_turn(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read(f"t{n}", "missing.md")) for n in range(1, 4)] + [assistant("unused")]
    )
    history: list[Message] = []
    sink = RecordingSink()
    with pytest.raises(RepeatedToolFailureError):
        await run_turn(history, "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    assert len(llm.calls) == 3  # not the 20 steps of the step limit
    assert sink.events[-1] == TurnFailed(
        turn=1,
        error=(
            "RepeatedToolFailureError: read_file failed 3 times in this turn "
            f"with the same error: {MISSING}"
        ),
    )
    # The history ends with the third result, so the next turn can go on from it.
    validate_history(history)
    assert history[-1].tool_results[-1].content == f"{MISSING}\n{REPEATED_STOP}"


async def test_every_call_of_the_last_reply_is_answered(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [
            assistant(read("t1", "missing.md"), read("t2", "missing.md")),
            assistant(read("t3", "missing.md"), read("t4", "README.md")),
        ]
    )
    history: list[Message] = []
    sink = RecordingSink()
    with pytest.raises(RepeatedToolFailureError):
        await run_turn(history, "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    assert [r.tool_use_id for r in history[-1].tool_results] == ["t3", "t4"]
    assert results(sink) == [
        MISSING,
        f"{MISSING}\n{REPEATED_HINT}",
        f"{MISSING}\n{REPEATED_STOP}",
        "     1\ta",
    ]


async def test_different_errors_are_not_repeats(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read(f"t{n}", f"missing-{n}.md")) for n in range(1, 4)] + [assistant("ok")]
    )
    sink = RecordingSink()
    await run_turn([], "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)

    assert results(sink) == [f"file not found: missing-{n}.md" for n in range(1, 4)]
    assert sink.events[-1] == TurnFinished(turn=1, steps=4)


async def test_a_success_in_between_does_not_reset_the_count(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [
            assistant(read("t1", "missing.md")),
            assistant(read("t2", "README.md")),
            assistant(read("t3", "missing.md")),
            assistant("ok"),
        ]
    )
    sink = RecordingSink()
    await run_turn([], "go", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    assert results(sink)[2] == f"{MISSING}\n{REPEATED_HINT}"


async def test_each_turn_counts_afresh(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [
            assistant(read("t1", "missing.md")),
            assistant(read("t2", "missing.md")),
            assistant("first done"),
            assistant(read("t3", "missing.md")),
            assistant("second done"),
        ]
    )
    history: list[Message] = []
    sink = RecordingSink()
    await run_turn(history, "one", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=1)
    await run_turn(history, "two", llm=llm, tools=tools, system=SYSTEM, events=sink, turn=2)
    assert results(sink)[2] == MISSING

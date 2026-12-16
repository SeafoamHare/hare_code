"""run_turn with a ScriptedLLM and the real read_file: the exact history it builds, and that it
stays valid when a turn fails."""

import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import BaseModel

from hare_code.agent.llm import LLMReply, ScriptedLLM
from hare_code.agent.loop import (
    CUT_OFF,
    INTERRUPTED,
    INTERRUPTED_IDEMPOTENT,
    NOT_STARTED,
    MaxStepsExceededError,
    run_turn,
)
from hare_code.agent.messages import (
    HistoryError,
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
    validate_history,
)
from hare_code.agent.tools import Effect, Tool, ToolContext, ToolRegistry, ToolSpec, default_tools

SYSTEM = "You are hare."
README = "     1\ta\n     2\tb\n     3\tc"
RUNBOOK = "     1\tx\n     2\ty"


def read(tool_use_id: str, path: str) -> ToolUseBlock:
    return ToolUseBlock(id=tool_use_id, name="read_file", input={"path": path})


def ok(tool_use_id: str, content: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=tool_use_id, content=content)


@pytest.fixture
def tools(tmp_path: Path) -> ToolRegistry:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "RUNBOOK.md").write_text("x\ny\n")
    return ToolRegistry(default_tools(), ToolContext(tmp_path))


async def test_no_tools_is_one_call(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant("hello")])
    history: list[Message] = []

    final = await run_turn(history, "hi", llm=llm, tools=tools, system=SYSTEM, turn=1)

    assert final == assistant("hello")
    assert history == [user("hi"), assistant("hello")]
    assert llm.calls[0].system == SYSTEM
    assert llm.calls[0].tools == tools.specs()


async def test_tool_round_builds_the_designed_history(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant("Reading", read("t1", "README.md")), assistant("3 lines")])
    history: list[Message] = []

    await run_turn(
        history, "How many lines in README?", llm=llm, tools=tools, system=SYSTEM, turn=1
    )

    assert history == [
        user("How many lines in README?"),
        assistant("Reading", read("t1", "README.md")),
        user(ok("t1", README)),
        assistant("3 lines"),
    ]
    # the second call saw the tool result as its last message
    assert llm.calls[1].messages == tuple(history[:3])


async def test_parallel_calls_share_one_result_message(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read("t1", "README.md"), read("t2", "docs/RUNBOOK.md")), assistant("3 and 2")]
    )
    history: list[Message] = []

    await run_turn(history, "Both?", llm=llm, tools=tools, system=SYSTEM, turn=1)

    assert history[2] == user(ok("t1", README), ok("t2", RUNBOOK))


async def test_tool_error_goes_back_to_the_model(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant(read("t1", "missing.md")), assistant("That file does not exist")])
    history: list[Message] = []

    await run_turn(history, "Read missing.md", llm=llm, tools=tools, system=SYSTEM, turn=1)

    assert history[2] == user(
        ToolResultBlock(tool_use_id="t1", content="file not found: missing.md", is_error=True)
    )
    assert history[-1] == assistant("That file does not exist")


async def test_next_turn_appends_to_the_same_history(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [
            assistant(read("t1", "README.md")),
            assistant("3 lines"),
            assistant(read("t2", "docs/RUNBOOK.md")),
            assistant("2 lines"),
        ]
    )
    history: list[Message] = []

    await run_turn(history, "README?", llm=llm, tools=tools, system=SYSTEM, turn=1)
    await run_turn(history, "RUNBOOK?", llm=llm, tools=tools, system=SYSTEM, turn=2)

    assert [m.role for m in history] == ["user", "assistant"] * 4
    assert history[4] == user("RUNBOOK?")
    assert llm.calls[2].messages == tuple(history[:5])  # the model saw the whole first turn


async def test_step_limit_leaves_a_valid_history(tools: ToolRegistry) -> None:
    llm = ScriptedLLM(
        [assistant(read("t1", "README.md")), assistant(read("t2", "README.md")), assistant("ok")]
    )
    history: list[Message] = []

    with pytest.raises(MaxStepsExceededError, match="2 LLM calls"):
        await run_turn(
            history, "loop forever", llm=llm, tools=tools, system=SYSTEM, max_steps=2, turn=1
        )
    validate_history(history)
    assert history[-1] == user(ok("t2", README))

    # the next turn's text joins the leftover user message instead of making a second one
    await run_turn(history, "stop now", llm=llm, tools=tools, system=SYSTEM, turn=2)
    assert history[-2] == user(ok("t2", README), "stop now")
    assert history[-1] == assistant("ok")


@pytest.mark.parametrize(
    ("idempotent", "running"), [(False, INTERRUPTED), (True, INTERRUPTED_IDEMPOTENT)]
)
async def test_cancel_mid_tool_answers_every_tool_use(
    tmp_path: Path, idempotent: bool, running: str
) -> None:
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
            Tool("hang", "hang", NoInput, hang, effect=Effect.READ, idempotent=idempotent),
        ],
        ToolContext(tmp_path),
    )
    calls = [
        ToolUseBlock(id="t1", name="quick", input={}),
        ToolUseBlock(id="t2", name="hang", input={}),
        ToolUseBlock(id="t3", name="quick", input={}),
    ]
    llm = ScriptedLLM([assistant(*calls)])
    history: list[Message] = []

    task = asyncio.create_task(run_turn(history, "go", llm=llm, tools=tools, system=SYSTEM, turn=1))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    validate_history(history)
    assert history[-1] == user(
        ok("t1", "fast"),
        ToolResultBlock(tool_use_id="t2", content=running, is_error=True),  # was running
        ToolResultBlock(tool_use_id="t3", content=NOT_STARTED, is_error=True),
    )


async def test_max_steps_must_be_positive(tools: ToolRegistry) -> None:
    with pytest.raises(ValueError, match="max_steps"):
        await run_turn(
            [], "hi", llm=ScriptedLLM([]), tools=tools, system=SYSTEM, max_steps=0, turn=1
        )


async def test_a_reused_tool_use_id_is_refused_and_the_history_stays_valid(
    tools: ToolRegistry,
) -> None:
    llm = ScriptedLLM(
        [assistant(read("t1", "README.md")), assistant(read("t1", "README.md")), assistant("ok")]
    )
    history: list[Message] = []

    with pytest.raises(HistoryError, match=r"reused tool_use id\(s\) \['t1'\]"):
        await run_turn(history, "read twice", llm=llm, tools=tools, system=SYSTEM, turn=1)
    validate_history(history)
    assert history[-1] == user(ok("t1", README))  # the second reply never joined

    # the session is not poisoned: the next turn goes through
    await run_turn(history, "go on", llm=llm, tools=tools, system=SYSTEM, turn=2)
    assert history[-1] == assistant("ok")


async def test_an_id_repeated_within_one_reply_is_refused(tools: ToolRegistry) -> None:
    llm = ScriptedLLM([assistant(read("t1", "README.md"), read("t1", "docs/RUNBOOK.md"))])
    history: list[Message] = []

    with pytest.raises(HistoryError, match="t1"):
        await run_turn(history, "read both", llm=llm, tools=tools, system=SYSTEM, turn=1)
    assert history == [user("read both")]


class CutOffLLM:
    """A ScriptedLLM whose replies at the given call numbers (1-based) hit max_tokens."""

    def __init__(self, script: list[Message], cut_off: set[int]) -> None:
        self.inner = ScriptedLLM(script)
        self._cut_off = cut_off

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        reply = await self.inner.complete(system=system, messages=messages, tools=tools)
        if len(self.inner.calls) in self._cut_off:
            return LLMReply(message=reply.message, stop_reason="max_tokens")
        return reply


async def test_tool_calls_cut_off_by_max_tokens_are_not_run(tools: ToolRegistry) -> None:
    cut = assistant(read("t1", "README.md"), read("t2", "docs/RUNBOOK.md"))
    llm = CutOffLLM([cut, assistant("smaller then")], cut_off={1})
    history: list[Message] = []

    await run_turn(history, "read both", llm=llm, tools=tools, system=SYSTEM, turn=1)

    assert history == [
        user("read both"),
        cut,
        user(
            ToolResultBlock(tool_use_id="t1", content=CUT_OFF, is_error=True),
            ToolResultBlock(tool_use_id="t2", content=CUT_OFF, is_error=True),
        ),
        assistant("smaller then"),
    ]


async def test_a_text_reply_cut_off_by_max_tokens_still_ends_the_turn(
    tools: ToolRegistry,
) -> None:
    llm = CutOffLLM([assistant("The answer is")], cut_off={1})
    history: list[Message] = []

    final = await run_turn(history, "hi", llm=llm, tools=tools, system=SYSTEM, turn=1)

    assert final == assistant("The answer is")
    assert len(llm.inner.calls) == 1

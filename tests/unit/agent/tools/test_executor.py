"""Executor: the registry runs a tool's own code only through it, with all it needs in the
arguments, so that a call can run outside this process (docs/adr/0013)."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from tests.sandboxes import leased

from hare_code.agent.approval import Shown, allow_all
from hare_code.agent.events import RecordingSink, SubagentFinished
from hare_code.agent.llm import ScriptedLLM
from hare_code.agent.messages import ToolUseBlock, assistant
from hare_code.agent.policy import Policy, Rule, Subject
from hare_code.agent.subagents.spawner import Spawner
from hare_code.agent.tools import READ_FILE, Effect, Tool, ToolContext, ToolError, ToolRegistry
from hare_code.agent.tools.base import CURRENT_CALL_ID, CURRENT_SHOWN, CURRENT_TURN
from hare_code.agent.tools.executor import LocalExecutor
from hare_code.agent.tools.registry import without_code
from hare_code.sandbox.client import Endpoint, SandboxExecutor, sandboxed


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str


async def not_here(*_: Any) -> Any:
    raise AssertionError("the registry ran the tool's own code itself")


# Every function of it fails: a call only works when the executor answers for all three.
ELSEWHERE = Tool(
    "elsewhere",
    "Runs somewhere else",
    RunInput,
    not_here,
    effect=Effect.SYSTEM,
    describe=not_here,
    subject=not_here,
)

SHOWN = Shown("make", "build it", diff="-old\n+new", base="sha")


class FakeExecutor:
    """Answers every step without the tool, and records what it was given."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.steps: list[str] = []
        self.args: list[BaseModel] = []
        self.contexts: list[ToolContext] = []
        self.ran: list[tuple[str, int, Shown | None]] = []
        self._error = error

    def _step(self, step: str, args: BaseModel, context: ToolContext) -> None:
        self.steps.append(step)
        self.args.append(args)
        self.contexts.append(context)

    async def subject(self, tool: Tool[Any], args: BaseModel, context: ToolContext) -> Subject:
        self._step("subject", args, context)
        return Subject("resolved elsewhere", "command")

    async def describe(self, tool: Tool[Any], args: BaseModel, context: ToolContext) -> Shown:
        self._step("describe", args, context)
        return SHOWN

    async def run(
        self,
        tool: Tool[Any],
        args: BaseModel,
        context: ToolContext,
        *,
        call_id: str,
        turn: int,
        shown: Shown | None,
    ) -> str:
        self._step("run", args, context)
        self.ran.append((call_id, turn, shown))
        if self._error is not None:
            raise self._error
        return "ran elsewhere"

    async def read_skill(self, name: str, context: ToolContext) -> str:
        return f"skill {name}, read elsewhere"


def call(name: str = "elsewhere", **tool_input: Any) -> ToolUseBlock:
    return ToolUseBlock(id="t1", name=name, input=tool_input or {"command": "make"})


async def test_every_step_goes_through_the_executor(tmp_path: Path) -> None:
    executor = FakeExecutor()
    context = ToolContext(tmp_path, approver=allow_all, executor=executor)
    result = await ToolRegistry([ELSEWHERE], context).run(call(), turn=7)

    assert (result.content, result.is_error) == ("ran elsewhere", False)
    assert executor.steps == ["subject", "describe", "run"]
    assert executor.args == [RunInput(command="make")] * 3
    assert all(given is context for given in executor.contexts)
    assert executor.ran == [("t1", 7, SHOWN)]


async def test_the_policy_decides_on_the_subject_the_executor_gives(tmp_path: Path) -> None:
    executor = FakeExecutor()
    policy = Policy((Rule("deny", "elsewhere", "resolved *"),))
    context = ToolContext(tmp_path, approver=allow_all, policy=policy, executor=executor)
    result = await ToolRegistry([ELSEWHERE], context).run(call())

    assert "denied by rule elsewhere(resolved *)" in result.content
    assert executor.steps == ["subject"]


async def test_a_call_nobody_approves_is_not_run(tmp_path: Path) -> None:
    executor = FakeExecutor()
    result = await ToolRegistry([ELSEWHERE], ToolContext(tmp_path, executor=executor)).run(call())

    assert result.is_error
    assert executor.steps == ["subject", "describe"]


@pytest.mark.parametrize(
    ("error", "content"),
    [
        (ToolError("the disk is full"), "the disk is full"),
        (KeyError("secret"), "internal error in elsewhere: KeyError."),
        (TimeoutError(), "internal error in elsewhere: TimeoutError."),
    ],
)
async def test_what_the_executor_raises_is_an_error_result(
    tmp_path: Path, error: Exception, content: str
) -> None:
    context = ToolContext(tmp_path, approver=allow_all, executor=FakeExecutor(error=error))
    result = await ToolRegistry([ELSEWHERE], context).run(call())

    assert result.is_error
    assert result.content.startswith(content)


async def test_a_subagent_uses_the_executor_of_its_parent(tmp_path: Path) -> None:
    executor = FakeExecutor()
    llm = ScriptedLLM([assistant(call("read_file", path="README.md")), assistant("Read it.")])
    events = RecordingSink()
    spawner = Spawner(
        llm=llm,
        tools=(READ_FILE,),
        context=ToolContext(tmp_path, executor=executor),
        events=events,
        system_tail="",
    )
    await spawner.run("reviewer", "a review", "Review it.")

    assert executor.steps == ["subject", "run"]  # read_file asks nobody
    assert [e.outcome for e in events.events if isinstance(e, SubagentFinished)] == ["finished"]


async def test_the_local_executor_tells_the_tool_about_its_call(tmp_path: Path) -> None:
    def current() -> tuple[str, int, Shown | None]:
        return CURRENT_CALL_ID.get(), CURRENT_TURN.get(), CURRENT_SHOWN.get()

    seen: list[tuple[str, int, Shown | None]] = []

    async def look(args: RunInput, _: ToolContext) -> str:
        seen.append(current())
        if args.command == "fail":
            raise ToolError("failed")
        return "ok"

    tool = Tool("look", "Looks", RunInput, look, effect=Effect.READ)
    before = current()
    executor, context = LocalExecutor(), ToolContext(tmp_path)

    args = RunInput(command="ok")
    assert await executor.run(tool, args, context, call_id="t1", turn=2, shown=SHOWN) == "ok"
    assert current() == before
    with pytest.raises(ToolError):
        args = RunInput(command="fail")
        await executor.run(tool, args, context, call_id="t2", turn=3, shown=None)
    assert current() == before
    assert seen == [("t1", 2, SHOWN), ("t2", 3, None)]


async def test_the_local_executor_answers_none_for_what_a_tool_does_not_have(
    tmp_path: Path,
) -> None:
    tool = Tool("plain", "No subject, no describe", RunInput, not_here)
    executor, args, context = LocalExecutor(), RunInput(command="x"), ToolContext(tmp_path)
    assert await executor.subject(tool, args, context) is None
    assert await executor.describe(tool, args, context) is None


# ---- in a session with a sandbox (docs/design/cloud-native-phase5.md 3.1) ----


async def test_a_sandboxed_registry_keeps_no_code_of_what_runs_there(tmp_path: Path) -> None:
    async def here(*_: Any) -> Any:
        return "ran here"

    there = Tool("there", "d", RunInput, here, subject=here, describe=here, runs_in="sandbox")
    judged = replace(there, name="judged", input_only=True)
    core = replace(there, name="core", runs_in="core")
    undeclared = replace(there, name="undeclared", runs_in=None)
    args, context = RunInput(command="x"), ToolContext(tmp_path)

    kept = without_code(judged)
    assert (kept.subject, kept.describe) == (judged.subject, judged.describe)
    assert without_code(core) is core
    for tool in (there, undeclared):
        kept = without_code(tool)
        assert kept.subject is not None and kept.describe is not None
        assert kept.spec() == tool.spec() and kept.effect is tool.effect
        for function in (kept.func, kept.subject, kept.describe):
            with pytest.raises(RuntimeError, match="runs in the session's sandbox"):
                await function(args, context)
    with pytest.raises(RuntimeError):
        await without_code(judged).func(args, context)


async def test_a_tool_that_does_not_say_where_it_runs_is_not_run(tmp_path: Path) -> None:
    async def nowhere() -> Endpoint:
        raise AssertionError("the sandbox was asked for")

    context = sandboxed(ToolContext(tmp_path, approver=allow_all), SandboxExecutor(leased(nowhere)))
    result = await ToolRegistry([ELSEWHERE], context).run(call())
    assert result.is_error
    assert result.content.startswith("elsewhere was not run: it does not declare where it runs")


async def test_what_is_hare_cores_runs_here_and_needs_no_sandbox(tmp_path: Path) -> None:
    async def nowhere() -> Endpoint:
        raise AssertionError("the sandbox was asked for")

    async def mine(args: RunInput, _: ToolContext) -> str:
        return f"{args.command} {CURRENT_CALL_ID.get()}"

    tool = Tool("mine", "d", RunInput, mine, effect=Effect.SESSION, runs_in="core")
    context = sandboxed(ToolContext(tmp_path), SandboxExecutor(leased(nowhere)))
    assert (await ToolRegistry([tool], context).run(call("mine"))).content == "make t1"


def test_a_sandboxed_context_leaves_the_workspace_alone(tmp_path: Path) -> None:
    """Also when it is copied, as for each subagent."""
    work = tmp_path / "work"
    work.mkdir()
    context = sandboxed(ToolContext(work), FakeExecutor())
    work.rmdir()
    assert replace(context, tasks=None).workspace == work.resolve()
    with pytest.raises(RuntimeError, match="only the session's sandbox"):
        context.resolve("a.txt")
    with pytest.raises(ValueError, match="needs an executor"):
        replace(context, executor=None)

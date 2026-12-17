"""Spawner and the agent tool: a subagent is a function call (docs/design/subagents.md 2, 4, 5).

One ScriptedLLM answers every agent in turn: a foreground subagent runs while its parent
waits, so the script reads in the order the calls happen, and each call's system prompt
says whose it was.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.compact import Budget, Compactor
from hare_code.agent.events import (
    AgentEvent,
    RecordingSink,
    SubagentFinished,
    SubagentOutcome,
    SubagentStarted,
    TurnCancelled,
    TurnStarted,
)
from hare_code.agent.llm import LLMReply, ScriptedLLM, Usage
from hare_code.agent.loop import run_turn
from hare_code.agent.messages import Message, ToolResultBlock, ToolUseBlock, assistant, user
from hare_code.agent.policy import Policy, Rule, Subject, parse_rules
from hare_code.agent.subagents import ROLES, system_prompt
from hare_code.agent.subagents.spawner import (
    CHECK_CHANGES,
    CUT_OFF_NOTE,
    MAX_DEPTH,
    Spawner,
    depth_of,
)
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools import (
    AGENT,
    AGENT_RESULT,
    LIST_DIR,
    READ_FILE,
    Effect,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    ToolSpec,
)

TAIL = "# HARE.md\nUse uv."
USAGE = Usage(input_tokens=100, output_tokens=10)


def agent_call(id: str, role: str, prompt: str = "Do it.") -> ToolUseBlock:
    return ToolUseBlock(
        id=id, name="agent", input={"role": role, "description": f"a {role}", "prompt": prompt}
    )


def read(id: str, path: str = "README.md") -> ToolUseBlock:
    return ToolUseBlock(id=id, name="read_file", input={"path": path})


class Root:
    """A root agent in tmp_path, with read_file, list_dir and agent, as a session has them."""

    def __init__(
        self,
        tmp_path: Path,
        llm: Any,
        *,
        tools: Sequence[Tool[Any]] = (READ_FILE, LIST_DIR, AGENT),
        context: ToolContext | None = None,
        compactor: Any = None,
    ) -> None:
        (tmp_path / "README.md").write_text("hello\n")
        self.events = RecordingSink()
        base = context or ToolContext(tmp_path)
        extra = {} if compactor is None else {"compactor": compactor}
        self.spawner = Spawner(
            llm=llm, tools=tools, context=base, events=self.events, system_tail=TAIL, **extra
        )
        self.context = replace(base, subagents=self.spawner)
        self.registry = ToolRegistry(tools, self.context)
        self.llm = llm
        self.history: list[Message] = []

    async def turn(self, text: str, turn: int = 1) -> Message:
        return await run_turn(
            self.history,
            text,
            turn=turn,
            llm=self.llm,
            tools=self.registry,
            system="root",
            events=self.events,
        )

    def of(self, kind: type[Any]) -> list[Any]:
        return [e for e in self.events.events if isinstance(e, kind)]


def names(specs: Sequence[ToolSpec]) -> list[str]:
    return [spec.name for spec in specs]


# ---- a function call: prompt in, last text out ----


async def test_the_parent_gets_the_last_text_and_nothing_else(tmp_path: Path) -> None:
    ask = agent_call("t1", "reviewer", "Review README.md")
    llm = ScriptedLLM(
        [
            assistant("Asking a reviewer", ask),
            assistant(read("t1")),  # the subagent's own ids may repeat the parent's
            assistant("No findings."),
            assistant("Clean."),
        ]
    )
    root = Root(tmp_path, llm)

    await root.turn("Review it")

    assert root.history == [
        user("Review it"),
        assistant("Asking a reviewer", ask),
        user(ToolResultBlock(tool_use_id="t1", content="No findings.")),
        assistant("Clean."),
    ]


async def test_the_subagent_sees_only_its_prompt_and_its_role(tmp_path: Path) -> None:
    llm = ScriptedLLM(
        [
            assistant(agent_call("t1", "reviewer", "Review README.md")),
            assistant("ok"),
            assistant("done"),
        ]
    )
    root = Root(tmp_path, llm)

    await root.turn("Review it")

    child = llm.calls[1]
    assert child.messages == (user("Review README.md"),)
    assert child.system == system_prompt(ROLES["reviewer"], TAIL)
    assert names(child.tools) == ["read_file", "list_dir"]  # its role's, of the root's


async def test_events_say_which_subagent_did_what(tmp_path: Path) -> None:
    llm = ScriptedLLM(
        [
            assistant(agent_call("t7", "planner", "Plan it")),
            assistant(read("t1")),
            assistant("1. Do it."),
            assistant("done"),
        ],
        usage=USAGE,
    )
    root = Root(tmp_path, llm)

    await root.turn("Plan it", turn=3)

    [started] = root.of(SubagentStarted)
    assert started == SubagentStarted(
        turn=3,
        id="1",
        call_id="t7",
        role="planner",
        description="a planner",
        prompt="Plan it",
        background=False,
        tools=("read_file", "list_dir"),
    )
    child = [e for e in root.events.events if getattr(e, "agent", None) == "1"]
    assert [e.type for e in child] == [
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "tool.finished",
        "llm.requested",
        "llm.replied",
        "turn.finished",
    ]
    assert root.of(SubagentFinished) == [
        SubagentFinished(
            turn=3,
            id="1",
            outcome="finished",
            result="1. Do it.",
            steps=2,
            usage=USAGE + USAGE,
        )
    ]
    order = [e.type for e in root.events.events if getattr(e, "agent", None) is None]
    i = order.index("subagent.started")
    assert order[i - 1 : i + 3] == [
        "tool.started",
        "subagent.started",
        "subagent.finished",
        "tool.finished",
    ]


# ---- paths and depth ----


async def test_a_grandchild_is_numbered_under_its_parent_and_cannot_go_deeper(
    tmp_path: Path,
) -> None:
    llm = ScriptedLLM(
        [
            assistant(agent_call("t1", "executor", "Build it")),
            assistant(agent_call("t1", "planner", "Plan it")),
            assistant("the plan"),
            assistant(agent_call("t2", "reviewer", "Check it")),
            assistant("fine"),
            assistant("built"),
            assistant(agent_call("t2", "planner")),
            assistant("another plan"),
            assistant("done"),
        ]
    )
    root = Root(tmp_path, llm)

    await root.turn("Build it")

    started = [(e.agent, e.id, e.role) for e in root.of(SubagentStarted)]
    assert started == [
        (None, "1", "executor"),
        ("1", "1.1", "planner"),
        ("1", "1.2", "reviewer"),
        (None, "2", "planner"),
    ]
    assert names(llm.calls[1].tools) == ["read_file", "list_dir", "agent"]  # the executor
    assert names(llm.calls[2].tools) == ["read_file", "list_dir"]  # its planner
    finished = {e.id: (e.agent, e.result) for e in root.of(SubagentFinished)}
    assert finished == {
        "1.1": ("1", "the plan"),
        "1.2": ("1", "fine"),
        "1": (None, "built"),
        "2": (None, "another plan"),
    }


def test_the_deepest_level_gets_no_spawn_tools(tmp_path: Path) -> None:
    child = Spawner(
        llm=ScriptedLLM([]),
        tools=(READ_FILE, LIST_DIR, AGENT),
        context=ToolContext(tmp_path),
        events=RecordingSink(),
        path="3",
    )
    assert [t.name for t in child.tools_for(ROLES["executor"])] == ["read_file", "list_dir"]


async def test_a_spawner_at_the_deepest_level_refuses(tmp_path: Path) -> None:
    deepest = Spawner(
        llm=ScriptedLLM([]),
        tools=(READ_FILE,),
        context=ToolContext(tmp_path),
        events=(sink := RecordingSink()),
        path="1.1",
    )
    assert deepest.depth == MAX_DEPTH
    with pytest.raises(ToolError, match="2 levels down cannot start another"):
        await deepest.run("planner", "p", "Plan it")
    assert sink.events == []


def test_no_spawner_deeper_than_the_deepest_level(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="deeper than 2"):
        Spawner(
            llm=ScriptedLLM([]),
            tools=(),
            context=ToolContext(tmp_path),
            events=RecordingSink(),
            path="1.1.1",
        )


def test_depth_of() -> None:
    assert (depth_of("4"), depth_of("4.2")) == (1, 2)
    with pytest.raises(ValueError, match="not a subagent's path"):
        depth_of("0")


# ---- what a subagent's tools see ----


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


def probe(seen: list[ToolContext]) -> Tool[Empty]:
    """A read_file that keeps the context it runs in."""

    async def run(args: Empty, ctx: ToolContext) -> str:
        seen.append(ctx)
        return "seen"

    return Tool("read_file", "probe", Empty, run, effect=Effect.READ, idempotent=True)


async def test_a_subagent_has_no_task_list_and_the_same_policy(tmp_path: Path) -> None:
    seen: list[ToolContext] = []
    policy = Policy()
    context = ToolContext(tmp_path, tasks=TaskStore(tmp_path / "tasks"), policy=policy)
    llm = ScriptedLLM(
        [assistant(ToolUseBlock(id="t1", name="read_file", input={})), assistant("ok")]
    )
    root = Root(tmp_path, llm, tools=(probe(seen), AGENT), context=context)

    await root.spawner.run("planner", "p", "Look")

    [ctx] = seen
    assert ctx.tasks is None
    assert ctx.policy is policy
    assert ctx.workspace == tmp_path.resolve()
    assert ctx.subagents is None  # a planner may not start subagents


async def test_each_subagent_gets_a_compactor_of_its_own(tmp_path: Path) -> None:
    made: list[Compactor] = []

    def compactor() -> Compactor:
        made.append(Compactor(Budget(context_tokens=100_000, reply_tokens=4096)))
        return made[-1]

    llm = ScriptedLLM([assistant("one"), assistant("two")])
    root = Root(tmp_path, llm, compactor=compactor)

    assert await root.spawner.run("planner", "p", "a") == "one"
    assert await root.spawner.run("planner", "p", "b") == "two"
    assert len(made) == 2 and made[0] is not made[1]


# ---- how a subagent ends (docs/design/subagents.md 4.4) ----


async def failed(root: Root, role: str = "planner") -> str:
    with pytest.raises(ToolError) as caught:
        await root.spawner.run(role, "p", "Go")  # type: ignore[arg-type]
    [finished] = root.of(SubagentFinished)
    assert (finished.outcome, finished.error) == ("failed", str(caught.value))
    return str(caught.value)


async def test_too_many_steps(tmp_path: Path) -> None:
    steps = ROLES["planner"].max_steps
    llm = ScriptedLLM([assistant(read(f"t{i}")) for i in range(steps)])
    error = await failed(Root(tmp_path, llm))
    assert error == f"the planner stopped after {steps} steps without an answer."


async def test_too_many_steps_with_tools_that_change_things(tmp_path: Path) -> None:
    async def ok(args: Empty, ctx: ToolContext) -> str:
        return "ok"

    bash_like = Tool("bash", "b", Empty, ok, effect=Effect.READ)
    steps = ROLES["reviewer"].max_steps
    calls = [ToolUseBlock(id=f"t{i}", name="bash", input={}) for i in range(steps)]
    llm = ScriptedLLM([assistant(call) for call in calls])
    error = await failed(Root(tmp_path, llm, tools=(READ_FILE, bash_like)), "reviewer")
    assert error.endswith(CHECK_CHANGES)


async def test_no_answer(tmp_path: Path) -> None:
    error = await failed(Root(tmp_path, ScriptedLLM([assistant("  \n")])))
    assert error == "the planner finished without an answer."


async def test_an_llm_error(tmp_path: Path) -> None:
    error = await failed(Root(tmp_path, ScriptedLLM([])))
    assert error.startswith("the planner failed: ScriptExhaustedError: ")


async def test_the_same_failure_three_times(tmp_path: Path) -> None:
    llm = ScriptedLLM([assistant(read(f"t{i}", "missing.txt")) for i in range(3)])
    error = await failed(Root(tmp_path, llm))
    assert error.startswith("the planner stopped: ")


class CutOff:
    """An LLM whose one reply was cut off by max_tokens."""

    async def complete(self, **_: Any) -> LLMReply:
        return LLMReply(message=assistant("Half of"), stop_reason="max_tokens", usage=None)


async def test_an_answer_cut_off_is_returned_and_says_so(tmp_path: Path) -> None:
    root = Root(tmp_path, CutOff())
    text = await root.spawner.run("planner", "p", "Go")
    assert text == f"Half of\n\n{CUT_OFF_NOTE}"
    assert root.of(SubagentFinished)[0].result == text


class Hang:
    def __init__(self) -> None:
        self.called = asyncio.Event()

    async def complete(self, **_: Any) -> LLMReply:
        self.called.set()
        await asyncio.Event().wait()
        raise AssertionError("never answers")


async def test_cancelling_the_parent_cancels_the_subagent(tmp_path: Path) -> None:
    llm = Hang()
    root = Root(tmp_path, llm)
    task = asyncio.create_task(root.spawner.run("planner", "p", "Go"))
    await llm.called.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    ends: list[AgentEvent] = [e for e in root.events.events if e.type.endswith("cancelled")]
    assert ends == [TurnCancelled(turn=1, agent="1")]
    assert root.of(SubagentFinished) == [
        SubagentFinished(turn=1, id="1", outcome="cancelled", steps=0)
    ]


# ---- the agent tool ----


async def test_an_agent_without_a_spawner_cannot_start_subagents(tmp_path: Path) -> None:
    registry = ToolRegistry((AGENT,), ToolContext(tmp_path))
    got = await registry.run(agent_call("t1", "planner"))
    assert got == ToolResultBlock(
        tool_use_id="t1", content="this agent cannot start subagents", is_error=True
    )


async def test_a_rule_can_refuse_one_role(tmp_path: Path) -> None:
    context = ToolContext(tmp_path, policy=Policy(rules=parse_rules(deny=["agent(executor)"])))
    root = Root(tmp_path, ScriptedLLM([assistant("planned")]), context=context)

    refused = await root.registry.run(agent_call("t1", "executor"))
    allowed = await root.registry.run(agent_call("t2", "planner"))

    assert refused.is_error and "denied by rule agent(executor)" in refused.content
    assert allowed == ToolResultBlock(tool_use_id="t2", content="planned")
    assert [e.role for e in root.of(SubagentStarted)] == ["planner"]


def test_a_role_rule_matches_the_whole_role() -> None:
    rule = Rule.parse("deny", "agent(executor)")
    assert rule.matches("agent", Subject("executor", "role"))
    assert not rule.matches("agent", Subject("reviewer", "role"))
    assert not Rule.parse("deny", "agent(exec*)").matches("agent", Subject("executor", "role"))


def test_the_agent_tool_needs_no_approval_and_says_which_roles_there_are() -> None:
    assert not AGENT.needs_approval
    for role in ROLES.values():
        assert f"- {role.name}: {role.description}" in AGENT.description


async def test_a_turn_started_by_a_subagent_is_its_own_turn_1(tmp_path: Path) -> None:
    llm = ScriptedLLM([assistant(agent_call("t1", "planner")), assistant("p"), assistant("ok")])
    root = Root(tmp_path, llm)
    await root.turn("go", turn=5)
    assert [(e.turn, e.agent) for e in root.of(TurnStarted)] == [(5, None), (1, "1")]


# ---- approvals: the same person, told which agent asks (subagents.md 8.1) ----


def bash_probe() -> Tool[Empty]:
    """A bash that needs approval and changes nothing."""

    async def run(args: Empty, ctx: ToolContext) -> str:
        return "ran"

    return Tool("bash", "probe", Empty, run, effect=Effect.SYSTEM, idempotent=False)


async def test_a_subagent_asks_the_parent_s_approver_naming_itself(tmp_path: Path) -> None:
    asked: list[ApprovalRequest] = []

    async def approver(request: ApprovalRequest) -> Approval:
        asked.append(request)
        return Approval("allow", by="terminal")

    # Both agents use the same call id t1: the request says whose it is.
    llm = ScriptedLLM(
        [
            assistant(ToolUseBlock(id="t1", name="bash", input={})),
            assistant(agent_call("t2", "executor")),
            assistant(ToolUseBlock(id="t1", name="bash", input={})),
            assistant("done"),
            assistant("all done"),
        ]
    )
    tools = (READ_FILE, LIST_DIR, bash_probe(), AGENT)
    root = Root(tmp_path, llm, tools=tools, context=ToolContext(tmp_path, approver=approver))

    await root.turn("Go")

    assert [(r.agent, r.call_id, r.tool) for r in asked] == [
        (None, "t1", "bash"),
        ("1", "t1", "bash"),
    ]


async def test_a_grandchild_s_request_names_the_grandchild(tmp_path: Path) -> None:
    asked: list[ApprovalRequest] = []

    async def approver(request: ApprovalRequest) -> Approval:
        asked.append(request)
        return Approval("deny", by="terminal")

    llm = ScriptedLLM(
        [
            assistant(agent_call("t1", "executor")),
            assistant(ToolUseBlock(id="t1", name="bash", input={})),
            assistant("gave up"),
            assistant("it gave up"),
        ]
    )
    tools = (READ_FILE, LIST_DIR, bash_probe(), AGENT)
    root = Root(tmp_path, llm, tools=tools, context=ToolContext(tmp_path, approver=approver))

    await root.spawner.run("executor", "e", "Delegate")

    [request] = asked
    assert request.agent == "1.1"


async def test_with_nobody_to_ask_a_subagent_has_nobody_either(tmp_path: Path) -> None:
    seen: list[ToolContext] = []
    llm = ScriptedLLM(
        [assistant(ToolUseBlock(id="t1", name="read_file", input={})), assistant("ok")]
    )
    root = Root(tmp_path, llm, tools=(probe(seen), AGENT))

    await root.spawner.run("planner", "p", "Look")

    assert seen[0].approver is None


# ---- in the background (subagents.md 6) ----


class ByPrompt:
    """An LLM for agents that run at once: each agent's replies keyed by its first message,
    its prompt (the root's: its first turn's text). An asyncio.Event in a script holds that
    agent's next reply until it is set."""

    def __init__(self, scripts: dict[str, list[Message | asyncio.Event]]) -> None:
        self._scripts = {key: list(script) for key, script in scripts.items()}

    async def complete(self, *, messages: Sequence[Message], **_: Any) -> LLMReply:
        script = self._scripts[messages[0].text]
        step = script.pop(0)
        while isinstance(step, asyncio.Event):
            await step.wait()
            step = script.pop(0)
        return LLMReply(message=step, stop_reason="tool_use" if step.tool_uses else "end_turn")


BACKGROUND_TOOLS = (READ_FILE, LIST_DIR, AGENT, AGENT_RESULT)


def in_background(id: str, role: str, prompt: str = "Plan it") -> ToolUseBlock:
    return ToolUseBlock(
        id=id,
        name="agent",
        input={"role": role, "description": f"a {role}", "prompt": prompt, "background": True},
    )


def get(id: str, path: str, *, wait: bool = False) -> ToolUseBlock:
    return ToolUseBlock(id=id, name="agent_result", input={"id": path, "wait": wait})


def answers(root: Root) -> list[str]:
    """What the root's tool calls returned, in order."""
    return [r.content for m in root.history for r in m.tool_results]


async def test_a_background_subagent_outlives_the_turn_that_started_it(tmp_path: Path) -> None:
    planned = asyncio.Event()
    llm = ByPrompt(
        {
            "Go": [
                assistant(in_background("t1", "planner")),
                assistant(get("t2", "1")),
                assistant("waiting for the plan"),
                assistant(get("t3", "1", wait=True)),
                assistant("got it"),
            ],
            "Plan it": [planned, assistant("the plan")],
        }
    )
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)

    await root.turn("Go")
    assert answers(root) == [
        'started agent 1 (planner). Get its answer with agent_result(id="1").',
        "agent 1 (planner) is still running, 0 steps so far.",
    ]
    [started] = root.of(SubagentStarted)
    assert started.background
    assert root.of(SubagentFinished) == []
    assert root.spawner.running == ("1",)

    planned.set()
    await root.turn("Now", turn=2)
    assert answers(root)[-1] == "the plan"
    # Its turn is the one that started it.
    assert root.of(SubagentFinished) == [
        SubagentFinished(turn=1, id="1", outcome="finished", result="the plan", steps=1)
    ]
    assert await root.spawner.result("1", wait=False) == "the plan"  # again: idempotent
    assert not root.spawner.running


async def test_cancelling_the_turn_or_the_wait_leaves_it_running(tmp_path: Path) -> None:
    planned, never = asyncio.Event(), asyncio.Event()
    llm = ByPrompt(
        {
            "Go": [assistant(in_background("t1", "planner")), never],
            "Plan it": [planned, assistant("the plan")],
        }
    )
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)
    turn = asyncio.create_task(root.turn("Go"))
    while not root.of(SubagentStarted):
        await asyncio.sleep(0)
    waiting = asyncio.create_task(root.spawner.result("1", wait=True))
    await asyncio.sleep(0)

    turn.cancel()
    waiting.cancel()
    await asyncio.wait({turn, waiting})

    assert root.spawner.running == ("1",)
    planned.set()
    assert await root.spawner.result("1", wait=True) == "the plan"


async def test_an_executor_never_runs_in_the_background(tmp_path: Path) -> None:
    root = Root(tmp_path, ByPrompt({}), tools=BACKGROUND_TOOLS)
    with pytest.raises(ToolError, match=r"^the executor cannot run in the background; run"):
        root.spawner.start("executor", "e", "Fix it")
    assert root.of(SubagentStarted) == []


async def test_only_so_many_run_in_the_background_at_once(tmp_path: Path) -> None:
    planned = asyncio.Event()
    llm = ByPrompt({"A": [planned, assistant("a")], "B": [assistant("b")], "C": [assistant("c")]})
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)
    root.spawner = Spawner(
        llm=llm, tools=BACKGROUND_TOOLS, context=root.context, events=root.events, max_background=1
    )

    assert root.spawner.start("planner", "a", "A") == "1"
    with pytest.raises(ToolError) as refused:
        root.spawner.start("reviewer", "b", "B")
    assert str(refused.value) == (
        "1 background agent is already running (1); wait for one with agent_result first."
    )
    planned.set()
    assert await root.spawner.result("1", wait=True) == "a"
    assert root.spawner.start("reviewer", "c", "C") == "2"  # the refused one took no number


async def test_what_result_says_for_each_end(tmp_path: Path) -> None:
    llm = ByPrompt({"Fail": [assistant("")], "Hang": [asyncio.Event()]})
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)

    with pytest.raises(ToolError, match=r"^you started no agent 1; you have started none\.$"):
        await root.spawner.result("1", wait=False)
    root.spawner.start("planner", "f", "Fail")
    with pytest.raises(ToolError, match=r"^the planner finished without an answer\.$"):
        await root.spawner.result("1", wait=True)
    root.spawner.start("reviewer", "h", "Hang")
    await asyncio.sleep(0)
    await root.spawner.aclose()
    with pytest.raises(ToolError, match=r"^agent 2 was cancelled\.$"):
        await root.spawner.result("2", wait=True)
    with pytest.raises(ToolError, match=r"^you started no agent 1\.1; you started: 1, 2.$"):
        await root.spawner.result("1.1", wait=False)


async def test_aclose_ends_every_one_still_running_before_it_returns(tmp_path: Path) -> None:
    llm = ByPrompt({"Hang": [asyncio.Event()], "Never ran": [assistant("x")]})
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)
    root.spawner.start("planner", "h", "Hang")
    await asyncio.sleep(0)  # 1 is waiting for the LLM
    root.spawner.start("reviewer", "n", "Never ran")  # 2 never gets to run

    await root.spawner.aclose()

    assert root.spawner.running == ()
    assert [e for e in root.events.events if isinstance(e, TurnCancelled)] == [
        TurnCancelled(turn=1, agent="1")
    ]
    assert [(e.id, e.outcome, e.steps) for e in root.of(SubagentFinished)] == [
        ("1", "cancelled", 0),
        ("2", "cancelled", 0),
    ]
    assert [e.agent for e in root.of(TurnStarted)] == ["1"]  # 2's turn never started
    with pytest.raises(ToolError, match=r"^this agent has ended: it cannot start subagents$"):
        root.spawner.start("planner", "p", "Plan it")
    await root.spawner.aclose()  # idempotent


async def test_a_subagent_s_background_subagents_end_before_it_does(tmp_path: Path) -> None:
    watching = asyncio.Event()
    llm = ByPrompt(
        {
            "Fix it": [
                assistant(in_background("c1", "reviewer", prompt="Watch")),
                watching,
                assistant("fixed"),
            ],
            "Watch": [asyncio.Event()],
        }
    )
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)
    executor = asyncio.create_task(root.spawner.run("executor", "e", "Fix it"))
    while [e.agent for e in root.of(TurnStarted)] != ["1", "1.1"]:
        await asyncio.sleep(0)

    watching.set()
    assert await executor == "fixed"

    ends = [(e.id, e.agent, e.outcome) for e in root.of(SubagentFinished)]
    assert ends == [("1.1", "1", "cancelled"), ("1", None, "finished")]
    cancelled = [e for e in root.events.events if isinstance(e, TurnCancelled)]
    assert cancelled == [TurnCancelled(turn=1, agent="1.1")]


def finished(id: str, outcome: SubagentOutcome, **fields: Any) -> SubagentFinished:
    return SubagentFinished(turn=1, id=id, outcome=outcome, steps=1, **fields)


async def test_after_a_resume_numbering_goes_on_and_earlier_answers_stay(tmp_path: Path) -> None:
    llm = ByPrompt({"Plan it": [assistant("new plan")]})
    earlier = [
        finished("1", "lost", error="gone"),
        finished("3", "finished", result="old plan"),
    ]
    spawner = Spawner(
        llm=llm,
        tools=BACKGROUND_TOOLS,
        context=ToolContext(tmp_path),
        events=RecordingSink(),
        earlier=earlier,
    )

    with pytest.raises(ToolError, match=r"^agent 1 was lost when the session's process ended; "):
        await spawner.result("1", wait=False)
    assert await spawner.result("3", wait=False) == "old plan"
    assert spawner.start("planner", "p", "Plan it") == "4"
    assert await spawner.result("4", wait=True) == "new plan"


def test_earlier_subagents_are_this_agent_s_own(tmp_path: Path) -> None:
    grandchild = SubagentFinished(turn=1, agent="1", id="1.1", outcome="cancelled", steps=0)
    with pytest.raises(ValueError, match=r"subagent 1\.1 was not started by agent None"):
        Spawner(
            llm=ByPrompt({}),
            tools=BACKGROUND_TOOLS,
            context=ToolContext(tmp_path),
            events=RecordingSink(),
            earlier=[grandchild],
        )


async def test_agent_result_without_a_spawner(tmp_path: Path) -> None:
    registry = ToolRegistry((AGENT_RESULT,), ToolContext(tmp_path))
    got = await registry.run(get("t1", "1"))
    assert got.is_error
    assert "cannot start subagents" in got.content


async def test_closing_the_session_closes_its_background_subagents(tmp_path: Path) -> None:
    from hare_code.agent.runner import AgentRunner

    llm = ByPrompt({"Hang": [asyncio.Event()]})
    root = Root(tmp_path, llm, tools=BACKGROUND_TOOLS)
    runner = AgentRunner(llm=llm, tools=root.registry, system="root")
    root.spawner.start("planner", "h", "Hang")
    await asyncio.sleep(0)

    await runner.aclose()

    assert root.spawner.running == ()
    assert [e.outcome for e in root.of(SubagentFinished)] == ["cancelled"]

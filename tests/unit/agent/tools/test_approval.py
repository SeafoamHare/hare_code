"""ToolRegistry's approval step, with a fake tool that only records that it ran
(docs/design/bash.md 4.2), and the events it adds to a turn."""

import asyncio
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from hare_code.agent.approval import Approval, ApprovalRequest, Approver, Shown, allow_all, denied
from hare_code.agent.events import (
    ApprovalRequested,
    ApprovalResolved,
    RecordingSink,
    ToolFinished,
    ToolStarted,
    TurnFailed,
)
from hare_code.agent.llm import ScriptedLLM
from hare_code.agent.loop import RepeatedToolFailureError, run_turn
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock, assistant
from hare_code.agent.policy import Policy, Rule, Ruling, Subject
from hare_code.agent.tools import Effect, Tool, ToolContext, ToolError, ToolRegistry
from hare_code.agent.tools.base import CURRENT_SHOWN
from hare_code.agent.tools.registry import DENIED_BY_RULE_HINT


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str


ran: list[str] = []


async def do(args: RunInput, _: ToolContext) -> str:
    ran.append(args.command)
    return f"did {args.command}"


async def describe_risky(args: RunInput, _: ToolContext) -> Shown:
    if args.command == "impossible":
        raise ToolError("impossible cannot work: try possible")
    if args.command == "buggy":
        raise KeyError("oops")
    return Shown(args.command, "do it", ("careful",), diff="-old\n+new", base="sha")


seen: list[Shown | None] = []


async def remember_shown(args: RunInput, _: ToolContext) -> str:
    seen.append(CURRENT_SHOWN.get())
    return "done"


RISKY = Tool("risky", "Does something", RunInput, do, effect=Effect.SYSTEM, describe=describe_risky)
WATCHED = Tool(
    "watched",
    "Sees what was approved",
    RunInput,
    remember_shown,
    effect=Effect.WORKSPACE,
    describe=describe_risky,
)
LOOKS = Tool(
    "looks", "Needs no approval, sees nothing", RunInput, remember_shown, effect=Effect.READ
)
# Declares no effect: taken as Effect.SYSTEM, so it is asked about (tool-safety.md 5).
PLAIN = Tool("plain", "Does something undeclared", RunInput, do)
SAFE = Tool("safe", "Needs no approval", RunInput, do, effect=Effect.READ)
OWN = Tool("own", "Changes only the session", RunInput, do, effect=Effect.SESSION)


@pytest.fixture(autouse=True)
def clear_ran() -> None:
    ran.clear()
    seen.clear()


class Answers:
    """An approver that answers from a list, and remembers what it was asked."""

    def __init__(self, *answers: Approval) -> None:
        self.answers = list(answers)
        self.asked: list[ApprovalRequest] = []

    async def __call__(self, request: ApprovalRequest) -> Approval:
        self.asked.append(request)
        return self.answers.pop(0)


def registry(tmp_path: Path, approver: Approver | None) -> ToolRegistry:
    return ToolRegistry(
        [RISKY, PLAIN, SAFE, OWN, WATCHED, LOOKS], ToolContext(tmp_path, approver=approver)
    )


def call(command: str, name: str = "risky", id: str = "t1") -> ToolUseBlock:
    return ToolUseBlock(id=id, name=name, input={"command": command})


async def test_allow_runs_and_says_how(tmp_path: Path) -> None:
    answers = Answers(Approval("allow", by="terminal"))
    sink = RecordingSink()
    result = await registry(tmp_path, answers).run(call("ls"), events=sink, turn=4)
    assert result == ToolResultBlock(tool_use_id="t1", content="did ls")
    assert answers.asked == [
        ApprovalRequest(4, "t1", "risky", "ls", "do it", ("careful",), diff="-old\n+new")
    ]
    assert sink.events == [
        ApprovalRequested(
            turn=4,
            call_id="t1",
            tool="risky",
            command="ls",
            description="do it",
            warnings=("careful",),
            diff="-old\n+new",
        ),
        ApprovalResolved(turn=4, call_id="t1", decision="allow", by="terminal"),
    ]


async def test_deny_does_not_run(tmp_path: Path) -> None:
    answers = Answers(Approval("deny", by="c3", reason=denied("use uv instead")))
    result = await registry(tmp_path, answers).run(call("pip install x"))
    assert result.is_error
    assert result.content == "risky was not run: the user denied it: use uv instead"
    assert ran == []


async def test_deny_without_words(tmp_path: Path) -> None:
    result = await registry(tmp_path, Answers(Approval("deny", by="c3"))).run(call("rm x"))
    assert result.content == "risky was not run: the user denied it"


@pytest.mark.parametrize("name", ["safe", "own"])
async def test_read_and_session_effects_run_unasked(tmp_path: Path, name: str) -> None:
    answers = Answers(Approval("allow", by="terminal"))
    sink = RecordingSink()
    result = await registry(tmp_path, answers).run(call("ls", name=name), events=sink)
    assert result.content == "did ls"
    assert answers.asked == []
    assert sink.events == []


@pytest.mark.parametrize("name", ["watched", "risky", "plain"])
async def test_workspace_system_and_undeclared_effects_are_asked(tmp_path: Path, name: str) -> None:
    answers = Answers(Approval("deny", by="terminal"))
    result = await registry(tmp_path, answers).run(call("ls", name=name))
    assert result.content == f"{name} was not run: the user denied it"
    assert [request.tool for request in answers.asked] == [name]
    assert ran == []


async def test_an_undeclared_tool_is_refused_when_nobody_can_approve(tmp_path: Path) -> None:
    result = await registry(tmp_path, None).run(call("ls", name="plain"))
    assert result.is_error
    assert result.content == "plain needs approval, and no one can approve it in this session"
    assert ran == []


async def test_no_approver_no_run(tmp_path: Path) -> None:
    sink = RecordingSink()
    result = await registry(tmp_path, None).run(call("ls"), events=sink)
    assert result.is_error
    assert result.content == "risky needs approval, and no one can approve it in this session"
    assert (ran, sink.events) == ([], [])


async def test_allow_session_covers_the_same_command_only(tmp_path: Path) -> None:
    answers = Answers(Approval("allow_session", by="terminal"), Approval("deny", by="terminal"))
    tools = registry(tmp_path, answers)
    sink = RecordingSink()
    await tools.run(call("make", id="t1"), events=sink)
    again = await tools.run(call("make", id="t2"), events=sink)
    other = await tools.run(call("make clean", id="t3"), events=sink)

    assert again.content == "did make"
    assert other.is_error
    assert [r.command for r in answers.asked] == ["make", "make clean"]
    resolved = [(e.call_id, e.by) for e in sink.events if isinstance(e, ApprovalResolved)]
    assert resolved == [("t1", "terminal"), ("t2", "session"), ("t3", "terminal")]


async def test_allow_session_survives_losing_the_approver(tmp_path: Path) -> None:
    # Allowed is allowed: the memory is the registry's, not the approver's.
    tools = registry(tmp_path, Answers(Approval("allow_session", by="terminal")))
    await tools.run(call("make"))
    assert (await tools.run(call("make", id="t2"))).content == "did make"


async def test_a_tool_without_describe_shows_its_input(tmp_path: Path) -> None:
    answers = Answers(Approval("allow", by="terminal"))
    await registry(tmp_path, answers).run(call("ls -la", name="plain"))
    assert answers.asked[0].command == '{"command": "ls -la"}'
    assert answers.asked[0].description == ""


async def test_a_broken_approver_means_no(tmp_path: Path) -> None:
    async def broken(_: ApprovalRequest) -> Approval:
        raise RuntimeError("bug")

    sink = RecordingSink()
    result = await registry(tmp_path, broken).run(call("ls"), events=sink)
    assert result.content == "risky was not run: asking for approval failed: RuntimeError"
    assert ran == []
    assert sink.events[-1] == ApprovalResolved(
        turn=1,
        call_id="t1",
        decision="deny",
        by="error",
        reason="asking for approval failed: RuntimeError",
    )


async def test_cancelled_while_waiting_never_runs(tmp_path: Path) -> None:
    waiting = asyncio.Event()

    async def slow(_: ApprovalRequest) -> Approval:
        waiting.set()
        await asyncio.sleep(100)
        return Approval("allow", by="terminal")

    sink = RecordingSink()
    task = asyncio.create_task(registry(tmp_path, slow).run(call("ls"), events=sink))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ran == []
    assert [type(e) for e in sink.events] == [ApprovalRequested]  # never resolved


async def test_allow_all_is_the_allow_mode() -> None:
    request = ApprovalRequest(1, "t1", "bash", "ls", "list")
    assert await allow_all(request) == Approval("allow", by="mode")


# ---- in a turn ----


async def test_events_come_between_tool_started_and_finished(tmp_path: Path) -> None:
    llm = ScriptedLLM([assistant(call("ls")), assistant("done")])
    sink = RecordingSink()
    tools = registry(tmp_path, allow_all)
    await run_turn([], "go", llm=llm, tools=tools, system="s", events=sink, turn=1)
    kinds = [e.type for e in sink.events if isinstance(e, ToolStarted | ToolFinished)] or []
    order = [
        e.type
        for e in sink.events
        if e.type in {"tool.started", "approval.requested", "approval.resolved", "tool.finished"}
    ]
    assert kinds == ["tool.started", "tool.finished"]
    assert order == ["tool.started", "approval.requested", "approval.resolved", "tool.finished"]


async def test_the_same_denial_three_times_ends_the_turn(tmp_path: Path) -> None:
    llm = ScriptedLLM([assistant(call("rm -rf x", id=f"t{n}")) for n in range(1, 4)])
    deny = Approval("deny", by="terminal")
    sink = RecordingSink()
    with pytest.raises(RepeatedToolFailureError):
        await run_turn(
            [],
            "go",
            llm=llm,
            tools=registry(tmp_path, Answers(deny, deny, deny)),
            system="s",
            events=sink,
            turn=1,
        )
    assert isinstance(sink.events[-1], TurnFailed)
    assert ran == []


# ---- describe before asking (docs/design/files.md 3.1, 3.2)


async def test_a_call_that_cannot_succeed_is_refused_before_anyone_is_asked(
    tmp_path: Path,
) -> None:
    answers = Answers()
    sink = RecordingSink()
    result = await registry(tmp_path, answers).run(call("impossible"), events=sink)
    assert result == ToolResultBlock(
        tool_use_id="t1", content="impossible cannot work: try possible", is_error=True
    )
    assert (answers.asked, sink.events, ran) == ([], [], [])


async def test_a_describe_that_crashes_never_runs_or_asks(tmp_path: Path) -> None:
    answers = Answers()
    result = await registry(tmp_path, answers).run(call("buggy"))
    assert result.is_error
    assert result.content.startswith("internal error in risky: KeyError.")
    assert (answers.asked, ran) == ([], [])


async def test_the_tool_sees_what_was_approved(tmp_path: Path) -> None:
    answers = Answers(Approval("allow", by="terminal"))
    tools = registry(tmp_path, answers)
    await tools.run(call("ls", name="watched"))
    await tools.run(call("ls", name="looks", id="t2"))
    assert seen == [Shown("ls", "do it", ("careful",), diff="-old\n+new", base="sha"), None]
    assert CURRENT_SHOWN.get() is None  # reset once the call is done


# ---- the context's Policy decides (docs/design/tool-policy.md 2.1)

described: list[str] = []


async def describe_counted(args: RunInput, ctx: ToolContext) -> Shown:
    described.append(args.command)
    return await describe_risky(args, ctx)


async def as_command(args: RunInput, _: ToolContext) -> Subject:
    if args.command == "nowhere":
        raise ToolError("path is outside the workspace: nowhere")
    return Subject(args.command, "command")


GUARDED = Tool(
    "guarded",
    "Has a subject",
    RunInput,
    do,
    effect=Effect.SYSTEM,
    describe=describe_counted,
    subject=as_command,
)
PEEKS = Tool("peeks", "Reads, with a subject", RunInput, do, effect=Effect.READ, subject=as_command)


def ruled(tmp_path: Path, approver: Approver | None, policy: Policy) -> ToolRegistry:
    context = ToolContext(tmp_path, approver=approver, policy=policy)
    return ToolRegistry([GUARDED, PEEKS, RISKY], context)


@pytest.fixture(autouse=True)
def clear_described() -> None:
    described.clear()


@pytest.mark.parametrize("name", ["guarded", "peeks"])
async def test_a_deny_rule_refuses_before_describing_or_asking(tmp_path: Path, name: str) -> None:
    answers = Answers(Approval("allow", by="terminal"))
    sink = RecordingSink()
    policy = Policy((Rule("deny", name, "rm *"),))
    result = await ruled(tmp_path, answers, policy).run(
        call("rm -rf build", name=name), events=sink
    )
    assert result == ToolResultBlock(
        tool_use_id="t1",
        content=f"{name} was not run: denied by rule {name}(rm *). {DENIED_BY_RULE_HINT}",
        is_error=True,
    )
    assert (ran, described, answers.asked, sink.events) == ([], [], [], [])


async def test_a_deny_rule_refuses_even_with_no_one_to_ask(tmp_path: Path) -> None:
    result = await ruled(tmp_path, None, Policy((Rule("deny", "guarded"),))).run(
        call("ls", name="guarded")
    )
    assert result.content.startswith("guarded was not run: denied by rule guarded.")


async def test_an_allow_rule_runs_unasked_and_says_which(tmp_path: Path) -> None:
    answers = Answers()
    sink = RecordingSink()
    policy = Policy((Rule("allow", "guarded", "ls*"),))
    result = await ruled(tmp_path, answers, policy).run(call("ls -la", name="guarded"), events=sink)
    assert result.content == "did ls -la"
    assert answers.asked == []
    assert [type(e) for e in sink.events] == [ApprovalRequested, ApprovalResolved]
    assert sink.events[1] == ApprovalResolved(
        turn=1, call_id="t1", decision="allow", by="rule", reason="guarded(ls*)"
    )


async def test_the_mode_allows_without_an_approver(tmp_path: Path) -> None:
    sink = RecordingSink()
    policy = Policy(allowed_tools=frozenset({"guarded"}))
    result = await ruled(tmp_path, None, policy).run(call("make", name="guarded"), events=sink)
    assert result.content == "did make"
    assert sink.events[1] == ApprovalResolved(turn=1, call_id="t1", decision="allow", by="mode")


async def test_a_subject_that_cannot_be_is_an_error_and_nobody_is_asked(tmp_path: Path) -> None:
    answers = Answers()
    result = await ruled(tmp_path, answers, Policy()).run(call("nowhere", name="guarded"))
    assert result.content == "path is outside the workspace: nowhere"
    assert (ran, described, answers.asked) == ([], [], [])


async def test_allow_session_remembers_the_subject(tmp_path: Path) -> None:
    answers = Answers(Approval("allow_session", by="terminal"))
    policy = Policy()
    tools = ruled(tmp_path, answers, policy)
    await tools.run(call("make", name="guarded"))
    assert policy.decide(GUARDED, Subject("make", "command"), "make") == Ruling("allow", "session")
    assert (await tools.run(call("make", name="guarded", id="t2"))).content == "did make"
    assert len(answers.asked) == 1

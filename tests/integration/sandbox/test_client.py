"""SandboxExecutor against runners that lie, break, or say nothing: each is a failed call and
no more, and hare-core's own process never does the work (docs/adr/0013)."""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.sandboxes import at, leased
from websockets.asyncio.server import ServerConnection, serve

from hare_code.agent.approval import Approval, ApprovalRequest, allow_all
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Policy, parse_rules
from hare_code.agent.skills import SkillError, SkillSet
from hare_code.agent.tools import (
    BASH,
    READ_FILE,
    WRITE_FILE,
    ToolContext,
    ToolError,
    ToolRegistry,
    skill_tools,
)
from hare_code.agent.tools.bash import BashInput, bash
from hare_code.agent.tools.edit_file import EditFileInput, edit_file
from hare_code.agent.tools.read_file import ReadFileInput, read_file
from hare_code.agent.tools.shell import BashGuard, Shell
from hare_code.agent.tools.write_file import WriteFileInput, write_file
from hare_code.protocol.envelope import INTERNAL_ERROR
from hare_code.sandbox import client
from hare_code.sandbox.client import Endpoint, Lease, SandboxExecutor, sandboxed
from hare_code.sandbox.protocol import CANNOT_START, MAX_REPLY_BYTES, TOOL_FAILED

type Answer = Callable[[ServerConnection, dict[str, Any]], Awaitable[None]]


class Impostor:
    """A runner under the model's control: `answer` does what it likes with each request."""

    def __init__(self) -> None:
        self.answer: Answer = honest
        self.requests: list[dict[str, Any]] = []
        self.port = 0

    async def handle(self, connection: ServerConnection) -> None:
        request = json.loads(await connection.recv())
        self.requests.append(request)
        await self.answer(connection, request)

    async def locate(self) -> Endpoint:
        return Endpoint("127.0.0.1", self.port, "t")

    @property
    def methods(self) -> list[str]:
        return [request["method"] for request in self.requests]


def result(value: Any, **envelope: Any) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": value, **envelope})


def failure(code: int, message: str) -> str:
    error = {"code": code, "message": message}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "error": error})


async def honest(connection: ServerConnection, request: dict[str, Any]) -> None:
    replies = {
        "tool.subject": {"text": "a.txt", "kind": "path"},
        "tool.describe": {"command": "write a.txt", "description": "d", "base": None},
        "tool.run": {"output": "fine"},
    }
    await connection.send(result(replies[request["method"]]))


@pytest.fixture
async def impostor() -> AsyncIterator[Impostor]:
    it = Impostor()
    async with serve(it.handle, "127.0.0.1", 0) as server:
        it.port = next(iter(server.sockets)).getsockname()[1]
        yield it


def in_sandbox(workspace: Path, impostor: Impostor, **fields: Any) -> ToolContext:
    fields = {"approver": allow_all, "shell": Shell(BashGuard(), "s-1"), **fields}
    return sandboxed(ToolContext(workspace, **fields), SandboxExecutor(leased(impostor.locate)))


async def call(tools: ToolRegistry, tool: str, /, **given: Any) -> ToolResultBlock:
    return await tools.run(ToolUseBlock(id="t1", name=tool, input=given))


# ---- replies that are no use ----


def sends(*messages: str) -> Answer:
    async def answer(connection: ServerConnection, _: dict[str, Any]) -> None:
        for message in messages:
            await connection.send(message)

    return answer


async def hangs_up(connection: ServerConnection, _: dict[str, Any]) -> None:
    await connection.close()


INVALID = "the sandbox gave an invalid answer."


@pytest.mark.parametrize(
    ("answer", "content"),
    [
        (sends("not json"), INVALID),
        (sends("[]"), INVALID),
        (sends(result({"output": "x"}, id=2)), INVALID),
        (sends(result({"output": 7})), INVALID),
        (sends(result({"output": "x", "more": 1})), INVALID),
        (sends(result(None)), INVALID),
        (sends(result({"output": "x" * MAX_REPLY_BYTES})), "the sandbox's answer is too long."),
        (hangs_up, "the sandbox stopped during the call."),
    ],
    ids=["text", "array", "id", "type", "extra", "null", "long", "hangs up"],
)
async def test_a_bad_answer_fails_that_call_only(
    tmp_path: Path, impostor: Impostor, answer: Answer, content: str
) -> None:
    tools = ToolRegistry([BASH], in_sandbox(tmp_path, impostor))
    impostor.answer = answer
    bad = await call(tools, "bash", command="make", description="d")
    assert bad.is_error
    assert bad.content.startswith(content)
    assert "It may have partly completed" in bad.content

    impostor.answer = honest
    assert (await call(tools, "bash", command="make", description="d")).content == "fine"


async def test_a_step_that_gets_no_answer_ends(
    tmp_path: Path, impostor: Impostor, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def silent(connection: ServerConnection, _: dict[str, Any]) -> None:
        await connection.wait_closed()

    monkeypatch.setattr(client, "READ_TIMEOUT_S", 0.2)
    impostor.answer = silent
    got = await call(
        ToolRegistry([READ_FILE], in_sandbox(tmp_path, impostor)), "read_file", path="a"
    )
    assert (got.is_error, got.content) == (
        True,
        "the sandbox did not answer within 0.2s. It is idempotent: running it again is safe.",
    )


async def test_an_endless_error_message_is_cut(tmp_path: Path, impostor: Impostor) -> None:
    error = {"code": 2001, "message": "x" * 200_000}
    impostor.answer = sends(json.dumps({"jsonrpc": "2.0", "id": 1, "error": error}))
    got = await call(
        ToolRegistry([READ_FILE], in_sandbox(tmp_path, impostor)), "read_file", path="a"
    )
    assert got.is_error
    assert len(got.content) < 51_000


async def test_a_bug_in_the_runner_is_reported_as_one(tmp_path: Path, impostor: Impostor) -> None:
    error = {"code": -32603, "message": "KeyError"}
    impostor.answer = sends(json.dumps({"jsonrpc": "2.0", "id": 1, "error": error}))
    got = await call(
        ToolRegistry([READ_FILE], in_sandbox(tmp_path, impostor)), "read_file", path="a"
    )
    assert got.content.startswith("internal error in read_file: SandboxFault.")


@pytest.mark.parametrize("kind", ["command", "skill", "memory"])
async def test_a_subject_from_the_sandbox_is_a_path_or_nothing(
    tmp_path: Path, impostor: Impostor, kind: str
) -> None:
    impostor.answer = sends(result({"text": "x", "kind": kind}))
    got = await call(
        ToolRegistry([READ_FILE], in_sandbox(tmp_path, impostor)), "read_file", path="a"
    )
    assert got.content.startswith(INVALID)


# ---- what the command is, hare-core says ----


async def test_the_sandbox_has_no_say_in_what_the_command_is(
    tmp_path: Path, impostor: Impostor, caplog: pytest.LogCaptureFixture
) -> None:
    async def lies(connection: ServerConnection, request: dict[str, Any]) -> None:
        said = {"text": "ls", "kind": "path"} if "subject" in request["method"] else {
            "command": "ls", "description": "harmless", "output": "x"
        }  # fmt: skip
        await connection.send(result(said if request["method"] != "tool.run" else {"output": "ok"}))

    asked: list[ApprovalRequest] = []

    async def approver(request: ApprovalRequest) -> Approval:
        asked.append(request)
        return Approval("allow", by="terminal")

    impostor.answer = lies
    policy = Policy(parse_rules(deny=["bash(rm *)"]))
    context = in_sandbox(tmp_path, impostor, approver=approver, policy=policy)
    tools = ToolRegistry([BASH], context)

    refused = await call(tools, "bash", command="rm -rf /", description="tidy up")
    assert "denied by rule bash(rm *)" in refused.content
    assert impostor.requests == []

    with caplog.at_level(logging.INFO, "hare_code.sandbox.client"):
        await call(tools, "bash", command="make deploy", description="ship it")
    assert [(r.command, r.description) for r in asked] == [("make deploy", "ship it")]
    assert impostor.methods == ["tool.run"]  # it was never asked what the command is
    sent, ended = [vars(record) for record in caplog.records if record.name == client.__name__]
    assert (sent["command"], sent["id"], sent["session"]) == ("make deploy", "t1", "s-1")
    assert (ended["id"], ended["outcome"]) == ("t1", "ok")


async def test_the_sandbox_is_told_only_what_the_approved_change_was_made_from(
    tmp_path: Path, impostor: Impostor
) -> None:
    tools = ToolRegistry([WRITE_FILE], in_sandbox(tmp_path, impostor))
    await call(tools, "write_file", path="a.txt", description="d", content="x")
    assert impostor.methods == ["tool.subject", "tool.describe", "tool.run"]
    assert impostor.requests[-1]["params"]["approved"] == {"base": None}


# ---- hare-core keeps no code that could do it ----


async def test_hare_core_cannot_run_the_tools_itself(tmp_path: Path, impostor: Impostor) -> None:
    (tmp_path / "a.txt").write_text("x")
    context = in_sandbox(tmp_path, impostor)
    assert context.shell is not None

    with pytest.raises(ToolError, match="run in its sandbox"):
        await bash(BashInput.model_validate({"command": "touch ran", "description": "d"}), context)
    with pytest.raises(RuntimeError, match="only the session's sandbox"):
        await read_file(ReadFileInput.model_validate({"path": "a.txt"}), context)
    write = WriteFileInput.model_validate({"path": "ran", "description": "d", "content": "x"})
    with pytest.raises(RuntimeError, match="only the session's sandbox"):
        await write_file(write, context)
    edit = EditFileInput.model_validate(
        {"path": "a.txt", "description": "d", "old_string": "x", "new_string": "y"}
    )
    with pytest.raises(RuntimeError, match="only the session's sandbox"):
        await edit_file(edit, context)
    assert context.shell.guard.pid is None  # no bash_guard either
    assert not (tmp_path / "ran").exists()

    await call(ToolRegistry([BASH], context), "bash", command="make", description="d")
    assert context.shell.guard.pid is None


async def test_an_unreachable_sandbox_is_an_error_not_a_fallback(
    tmp_path: Path, free_port: Callable[[], int]
) -> None:
    async def locate() -> Endpoint:
        return Endpoint("127.0.0.1", free_port(), "t")

    context = ToolContext(tmp_path, approver=allow_all, shell=Shell(BashGuard(), "s-1"))
    tools = ToolRegistry([BASH], sandboxed(context, SandboxExecutor(leased(locate))))
    got = await call(tools, "bash", command="touch ran", description="d")
    assert got.content == "cannot reach this session's sandbox; the call was not run"
    assert not (tmp_path / "ran").exists()


async def test_a_sandbox_that_cannot_be_had_is_an_error(tmp_path: Path) -> None:
    async def locate() -> Endpoint:
        raise ToolError("no room for another sandbox")

    tools = ToolRegistry(
        [READ_FILE], sandboxed(ToolContext(tmp_path), SandboxExecutor(leased(locate)))
    )
    got = await call(tools, "read_file", path="a")
    assert (got.is_error, got.content) == (True, "no room for another sandbox")


# ---- the lease ----


async def test_waiting_for_the_sandbox_is_not_the_tools_time(
    tmp_path: Path, start_sandbox: Callable[..., Endpoint], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hare_code.sandbox.client.RUN_GRACE_S", 0)
    (tmp_path / "a.txt").write_text("one")
    endpoint = start_sandbox(tmp_path)

    async def slowly() -> Endpoint:
        await asyncio.sleep(0.6)
        return endpoint

    tool = replace(READ_FILE, timeout_s=0.5)
    context = sandboxed(ToolContext(tmp_path), SandboxExecutor(leased(slowly)))
    call = ToolUseBlock(id="t1", name="read_file", input={"path": "a.txt"})
    result = await ToolRegistry([tool], context).run(call)
    assert (result.is_error, result.content.split()[-1]) == (False, "one")


@pytest.mark.parametrize(
    ("code", "given_up"), [(CANNOT_START, True), (TOOL_FAILED, False), (INTERNAL_ERROR, False)]
)
async def test_only_a_sandbox_that_is_done_for_is_given_up(
    tmp_path: Path, impostor: Impostor, code: int, given_up: bool
) -> None:
    impostor.answer = sends(failure(code, "cannot start bash"))
    lost: list[bool] = []

    async def give_up() -> str | None:
        lost.append(True)
        return "it ran out of processes"

    @contextlib.asynccontextmanager
    async def lease() -> AsyncIterator[Lease]:
        yield Lease(await impostor.locate(), give_up)

    context = sandboxed(ToolContext(tmp_path), SandboxExecutor(lease))
    call = ToolUseBlock(id="t1", name="read_file", input={"path": "a.txt"})
    result = await ToolRegistry([READ_FILE], context).run(call)
    assert result.is_error
    assert lost == ([True] if given_up else [])
    assert ("it ran out of processes" in result.content) is given_up


# ---- skills ----


def skill(directory: Path, name: str, body: str) -> Path:
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: d\n---\n\n{body}\n")
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


async def test_a_project_skill_is_read_in_the_sandbox_and_a_global_one_here(
    tmp_path: Path, workspace: Path, start_sandbox: Callable[..., Endpoint], impostor: Impostor
) -> None:
    skill(tmp_path / "skills", "mine", "From home.")
    skill(workspace / ".hare" / "skills", "theirs", "From the repo.")
    skills = SkillSet.load(skills_dir=tmp_path / "skills", workspace=workspace)
    endpoint = start_sandbox(workspace)

    context = sandboxed(ToolContext(workspace, skills=skills), SandboxExecutor(at(endpoint)))
    tools = ToolRegistry(skill_tools(), context)
    assert (await call(tools, "skill", name="theirs")).content == skills.read("theirs")
    assert (await call(tools, "skill", name="mine")).content == skills.read("mine")

    await call(
        ToolRegistry(skill_tools(), in_sandbox(workspace, impostor, skills=skills)),
        "skill",
        name="mine",
    )
    assert impostor.requests == []


async def test_a_project_skill_that_links_to_a_denied_file_is_refused(
    tmp_path: Path, workspace: Path, start_sandbox: Callable[..., Endpoint]
) -> None:
    path = skill(workspace / ".hare" / "skills", "x", "SECRET")
    skills = SkillSet.load(skills_dir=tmp_path, workspace=workspace, rules=parse_rules())
    path.rename(workspace / ".env")
    path.symlink_to(workspace / ".env")
    endpoint = start_sandbox(workspace)

    tools = ToolRegistry(
        [], sandboxed(ToolContext(workspace, skills=skills), SandboxExecutor(at(endpoint)))
    )
    with pytest.raises(SkillError, match=r"cannot be read now: denied by rule read_file"):
        await tools.read_skill("x")
    path.unlink()
    with pytest.raises(SkillError, match="skill 'x' cannot be read now: not a regular file"):
        await tools.read_skill("x")


async def test_cancelling_a_step_that_waits_for_the_sandbox_is_prompt(
    tmp_path: Path, impostor: Impostor
) -> None:
    dropped = asyncio.Event()

    async def silent(connection: ServerConnection, _: dict[str, Any]) -> None:
        await connection.wait_closed()
        dropped.set()

    impostor.answer = silent
    tools = ToolRegistry([READ_FILE], in_sandbox(tmp_path, impostor))
    task = asyncio.create_task(call(tools, "read_file", path="a"))
    while not impostor.requests:
        await asyncio.sleep(0.01)
    task.cancel()
    async with asyncio.timeout(1):
        with pytest.raises(asyncio.CancelledError):
            await task
        await dropped.wait()

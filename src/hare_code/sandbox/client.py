"""hare-core's side of a sandbox: an Executor that has it run the session's tools.

    executor = SandboxExecutor(locate)            # locate: where the sandbox is
    context = sandboxed(context, executor)        # from here on, the workspace is its own

Each tool says where it runs (Tool.runs_in): those of hare-core run in this process as
before, the others in the sandbox, and one that does not say is refused. Nothing ever falls
back to this process: when the sandbox cannot be reached, the call fails
(docs/adr/0013-run-commands-in-a-sandbox-pod.md).

One step of a call is one connection (sandbox.protocol). Cancelling the step drops the
connection, and the runner then stops what it was doing.

The model's commands run beside the runner and may have tampered with it, so what comes back
is data from a stranger: bounded, validated, and at worst a failed call. A log line says
what each call that needed approval was, in hare-core's own words, before it is sent.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import IO, Any

from pydantic import BaseModel, ValidationError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.frames import CloseCode

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.skills import SkillFile, unreadable
from hare_code.agent.tools.base import Tool, ToolContext, ToolError
from hare_code.agent.tools.executor import Executor, LocalExecutor
from hare_code.agent.tools.registry import MAX_RESULT_CHARS, rerun_note
from hare_code.agent.tools.shell import BashGuard, GuardError
from hare_code.protocol.envelope import JsonRpcError, JsonRpcRequest, parse_response
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.protocol.transport_ws import CLIENT_LOG
from hare_code.sandbox.protocol import (
    MAX_REPLY_BYTES,
    TOOL_FAILED,
    Approved,
    DescribeReply,
    DescribeStep,
    RunReply,
    RunStep,
    SkillReply,
    SkillStep,
    Step,
    SubjectReply,
    SubjectStep,
)

log = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 5.0
CLOSE_TIMEOUT_S = 1.0
READ_TIMEOUT_S = 30.0
"""For the steps that only read files. A run has its tool's own timeout, in ToolRegistry."""

_REQUEST_ID = 1  # one request per connection


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where a sandbox's runner listens, and the token only it knows."""

    host: str
    port: int
    token: str = field(repr=False)

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"ws://{host}:{self.port}"


type Locate = Callable[[], Awaitable[Endpoint]]
"""The session's sandbox, started if it has to be. ToolError when there can be none."""


class SandboxFault(Exception):
    """The runner reported a bug of its own; ToolRegistry reports it as any tool's."""


class _NoGuard(BashGuard):
    """For a session whose commands run in its sandbox: no guard, so no command either."""

    def _running(self) -> IO[bytes]:
        raise GuardError("this session's commands run in its sandbox, not in hare-core")


def sandboxed(context: ToolContext, executor: Executor) -> ToolContext:
    """`context` for a session whose workspace belongs to a sandbox. Its instructions,
    memory and skills must be loaded by now: this process reads the workspace no more."""
    shell = None if context.shell is None else replace(context.shell, guard=_NoGuard())
    return replace(context, executor=executor, shell=shell, sandboxed=True)


class SandboxExecutor:
    """Runs each step where its tool belongs: in the sandbox `locate` finds, or here."""

    def __init__(self, locate: Locate) -> None:
        self._locate = locate
        self._local = LocalExecutor()

    async def subject(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Subject | None:
        if not _in_sandbox(tool) or tool.input_only:
            return await self._local.subject(tool, args, context)
        if tool.subject is None:
            return None
        step = SubjectStep(tool=tool.name, input=args.model_dump(mode="json"))
        reply = await self._ask(step, SubjectReply, READ_TIMEOUT_S)
        return Subject(reply.text, reply.kind)

    async def describe(
        self, tool: Tool[Any], args: BaseModel, context: ToolContext
    ) -> Shown | None:
        if not _in_sandbox(tool) or tool.input_only:
            return await self._local.describe(tool, args, context)
        if tool.describe is None:
            return None
        step = DescribeStep(tool=tool.name, input=args.model_dump(mode="json"))
        reply = await self._ask(step, DescribeReply, READ_TIMEOUT_S)
        return Shown(reply.command, reply.description, reply.warnings, reply.diff, reply.base)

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
        if not _in_sandbox(tool):
            return await self._local.run(
                tool, args, context, call_id=call_id, turn=turn, shown=shown
            )
        step = RunStep(
            tool=tool.name,
            input=args.model_dump(mode="json"),
            call_id=call_id,
            approved=None if shown is None else Approved(base=shown.base),
        )
        if not tool.needs_approval:
            return (await self._ask(step, RunReply, None, tool.idempotent)).output
        what = {
            "session": context.shell.label if context.shell is not None else None,
            "tool": tool.name,
            "id": call_id,
        }
        given = args.model_dump(include={"command", "path", "mode"})
        log.info("sandbox run", extra={**what, **given})
        started, outcome = time.monotonic(), "cancelled"
        try:
            reply = await self._ask(step, RunReply, None, tool.idempotent)
            outcome = "ok"
            return reply.output
        except Exception:
            outcome = "failed"
            raise
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            log.info(
                "sandbox run ended", extra={**what, "outcome": outcome, "duration_ms": duration_ms}
            )

    async def read_skill(self, name: str, context: ToolContext) -> str:
        skills = context.skills
        if skills is None or skills.find(name).layer == "global":
            return await self._local.read_skill(name, context)
        try:
            reply = await self._ask(SkillStep(name=name), SkillReply, READ_TIMEOUT_S)
        except (ToolError, SandboxFault) as exc:
            raise unreadable(name, exc) from None
        return skills.read_from(name, SkillFile(reply.target, reply.head, reply.size))

    async def _ask[R: BaseModel](
        self, step: Step, reply_model: type[R], timeout_s: float | None, idempotent: bool = True
    ) -> R:
        """The runner's reply to one step. ToolError when it says the tool failed, and when
        it cannot be reached, does not answer, or answers nonsense."""
        request = JsonRpcRequest(
            jsonrpc="2.0",
            id=_REQUEST_ID,
            method=step.METHOD,
            params=step.model_dump(mode="json"),
        )
        line = request.model_dump_json()
        if len(line.encode()) > MAX_LINE_BYTES:
            raise ToolError("the call is too long to send to the sandbox")
        endpoint = await self._locate()
        try:
            async with asyncio.timeout(timeout_s):
                raw = await _exchange(endpoint, line, idempotent)
        except TimeoutError:
            raise ToolError(f"the sandbox did not answer within {timeout_s:g}s") from None
        try:
            response = parse_response(raw)
            if response.id != _REQUEST_ID:
                raise ValueError("a reply to another request")
            if not isinstance(response, JsonRpcError):
                return reply_model.model_validate(response.result)
        except ValueError as exc:  # pydantic's ValidationError is one
            shown = exc.errors(include_input=False)[:3] if isinstance(exc, ValidationError) else exc
            log.warning("bad reply from a sandbox", extra={"method": step.METHOD, "why": shown})
            raise ToolError(
                f"the sandbox gave an invalid answer. {rerun_note(idempotent)}"
            ) from None
        message = response.error.message
        if len(message) > MAX_RESULT_CHARS:  # ToolRegistry caps results, not errors
            message = f"{message[:MAX_RESULT_CHARS]}\n...[error truncated]"
        if response.error.code == TOOL_FAILED:
            raise ToolError(message)
        raise SandboxFault(f"{step.METHOD}: {message[:500]} ({response.error.code})")


def _in_sandbox(tool: Tool[Any]) -> bool:
    if tool.runs_in is None:
        raise ToolError(
            f"{tool.name} was not run: it does not declare where it runs in a session with a "
            "sandbox. This is a bug in the tool, not in your input; retrying will not help."
        )
    return tool.runs_in == "sandbox"


async def _exchange(endpoint: Endpoint, line: str, idempotent: bool) -> bytes:
    """Send one line and return the reply. However this ends, the connection is gone."""
    connection = await _connect(endpoint)
    try:
        await connection.send(line)
        raw = await connection.recv(decode=False)
    except ConnectionClosed as exc:
        if exc.sent is not None and exc.sent.code == CloseCode.MESSAGE_TOO_BIG:
            raise ToolError(f"the sandbox's answer is too long. {rerun_note(idempotent)}") from None
        raise ToolError(f"the sandbox stopped during the call. {rerun_note(idempotent)}") from None
    except BaseException:
        connection.transport.abort()  # a cancel: at once, with no closing handshake
        raise
    await connection.close()
    assert isinstance(raw, bytes)
    return raw


async def _connect(endpoint: Endpoint) -> ClientConnection:
    # Not RpcClient: it refuses ws:// beyond loopback, and a Pod's address is. In the
    # cluster the token guards it, and the NetworkPolicy (design 3.2, 3.7).
    try:
        return await connect(
            endpoint.url,
            additional_headers={"Authorization": f"Bearer {endpoint.token}"},
            max_size=MAX_REPLY_BYTES,
            open_timeout=CONNECT_TIMEOUT_S,
            close_timeout=CLOSE_TIMEOUT_S,
            compression=None,
            proxy=None,
            logger=CLIENT_LOG,
        )
    except InvalidStatus as exc:
        status = exc.response.status_code
        raise ToolError(f"the sandbox refused the connection (HTTP {status})") from None
    except (OSError, InvalidHandshake) as exc:  # a TimeoutError is an OSError
        log.warning("cannot reach a sandbox: %s", exc, extra={"url": endpoint.url})
        raise ToolError("cannot reach this session's sandbox; the call was not run") from None

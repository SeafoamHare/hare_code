"""hare-core's side of a sandbox: an Executor that has it run the session's tools.

    executor = SandboxExecutor(locate)            # locate: a Lease on the sandbox
    context = sandboxed(context, executor)        # from here on, the workspace is its own

Each tool says where it runs (Tool.runs_in): those of hare-core run in this process as
before, the others in the sandbox, and one that does not say is refused. Nothing ever falls
back to this process: when the sandbox cannot be reached, the call fails
(docs/adr/0013-run-commands-in-a-sandbox-pod.md).

One step of a call is one connection (sandbox.protocol). Cancelling the step drops the
connection, and the runner then stops what it was doing. A step's time starts once the
sandbox is there: starting one may take longer than a whole write_file is given.

A sandbox that cannot be reached, stops during a call or does not answer in time is given up
(Lease.lost): that call fails, saying why, and the next one gets a new sandbox.

The model's commands run beside the runner and may have tampered with it, so what comes back
is data from a stranger: bounded, validated, and at worst a failed call. A log line says
what each call that needed approval was, in hare-core's own words, before it is sent.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from typing import IO, Any

from pydantic import BaseModel, ValidationError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.frames import CloseCode

from hare_code.agent.approval import Shown
from hare_code.agent.policy import Subject
from hare_code.agent.skills import SkillFile, unreadable
from hare_code.agent.tools.base import Tool, ToolContext, ToolError, rerun_note
from hare_code.agent.tools.executor import Executor, LocalExecutor
from hare_code.agent.tools.registry import MAX_RESULT_CHARS
from hare_code.agent.tools.shell import BashGuard, GuardError
from hare_code.protocol.envelope import (
    JsonRpcError,
    JsonRpcRequest,
    JsonRpcResponse,
    parse_response,
)
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.protocol.transport_ws import CLIENT_LOG
from hare_code.sandbox.protocol import (
    CANNOT_START,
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
"""For the steps that only read files."""
RUN_GRACE_S = 5.0
"""On top of a tool's own timeout, which the runner keeps: a runner that is well answers that
the call timed out, so only one that is not is still silent after this."""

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


@dataclass(frozen=True, slots=True)
class Lease:
    """The use of a sandbox for one step: it is not taken away for being idle meanwhile.

    lost: called when the sandbox turned out to be of no use any more. It is given up, and
    the next Locate starts another. Returns how it ended ("it ran out of memory"), if known.
    """

    endpoint: Endpoint
    lost: Callable[[], Awaitable[str | None]]


type Locate = Callable[[], AbstractAsyncContextManager[Lease]]
"""The session's sandbox, started if it has to be. ToolError when there can be none."""


class SandboxFault(Exception):
    """The runner reported a bug of its own; ToolRegistry reports it as any tool's."""


class _Lost(Exception):
    """The sandbox is of no use any more. note: what the call may have done by then."""

    def __init__(self, message: str, note: str = "") -> None:
        super().__init__(message)
        self.note = note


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
        limit_s = tool.timeout_s + RUN_GRACE_S
        if not tool.needs_approval:
            return (await self._ask(step, RunReply, limit_s, tool.idempotent)).output
        what = {
            "session": context.shell.label if context.shell is not None else None,
            "tool": tool.name,
            "id": call_id,
        }
        given = args.model_dump(include={"command", "path", "mode"})
        log.info("sandbox run", extra={**what, **given})
        started, outcome = time.monotonic(), "cancelled"
        try:
            reply = await self._ask(step, RunReply, limit_s, tool.idempotent)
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
        self, step: Step, reply_model: type[R], timeout_s: float, idempotent: bool = True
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
        async with self._locate() as lease:
            try:
                response = await _response(lease.endpoint, line, timeout_s, idempotent)
            except _Lost as exc:
                why = await lease.lost()
                message = f"{exc}: {why}" if why else str(exc)
                raise ToolError(f"{message}. {exc.note}" if exc.note else message) from None
        try:
            if response.id != _REQUEST_ID:
                raise ValueError("a reply to another request")
            if not isinstance(response, JsonRpcError):
                return reply_model.model_validate(response.result)
        except ValueError as exc:  # pydantic's ValidationError is one
            shown = exc.errors(include_input=False)[:3] if isinstance(exc, ValidationError) else exc
            log.warning("bad reply from a sandbox", extra={"method": step.METHOD, "why": shown})
            raise ToolError(_invalid(idempotent)) from None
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


def _invalid(idempotent: bool) -> str:
    return f"the sandbox gave an invalid answer. {rerun_note(idempotent)}"


async def _response(
    endpoint: Endpoint, line: str, timeout_s: float, idempotent: bool
) -> JsonRpcResponse:
    """What the runner answered to one request. _Lost when the sandbox is done for."""
    try:
        async with asyncio.timeout(timeout_s):
            raw = await _exchange(endpoint, line, idempotent)
    except TimeoutError:
        raise _Lost(
            f"the sandbox did not answer within {timeout_s:g}s", rerun_note(idempotent)
        ) from None
    try:
        response = parse_response(raw)
    except ValueError as exc:
        log.warning("bad reply from a sandbox: %s", type(exc).__name__)
        raise ToolError(_invalid(idempotent)) from None
    if isinstance(response, JsonRpcError) and response.error.code == CANNOT_START:
        raise _Lost(f"the sandbox can start no more processes ({response.error.message[:200]})")
    return response


async def _exchange(endpoint: Endpoint, line: str, idempotent: bool) -> bytes:
    """Send one line and return the reply. However this ends, the connection is gone."""
    connection = await _connect(endpoint)
    try:
        await connection.send(line)
        raw = await connection.recv(decode=False)
    except ConnectionClosed as exc:
        if exc.sent is not None and exc.sent.code == CloseCode.MESSAGE_TOO_BIG:
            raise ToolError(f"the sandbox's answer is too long. {rerun_note(idempotent)}") from None
        raise _Lost("the sandbox stopped during the call", rerun_note(idempotent)) from None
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
        # Not our runner, then: another Pod may have the address of one that is gone.
        raise _Lost(f"the sandbox refused the connection (HTTP {status})") from None
    except (OSError, InvalidHandshake) as exc:  # a TimeoutError is an OSError
        log.warning("cannot reach a sandbox: %s", exc, extra={"url": endpoint.url})
        raise _Lost("cannot reach this session's sandbox; the call was not run") from None

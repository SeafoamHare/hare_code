"""`hare-sandbox`: runs one session's tools, inside its sandbox, for hare-core.

It knows nothing of rules or approval: hare-core has decided by the time a call gets here
(docs/adr/0013-run-commands-in-a-sandbox-pod.md). Whoever shows the sandbox's token is
hare-core; the model's commands could read that token, but it opens only this sandbox.

Start:

    read the environment   something missing or wrong: exit 2
    wait for the network   until HARE_SANDBOX_NETWORK_PROBE cannot be reached (sandbox.probe);
                           still reachable after HARE_SANDBOX_START_TIMEOUT: exit 1
    listen                 only now, so a sandbox that answers is a sandbox that is closed in
    serve                  until SIGTERM or SIGINT; exit 0

A connection carries one request (sandbox.protocol). While the call runs, the runner also
watches the connection: when hare-core closes it (the turn was cancelled, the call timed
out) or it breaks, the call is cancelled, which stops its processes. core.server does not
do that, as it reads nothing while a request is being handled, so this is not built on it.

    HARE_SANDBOX_TOKEN            the token hare-core shows (required)
    HARE_SANDBOX_WORKSPACE        the session's repo (required)
    HARE_SANDBOX_NETWORK_PROBE    host:port only the network rules keep it from (required)
    HARE_SANDBOX_START_TIMEOUT    seconds to wait for those rules (60)
    HARE_SANDBOX_HOST, _PORT      where to listen (0.0.0.0, 7439)
    HARE_SANDBOX_SESSION          the session's id, for HARE_BASH_RUN and the log (sandbox)
    HARE_BASH_ENV                 more of the sandbox's own variables for commands to see
"""

import asyncio
import base64
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from hare_code.agent.approval import Shown
from hare_code.agent.skills import SkillError, read_project_skill
from hare_code.agent.tools import Tool, ToolContext, ToolError, built_in_tools
from hare_code.agent.tools.base import CannotStart
from hare_code.agent.tools.executor import LocalExecutor
from hare_code.agent.tools.shell import BashGuard, Shell
from hare_code.core.auth import TokenSet, WsGate, hash_token
from hare_code.logs import make_formatter
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcRequest,
    JsonRpcResponse,
    JsonRpcSuccess,
    make_error,
)
from hare_code.protocol.transport import MAX_LINE_BYTES
from hare_code.protocol.transport_ws import SERVER_LOG
from hare_code.sandbox.probe import parse_address, wait_until_blocked
from hare_code.sandbox.protocol import (
    CANNOT_START,
    DEFAULT_SANDBOX_PORT,
    MAX_REPLY_BYTES,
    TOOL_FAILED,
    DescribeReply,
    DescribeStep,
    Reply,
    RunReply,
    RunStep,
    SkillReply,
    SkillStep,
    SubjectReply,
    SubjectStep,
    ToolStep,
)

log = logging.getLogger(__name__)

START_TIMEOUT_S = 60.0


class _BadStep(Exception):
    """The request asks for something this sandbox does not have."""


class Runner:
    """Answers the steps of one session's tool calls in `context`."""

    def __init__(self, context: ToolContext, token: str) -> None:
        self._context = context
        self._gate = WsGate(TokenSet([hash_token(token)]))
        self._local = LocalExecutor()
        self._tools: dict[str, Tool[Any]] = {
            tool.name: tool for tool in built_in_tools() if tool.runs_in == "sandbox"
        }
        self._steps: dict[str, tuple[type[BaseModel], Callable[[Any], Awaitable[Reply]]]] = {
            SubjectStep.METHOD: (SubjectStep, self._subject),
            DescribeStep.METHOD: (DescribeStep, self._describe),
            RunStep.METHOD: (RunStep, self._run),
            SkillStep.METHOD: (SkillStep, self._skill),
        }
        self._server: Server | None = None

    async def start(self, host: str, port: int) -> None:
        """Listen; OSError when the address cannot be had."""
        self._server = await serve(
            self._handle,
            host,
            port,
            max_size=MAX_LINE_BYTES,
            process_request=self._check_handshake,
            compression=None,
            logger=SERVER_LOG,
        )

    @property
    def port(self) -> int:
        """The bound port, which differs from the requested one when that was 0."""
        assert self._server is not None
        return int(next(iter(self._server.sockets)).getsockname()[1])

    async def close(self) -> None:
        """Close every connection, which cancels its call, and wait for the calls to end."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _check_handshake(self, connection: ServerConnection, request: Request) -> Response | None:
        verdict = self._gate.check(
            request.headers.get("Origin"), request.headers.get("Authorization")
        )
        if verdict.status is None:
            return None
        log.warning("refused a connection: %s", verdict.reason)  # never the header: a token
        return connection.respond(verdict.status, f"{verdict.status.phrase}\n")

    async def _handle(self, connection: ServerConnection) -> None:
        """One connection: one request, and its reply unless hare-core has gone by then."""
        try:
            line = await connection.recv(decode=False)
        except ConnectionClosed:
            return
        assert isinstance(line, bytes)
        answering = asyncio.create_task(self.answer(line))
        gone = asyncio.create_task(connection.wait_closed())
        try:
            await asyncio.wait({answering, gone}, return_when=asyncio.FIRST_COMPLETED)
            if answering.done():
                await connection.send(answering.result().model_dump_json())
            else:
                log.info("hare-core closed the connection: the call is cancelled")
        except ConnectionClosed:
            pass  # it went just as the call ended
        finally:
            gone.cancel()
            answering.cancel()
            # Until the call's processes are stopped, so close() waits for that too.
            await asyncio.wait({answering, gone})

    async def answer(self, line: bytes) -> JsonRpcResponse:
        """The reply to one request, whatever is wrong with it. Never raises, but for a
        cancel."""
        try:
            request = JsonRpcRequest.model_validate_json(line)
        except ValidationError:
            return make_error(None, INVALID_REQUEST, "Invalid Request")
        step = self._steps.get(request.method)
        if step is None:
            return make_error(request.id, METHOD_NOT_FOUND, "Method not found")
        params_model, handler = step
        try:
            params = params_model.model_validate(request.params)
        except ValidationError as exc:
            return make_error(request.id, INVALID_PARAMS, f"Invalid params: {_first(exc)}")
        try:
            result = (await handler(params)).model_dump(mode="json")
        except _BadStep as exc:
            return make_error(request.id, INVALID_PARAMS, f"Invalid params: {exc}")
        except CannotStart as exc:
            return make_error(request.id, CANNOT_START, str(exc))
        except (ToolError, SkillError) as exc:
            return make_error(request.id, TOOL_FAILED, str(exc))
        except Exception as exc:
            log.exception("%s failed", request.method)
            if isinstance(exc, RuntimeError) and "can't start new thread" in str(exc):
                return make_error(request.id, CANNOT_START, str(exc))
            return make_error(request.id, INTERNAL_ERROR, type(exc).__name__)
        reply = JsonRpcSuccess(jsonrpc="2.0", id=request.id, result=result)
        if len(reply.model_dump_json().encode()) > MAX_REPLY_BYTES:
            return make_error(request.id, TOOL_FAILED, "the result is too long to send back")
        return reply

    def _call(self, step: ToolStep) -> tuple[Tool[Any], BaseModel]:
        tool = self._tools.get(step.tool)
        if tool is None:
            raise _BadStep(f"{step.tool} does not run in a sandbox")
        try:
            return tool, tool.params_model.model_validate(step.input)
        except ValidationError as exc:
            raise _BadStep(_first(exc)) from None

    async def _subject(self, step: SubjectStep) -> SubjectReply:
        tool, args = self._call(step)
        subject = await self._local.subject(tool, args, self._context)
        if subject is None or subject.kind != "path":
            raise _BadStep(f"{step.tool} acts on no path")
        return SubjectReply(text=subject.text)

    async def _describe(self, step: DescribeStep) -> DescribeReply:
        tool, args = self._call(step)
        shown = await self._local.describe(tool, args, self._context)
        if shown is None:
            raise _BadStep(f"{step.tool} describes nothing")
        return DescribeReply(
            command=shown.command,
            description=shown.description,
            warnings=shown.warnings,
            diff=shown.diff,
            base=shown.base,
        )

    async def _run(self, step: RunStep) -> RunReply:
        tool, args = self._call(step)
        # Of what the person saw, the tools need only what it was made from
        # (write_file, edit_file).
        shown = None if step.approved is None else Shown("", "", base=step.approved.base)
        output = await self._local.run(
            tool, args, self._context, call_id=step.call_id, turn=1, shown=shown
        )
        return RunReply(output=output)

    async def _skill(self, step: SkillStep) -> SkillReply:
        try:
            file = await asyncio.to_thread(read_project_skill, self._context.workspace, step.name)
        except OSError as exc:
            raise SkillError(exc.strerror or str(exc)) from None
        assert file.target is not None  # a project skill's is always known
        return SkillReply(target=file.target, head=base64.b64encode(file.head), size=file.size)


def _first(exc: ValidationError) -> str:
    error = exc.errors(include_url=False, include_input=False)[0]
    return f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"


@dataclass(frozen=True)
class Settings:
    """What the runner reads from its environment (module docstring)."""

    token: str = field(repr=False)
    workspace: Path
    probe: tuple[str, int]
    start_timeout_s: float = START_TIMEOUT_S
    host: str = "0.0.0.0"
    port: int = DEFAULT_SANDBOX_PORT
    session: str = "sandbox"
    bash_env: tuple[str, ...] = ()

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> "Settings":
        """ValueError naming the variable that is missing or wrong."""

        def required(name: str) -> str:
            value = environ.get(name, "").strip()
            if not value:
                raise ValueError(f"{name} is not set")
            return value

        token = required("HARE_SANDBOX_TOKEN")
        workspace = Path(required("HARE_SANDBOX_WORKSPACE"))
        if not workspace.is_dir():
            raise ValueError(f"HARE_SANDBOX_WORKSPACE is not a directory: {workspace}")
        # Without it there is no telling whether the sandbox is closed in: no default.
        address = required("HARE_SANDBOX_NETWORK_PROBE")
        try:
            probe = parse_address(address)
        except ValueError as exc:
            raise ValueError(f"HARE_SANDBOX_NETWORK_PROBE: {exc}") from None
        return cls(
            token=token,
            workspace=workspace,
            probe=probe,
            start_timeout_s=_number(environ, "HARE_SANDBOX_START_TIMEOUT", START_TIMEOUT_S),
            host=environ.get("HARE_SANDBOX_HOST", "").strip() or cls.host,
            port=int(_number(environ, "HARE_SANDBOX_PORT", cls.port)),
            session=environ.get("HARE_SANDBOX_SESSION", "").strip() or cls.session,
            bash_env=tuple(
                name
                for part in environ.get("HARE_BASH_ENV", "").split(",")
                if (name := part.strip())
            ),
        )


def _number(environ: Mapping[str, str], name: str, default: float) -> float:
    text = environ.get(name, "").strip()
    try:
        value = float(text) if text else default
    except ValueError:
        raise ValueError(f"{name} is not a number: {text!r}") from None
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


async def run(settings: Settings) -> int:
    """Serve until told to stop; the exit code."""
    host, port = settings.probe
    where = f"{host}:{port}"
    if not await wait_until_blocked(host, port, settings.start_timeout_s):
        log.error(
            "%s can still be reached after %gs: the sandbox's network rules are not in "
            "force, so it runs nothing",
            where,
            settings.start_timeout_s,
        )
        return 1
    log.info("network rules in force", extra={"probe": where})

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    guard = BashGuard()
    shell = Shell(guard, settings.session, extra_env=settings.bash_env)
    runner = Runner(ToolContext(settings.workspace, shell=shell), settings.token)
    try:
        await runner.start(settings.host, settings.port)
    except OSError as exc:
        log.error("cannot listen on %s:%d: %s", settings.host, settings.port, exc)
        return 1
    log.info("listening", extra={"port": runner.port, "session": settings.session})
    try:
        await stop.wait()
    finally:
        await runner.close()
        guard.close()
        log.info("stopped")
    return 0


def main() -> int:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(make_formatter("json"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        settings = Settings.from_environ(os.environ)
    except ValueError as exc:
        log.error("cannot start: %s", exc)
        return 2
    return asyncio.run(run(settings))

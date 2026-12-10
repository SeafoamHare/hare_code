"""SessionRegistry: hare-core's sessions, served as the session.* and turn.* methods.

    registry = SessionRegistry(config)
    registry.register(table)       # session.create, session.subscribe, turn.start, ...
    ...
    await registry.aclose()        # at shutdown: cancel every turn, close every file

Each session is an AgentRunner (hare_code.agent.runner) under a fresh session_id, built
the way `hare chat --local` builds one (hare_code.agent_setup). Failures become JSON-RPC
errors: an unknown or closed session is SESSION_NOT_FOUND, a second turn while one runs
is TURN_IN_PROGRESS, nim without its API key is LLM_UNAVAILABLE, an unusable workspace
is INVALID_PARAMS.

A subscription sends the session's records to the connection that asked, through that
connection's forwarder (Connection.follow), and the connection keeps it and ends it when
it closes. turn.start answers once the turn has started: the turn runs in its own task,
and its progress and its end arrive as events (docs/design/s2-protocol.md).
"""

import asyncio
import logging
import secrets
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from hare_code import agent_setup
from hare_code.agent.llm import LLM
from hare_code.agent.loop import DEFAULT_MAX_STEPS
from hare_code.agent.recorder import JsonlRecorder
from hare_code.agent.runner import AgentRunner, RunnerClosedError, TurnInProgressError
from hare_code.agent.tools import ToolContext, ToolRegistry, default_tools
from hare_code.agent_setup import SYSTEM_PROMPT, LLMChoice
from hare_code.config import Config
from hare_code.core.dispatch import Connection, DispatchTable, RpcError
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    SubscribedResult,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    LLM_UNAVAILABLE,
    SESSION_NOT_FOUND,
    TURN_IN_PROGRESS,
)

log = logging.getLogger(__name__)

# (llm, model) -> (the LLM, or None when its API key is missing; a name to show for it)
type LLMFactory = Callable[[LLMChoice, str | None], tuple[LLM | None, str]]


def new_session_id() -> str:
    # Random, not counted: ids name session files, so they must not repeat across restarts.
    return f"s-{secrets.token_hex(4)}"


class SessionRegistry:
    def __init__(
        self,
        config: Config,
        *,
        make_llm: LLMFactory | None = None,
        new_id: Callable[[], str] = new_session_id,
    ) -> None:
        """make_llm is for tests; by default the LLM comes from config, as in `hare chat`."""
        self._config = config
        self._make_llm: LLMFactory = make_llm or (
            lambda choice, model: agent_setup.make_llm(choice, model, config)
        )
        self._new_id = new_id
        self._runners: dict[str, AgentRunner] = {}

    def register(self, table: DispatchTable) -> None:
        table.register(SessionCreateCommand.METHOD, SessionCreateCommand, self.create)
        table.register(SessionSubscribeCommand.METHOD, SessionSubscribeCommand, self.subscribe)
        table.register(
            SessionUnsubscribeCommand.METHOD, SessionUnsubscribeCommand, self.unsubscribe
        )
        table.register(SessionCloseCommand.METHOD, SessionCloseCommand, self.close)
        table.register(TurnStartCommand.METHOD, TurnStartCommand, self.start_turn)
        table.register(TurnCancelCommand.METHOD, TurnCancelCommand, self.cancel_turn)

    # ---- the methods; each takes (params, connection) like any handler ----

    async def create(self, command: SessionCreateCommand, _: Connection) -> SessionCreatedResult:
        context = self._workspace(command.workspace)
        llm, llm_name = self._make_llm(command.llm, command.model)
        if llm is None:
            raise RpcError(
                LLM_UNAVAILABLE,
                f"{command.llm} needs an API key: set NVIDIA_API_KEY where hare-core runs",
            )
        session_id = self._new_id()
        recorder = self._recorder(session_id) if command.record else None
        self._runners[session_id] = AgentRunner(
            llm=llm,
            tools=ToolRegistry(default_tools(), context),
            system=SYSTEM_PROMPT,
            max_steps=command.max_steps or DEFAULT_MAX_STEPS,
            recorder=recorder,
        )
        session_file = str(recorder.path) if recorder else None
        log.info(
            "session created",
            extra={
                "session_id": session_id,
                "llm": llm_name,
                "workspace": str(context.workspace),
                "session_file": session_file,
            },
        )
        return SessionCreatedResult(
            session_id=session_id,
            workspace=str(context.workspace),
            llm_name=llm_name,
            session_file=session_file,
        )

    async def subscribe(
        self, command: SessionSubscribeCommand, connection: Connection
    ) -> SubscribedResult:
        runner = self._runner(command.session_id)
        # No await from here on: no record can slip between the replay and the subscription.
        subscription = runner.subscribe(
            connection.follow(command.session_id), since_seq=command.since_seq
        )
        connection.add_subscription(command.session_id, subscription.unsubscribe)
        return SubscribedResult(
            last_seq=subscription.last_seq,
            turn_running=runner.turn_running,
            replay_from=subscription.replay_from,
        )

    async def unsubscribe(
        self, command: SessionUnsubscribeCommand, connection: Connection
    ) -> EmptyResult:
        self._runner(command.session_id)
        connection.drop_subscription(command.session_id)
        return EmptyResult()

    async def start_turn(self, command: TurnStartCommand, _: Connection) -> TurnStartResult:
        runner = self._runner(command.session_id)
        try:
            turn = runner.start_turn(command.text)
        except TurnInProgressError as exc:
            raise RpcError(TURN_IN_PROGRESS, str(exc), {"session_id": command.session_id}) from exc
        except RunnerClosedError as exc:  # a session.close got there first
            raise _not_found(command.session_id) from exc
        return TurnStartResult(turn=turn)

    async def cancel_turn(self, command: TurnCancelCommand, _: Connection) -> TurnCancelResult:
        return TurnCancelResult(cancelled=self._runner(command.session_id).cancel())

    async def close(self, command: SessionCloseCommand, _: Connection) -> EmptyResult:
        # Forget it first: from here on, every method on this id is SESSION_NOT_FOUND.
        runner = self._runners.pop(command.session_id, None)
        if runner is None:
            raise _not_found(command.session_id)
        await runner.aclose()
        log.info("session closed", extra={"session_id": command.session_id})
        return EmptyResult()

    async def aclose(self) -> None:
        """Close every session: cancel its turn, wait for it to end, close its file."""
        runners, self._runners = self._runners, {}
        if runners:
            log.info("closing sessions", extra={"count": len(runners)})
            await asyncio.gather(*(runner.aclose() for runner in runners.values()))

    # ---- helpers ----

    def _runner(self, session_id: str) -> AgentRunner:
        runner = self._runners.get(session_id)
        if runner is None:
            raise _not_found(session_id)
        return runner

    def _workspace(self, workspace: str) -> ToolContext:
        path = Path(workspace)
        # Relative would mean relative to hare-core's cwd, never what the client meant.
        if not path.is_absolute():
            raise _bad_workspace(workspace, "must be an absolute path")
        try:
            return ToolContext(path)
        except ValueError as exc:
            raise _bad_workspace(workspace, str(exc)) from exc

    def _recorder(self, session_id: str) -> JsonlRecorder | None:
        session_dir = self._config.session_dir
        if session_dir is None:
            return None
        path = session_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{session_id}.jsonl"
        try:
            return JsonlRecorder(path)
        except OSError as exc:
            log.error("cannot record to %s: %s", path, exc)
            raise RpcError(
                INTERNAL_ERROR, f"hare-core cannot write its session file: {exc.strerror}"
            ) from exc


def _not_found(session_id: str) -> RpcError:
    return RpcError(SESSION_NOT_FOUND, "Session not found", {"session_id": session_id})


def _bad_workspace(workspace: str, error: str) -> RpcError:
    return RpcError(INVALID_PARAMS, "Invalid params", {"workspace": workspace, "error": error})

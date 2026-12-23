"""SessionRegistry: hare-core's sessions, served as the session.*, turn.* and the
overview's core.subscribe / core.unsubscribe methods.

    registry = SessionRegistry(config)
    registry.register(table)       # session.create, session.subscribe, turn.start, ...
    ...
    await registry.aclose()        # at shutdown: cancel every turn, close every file

Each session is an AgentRunner (hare_code.agent.runner) under a fresh session_id, built
the way `hare chat --local` builds one (hare_code.agent_setup). Failures become JSON-RPC
errors: an unknown or closed session is SESSION_NOT_FOUND, a second turn while one runs
is TURN_IN_PROGRESS, nim without its API key is LLM_UNAVAILABLE, an unusable workspace
is INVALID_PARAMS.

A workspace is a path or a repo hare-core clones (ADR 0009); WebSocket connections are
capped (ADR 0010). With sandboxes (ADR 0013) it is always such a repo, the session's own:
that is all its sandbox is given. A session that ends has its sandbox deleted, and one is
resumed only once no sandbox of its is left, as hare-core then reads the workspace itself.

A session belongs to the owner of the token it was created with (ADR 0014). A connection
that showed a token reaches its owner's sessions only: any other is SESSION_NOT_FOUND, as if
it did not exist, is not in its overview, and is not resumed. A local connection reaches
every session. Each owner's sessions have memory of their own.

A session with bash in ask mode (session.create's `bash`, else HARE_BASH) waits before
every command until a client answers tool.approve, or approval_timeout_s passes
(core.approvals). Its summary is `waiting` meanwhile, so the overview shows who needs an
answer.

A subscription sends the session's records to the connection that asked, through that
connection's forwarder (Connection.follow), and the connection keeps it and ends it when
it closes. turn.start answers once the turn has started: the turn runs in its own task,
and its progress and its end arrive as events (docs/design/s2-protocol.md).

The registry also keeps a summary of each session (idle or running, turns, how the last
one ended, tokens so far) by watching each session's turn.* events, and announces every
change on an OverviewBus: session.created, session.updated, session.closed. core.subscribe
returns every summary and subscribes in one step, with no await between, so a client
never misses a change between the snapshot and the events.

A client that crashed never closes its session, and others may be using it, so hare-core
cannot tell at once that nobody wants it. It closes a session on its own only after
session_idle_hours in a row in which no turn ran, no connection was subscribed to it, and
the connection that created it was gone. The last one matters: hare tui subscribes to the
chosen session only, yet the others it created are still its. Watching the overview is not
using a session. The clock is monotonic: the time a laptop sleeps does not count.
"""

import asyncio
import logging
import re
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from hare_code import agent_setup
from hare_code.agent.approval import Approval
from hare_code.agent.compact import CompactionError
from hare_code.agent.events import (
    ApprovalRequested,
    ApprovalResolved,
    ClonedRepo,
    EventBus,
    HistoryCompacted,
    Record,
    SessionResumed,
    SessionSettings,
    SessionStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLM, Usage
from hare_code.agent.mcp.hub import McpHub, McpSnapshot
from hare_code.agent.openai_chat import HttpObserver
from hare_code.agent.policy import DEFAULT_RULES, Rule
from hare_code.agent.recorder import FileInUseError, JsonlRecorder, session_files
from hare_code.agent.resume import Restored, ResumeError, open_to_resume, recorded_owner
from hare_code.agent.runner import (
    REPLAY_BUFFER_EVENTS,
    AgentRunner,
    RunnerClosedError,
    TurnInProgressError,
)
from hare_code.agent.skills import SkillError
from hare_code.agent.tools import ToolContext
from hare_code.agent_setup import LLMChoice
from hare_code.config import Config, ToolMode
from hare_code.core.approvals import PendingApprovals
from hare_code.core.auth import is_name
from hare_code.core.dispatch import Connection, DispatchTable, RpcError
from hare_code.core.overview import OverviewBus, OverviewEvent
from hare_code.core.trace import Tracer
from hare_code.core.wire import wire_usage
from hare_code.core.workspaces import (
    CloneError,
    GitCloner,
    RepoError,
    check_repo,
    remove_workspace,
    shown_url,
)
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    CoreUnsubscribeCommand,
    EmptyResult,
    RepoSource,
    SessionCloseCommand,
    SessionCompactCommand,
    SessionCompactResult,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    SubscribedResult,
    ToolApproveCommand,
    ToolApproveResult,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import SessionSummary, TurnOutcome
from hare_code.protocol.envelope import (
    CANNOT_COMPACT,
    CLONE_FAILED,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    LLM_UNAVAILABLE,
    SESSION_NOT_FOUND,
    SESSION_OPEN,
    TURN_IN_PROGRESS,
)
from hare_code.protocol.events import SessionClosedEvent, SessionCreatedEvent, SessionUpdatedEvent
from hare_code.sandbox.client import sandboxed
from hare_code.sandbox.manager import SandboxError, SandboxManager

log = logging.getLogger(__name__)

# The connection's key for its overview subscription; session subscriptions use the id.
OVERVIEW_KEY = "core"
# How often to look for sessions nobody uses (sooner when the limit itself is shorter).
UNUSED_CHECK_S = 60.0

# (llm, model, who hears its HTTP calls) -> (the LLM, or None when its API key is
# missing; a name to show for it)
type LLMFactory = Callable[[LLMChoice, str | None, HttpObserver | None], tuple[LLM | None, str]]


def new_session_id() -> str:
    # Random, not counted: ids name session files, so they must not repeat across restarts.
    return f"s-{secrets.token_hex(4)}"


class _Use:
    """Who is using a session, or how long nobody has.

    Apart from _Session, because connections keep what hold() returns until they end, and
    must not keep a closed session's history with it.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._holders: set[object] = set()
        self._last_used = clock()

    def hold(self) -> Callable[[], None]:
        """Count as used until the function returned is called; twice is harmless."""
        holder = object()
        self._holders.add(holder)

        def release() -> None:
            if holder in self._holders:
                self._holders.remove(holder)
                self.touch()

        return release

    def touch(self) -> None:
        self._last_used = self._clock()

    def unused_s(self) -> float:
        return 0.0 if self._holders else self._clock() - self._last_used


@dataclass
class _Session:
    """A session's runner, and the summary the overview shows of it."""

    session_id: str
    owner: str | None
    runner: AgentRunner
    use: _Use
    approvals: PendingApprovals
    workspace: str
    llm_name: str
    turns: int = 0
    running: bool = False
    # The calls waiting for approval, as (agent, call_id): one per agent can wait at once.
    asking: set[tuple[str | None, str]] = field(default_factory=set)
    last_outcome: TurnOutcome | None = None
    usage: Usage | None = None  # turns that reported none are left out

    def summary(self) -> SessionSummary:
        return SessionSummary(
            session_id=self.session_id,
            workspace=self.workspace,
            llm_name=self.llm_name,
            state="waiting" if self.asking else "running" if self.running else "idle",
            turns=self.turns,
            last_outcome=self.last_outcome,
            usage=wire_usage(self.usage),
        )

    def observe_quietly(self, record: Record) -> None:
        self.observe(record)

    def observe(self, record: Record) -> bool:
        """Update the summary from one of the session's events; True when it changed.

        Turns are the root agent's: a subagent's run within one of them. A subagent's call
        waiting for approval makes the session wait all the same.
        """
        match record.event:
            case ApprovalRequested(agent=agent, call_id=call_id):
                self.asking.add((agent, call_id))
            case ApprovalResolved(agent=agent, call_id=call_id):
                self.asking.discard((agent, call_id))
            case TurnFinished() | TurnFailed() | TurnCancelled() as end if end.agent is not None:
                self._forget_asking(end.agent)
            case TurnStarted(agent=None, turn=turn):
                self.turns, self.running = turn, True
            case TurnFinished(agent=None, usage=usage):
                self._ended("finished", usage)
            case TurnFailed(agent=None, usage=usage):
                self._ended("failed", usage)
            case TurnCancelled(agent=None, usage=usage):
                self._ended("cancelled", usage)
            case HistoryCompacted(turn=None, usage=Usage() as usage):
                # Asked for between turns: in no turn's total, so added here.
                self.usage = usage if self.usage is None else self.usage + usage
            case _:
                return False
        return True

    def _ended(self, outcome: TurnOutcome, usage: Usage | None) -> None:
        self.running, self.last_outcome = False, outcome
        self._forget_asking(None)
        if usage is not None:
            self.usage = usage if self.usage is None else self.usage + usage

    def _forget_asking(self, agent: str | None) -> None:
        """agent's turn ended: a call it cancelled while waiting gets no approval.resolved.
        A foreground subagent's own turn ends before its parent's; a background one may
        outlive the turn that started it, and still waits."""
        self.asking = {key for key in self.asking if key[0] != agent}


class SessionRegistry:
    def __init__(
        self,
        config: Config,
        *,
        make_llm: LLMFactory | None = None,
        new_id: Callable[[], str] = new_session_id,
        clock: Callable[[], float] = time.monotonic,
        tracer: Tracer | None = None,
        rules: Sequence[Rule] = DEFAULT_RULES,
        instructions: Path | None = None,
        memory_dir: Path | None = None,
        skills_dir: Path | None = None,
        mcp: McpHub | None = None,
        cloner: GitCloner | None = None,
        sandboxes: SandboxManager | None = None,
    ) -> None:
        """make_llm and clock (seconds) are for tests; by default the LLM comes from config,
        as in `hare chat`.

        cloner: defaults to one into config.clone_dir, if set.

        sandboxes: started already, when sessions have sandboxes (ADR 0013); once a session
        has started, hare-core leaves its workspace to its sandbox. None: every tool runs in
        this process.

        rules: every session's allow and deny rules (agent_setup.load_rules); hare-core
        reads them once at start, so a test gets only the built-in ones unless it says so.

        instructions: the user's own HARE.md (config.instructions), read again by every
        session that starts or is resumed (docs/design/memory.md 4.1). hare-core passes it
        on; a test reads none unless it says so, never the HARE.md of whoever runs it.
        memory_dir (config.memory_dir) likewise: the model's notes, and its memory tools. An
        owner's sessions use owners/<name> in it.
        skills_dir (config.skills_dir) likewise: the user's skills, and the project ones.
        mcp: the process's MCP servers, started already; each session gets their tools as
        they are when it starts (docs/design/mcp.md 6). A test starts none unless it says so.

        tracer: hare-core's trace, when it is on. Each session then gets a SessionTrace
        that hears its events and its LLM's HTTP calls (docs/design/trace.md).
        """
        self._config = config
        self._make_llm: LLMFactory = make_llm or (
            lambda choice, model, observe: agent_setup.make_llm(choice, model, config, observe)
        )
        self._new_id = new_id
        self._clock = clock
        self._idle_limit_s = config.session_idle_hours * 3600
        self._tracer = tracer
        self._rules = tuple(rules)
        self._instructions = instructions
        self._memory_dir = memory_dir
        self._skills_dir = skills_dir
        self._mcp = mcp
        if cloner is None and config.clone_dir is not None:
            cloner = GitCloner(config.clone_dir, config.clone_timeout_s, config.bash_env)
        self._cloner = cloner
        if config.sandbox != "off" and sandboxes is None:
            raise ValueError("HARE_SANDBOX is on, but there are no sandboxes to run the tools in")
        self._sandboxes = sandboxes
        self._sessions: dict[str, _Session] = {}
        self._overview = OverviewBus()  # every session
        self._overviews: dict[str, OverviewBus] = {}  # by owner, the owner's
        self._closed = False

    def register(self, table: DispatchTable) -> None:
        table.register(CoreSubscribeCommand.METHOD, CoreSubscribeCommand, self.subscribe_overview)
        table.register(
            CoreUnsubscribeCommand.METHOD, CoreUnsubscribeCommand, self.unsubscribe_overview
        )
        table.register(SessionCreateCommand.METHOD, SessionCreateCommand, self.create)
        table.register(SessionResumeCommand.METHOD, SessionResumeCommand, self.resume)
        table.register(SessionSubscribeCommand.METHOD, SessionSubscribeCommand, self.subscribe)
        table.register(
            SessionUnsubscribeCommand.METHOD, SessionUnsubscribeCommand, self.unsubscribe
        )
        table.register(SessionCloseCommand.METHOD, SessionCloseCommand, self.close)
        table.register(SessionCompactCommand.METHOD, SessionCompactCommand, self.compact)
        table.register(TurnStartCommand.METHOD, TurnStartCommand, self.start_turn, waits=True)
        table.register(TurnCancelCommand.METHOD, TurnCancelCommand, self.cancel_turn)
        table.register(ToolApproveCommand.METHOD, ToolApproveCommand, self.approve)

    # ---- the methods; each takes (params, connection) like any handler ----

    async def create(
        self, command: SessionCreateCommand, connection: Connection
    ) -> SessionCreatedResult:
        if self._closed:
            raise RpcError(INTERNAL_ERROR, "hare-core is shutting down")
        if connection.remote and command.workspace is not None:
            raise _bad_workspace(
                command.workspace,
                "over WebSocket hare-core picks the workspace: give repo, not a path",
            )
        if self._sandboxes is not None and command.workspace is not None:
            raise _bad_workspace(
                command.workspace,
                "this hare-core runs each session in a sandbox (HARE_SANDBOX), which is given "
                "one repo: give repo, not a path",
            )
        # Before the clone, so a refused session costs none.
        bash = self._capped(connection, "bash", command.bash, self._config.bash)
        write = self._capped(connection, "write", command.write, self._config.write)
        session_id = self._new_id()
        repo: ClonedRepo | None = None
        if command.repo is not None:
            context, repo = await self._clone(session_id, command.repo)
        else:
            assert command.workspace is not None
            context = self._workspace(command.workspace)
        name = agent_setup.session_name(session_id)
        settings = SessionSettings(
            session_id=session_id,
            workspace=str(context.workspace),
            llm=command.llm,
            model=agent_setup.model_name(command.llm, command.model, self._config),
            bash=bash,
            write=write,
            max_steps=command.max_steps or self._config.max_steps,
            task_list=name,
            subagents=self._config.subagents,
            repo=repo,
            owner=connection.owner,
        )

        def open_recorder() -> JsonlRecorder | None:
            return self._recorder(name) if command.record else None

        try:
            return self._start(settings, context, connection, open_recorder)
        except BaseException:
            if repo is not None:
                remove_workspace(context.workspace.parent)
            raise

    async def _clone(self, session_id: str, source: RepoSource) -> tuple[ToolContext, ClonedRepo]:
        details: dict[str, JsonValue] = {"repo": shown_url(source.url)}
        if self._cloner is None:
            raise RpcError(
                INVALID_PARAMS,
                "Invalid params",
                {**details, "error": "hare-core clones no repos (its HARE_CLONE_DIR is empty)"},
            )
        try:
            spec = check_repo(source.url, source.ref)
        except RepoError as exc:
            raise RpcError(
                INVALID_PARAMS, "Invalid params", {**details, "error": str(exc)}
            ) from exc
        try:
            cloned = await self._cloner.clone(session_id, spec)
        except CloneError as exc:
            log.warning(
                "clone failed",
                extra={
                    "session_id": session_id,
                    **details,
                    "reason": exc.reason,
                    "error": str(exc),
                },
            )
            raise RpcError(CLONE_FAILED, str(exc), {**details, "reason": exc.reason}) from exc
        try:
            if self._closed:
                raise RpcError(INTERNAL_ERROR, "hare-core is shutting down")
            context = self._workspace(str(cloned.path))
        except BaseException:
            remove_workspace(cloned.path.parent)
            raise
        return context, ClonedRepo(url=spec.url, ref=spec.ref, commit=cloned.commit)

    async def resume(
        self, command: SessionResumeCommand, connection: Connection
    ) -> SessionCreatedResult:
        """Go on with a closed session from its file (docs/design/session-resume.md 5)."""
        if self._closed:
            raise RpcError(INTERNAL_ERROR, "hare-core is shutting down")
        session_dir = self._config.session_dir
        if session_dir is None:
            raise RpcError(
                INVALID_PARAMS,
                "Invalid params",
                {"error": "hare-core keeps no session files (its HARE_SESSION_DIR is empty)"},
            )
        recorder, restored, session_id = await self._open_to_resume(
            session_dir, command.session_id, connection
        )
        try:
            recorded = restored.settings
            if recorded.session_id != session_id:
                raise _cannot_resume(session_id, f"the file is of session {recorded.session_id}")
            if not _reaches(connection, recorded.owner):  # what the session goes on with
                raise _not_found(session_id)
            if self._closed or session_id in self._sessions:  # while the file was read
                raise _open(session_id)
            if connection.remote and not (
                self._cloner is not None and self._cloner.holds(Path(recorded.workspace))
            ):
                raise _cannot_resume(
                    session_id,
                    "over WebSocket only a session whose workspace hare-core cloned can be "
                    "resumed; resume this one over TCP",
                )
            if self._sandboxes is not None:
                await self._ready_for_sandbox(self._sandboxes, session_id, recorded.workspace)
            try:
                context = self._workspace(recorded.workspace)
            except RpcError as exc:
                error = exc.data.get("error") if isinstance(exc.data, dict) else exc.message
                raise _cannot_resume(
                    session_id, f"its workspace {recorded.workspace} cannot be used: {error}"
                ) from exc
            settings = agent_setup.resumed_settings(
                recorded,
                self._config,
                llm=command.llm,
                model=command.model,
                bash=self._capped(connection, "bash", command.bash, recorded.bash),
                write=self._capped(connection, "write", command.write, recorded.write),
                max_steps=command.max_steps,
            )
            return self._start(settings, context, connection, lambda: recorder, restored)
        except BaseException:
            recorder.close()  # _start closed it already if it got that far: harmless
            raise

    async def _ready_for_sandbox(
        self, sandboxes: SandboxManager, session_id: str, workspace: str
    ) -> None:
        """Before a session is resumed with a sandbox: refuse a workspace that is not its
        own repo, and see that no sandbox is left that could change it."""
        # Strict: a session from before may name all of clone_dir, or another one's repo.
        if self._cloner is None or not self._cloner.owns(session_id, Path(workspace)):
            raise _cannot_resume(
                session_id,
                "this hare-core runs each session in a sandbox (HARE_SANDBOX), so only a "
                "session whose workspace it cloned can be resumed",
            )
        try:
            await sandboxes.gone(session_id)
        except SandboxError as exc:
            raise RpcError(
                INTERNAL_ERROR, f"cannot resume yet: {exc}", {"session_id": session_id}
            ) from exc
        if self._closed or session_id in self._sessions:  # meanwhile
            raise _open(session_id)

    def _start(
        self,
        settings: SessionSettings,
        context: ToolContext,
        connection: Connection,
        open_recorder: Callable[[], JsonlRecorder | None],
        restored: Restored | None = None,
    ) -> SessionCreatedResult:
        """Build the session from its settings, new or resumed, and announce it.

        open_recorder is called once the LLM is there, so a session refused for a missing
        API key leaves no file behind.
        """
        session_id = settings.session_id
        # The session's trace, and so its LLM, need the id.
        trace = self._tracer.session(session_id) if self._tracer is not None else None
        llm, llm_name = self._make_llm(
            settings.llm, settings.model, trace.on_llm_http if trace is not None else None
        )
        if llm is None:
            raise RpcError(
                LLM_UNAVAILABLE,
                f"{settings.llm} needs an API key: set NVIDIA_API_KEY where hare-core runs",
            )
        recorder = open_recorder()
        try:
            name = settings.task_list
            tasks = agent_setup.task_store(self._config, name) if name is not None else None
            bash, write = settings.bash, settings.write
            approvals = PendingApprovals(self._config.approval_timeout_s)
            shell = agent_setup.shell(self._config, bash, session_id)
            context = replace(
                context,
                tasks=tasks,
                shell=shell,
                approver=approvals.ask,
                policy=agent_setup.policy(self._rules, {"bash": bash, "write_file": write}),
            )
            settings = settings.model_copy(update={"task_list": name if tasks else None})
            opening = (
                SessionStarted(**settings.model_dump())
                if restored is None
                else SessionResumed(**settings.model_dump())
            )
            writes = write != "off"
            memory = agent_setup.load_memory(
                self._instructions,
                self._memory_of(settings.owner),
                context.workspace,
                self._rules,
            )
            skills = agent_setup.load_skills(self._skills_dir, context.workspace, self._rules)
            context = replace(context, memory=memory, skills=skills)
            bus = EventBus(last_seq=restored.last_seq if restored else 0)
            if self._sandboxes is not None:  # last: the lines above read the workspace
                executor = self._sandboxes.executor(session_id, context.workspace, bus)
                context = sandboxed(context, executor)
            mcp = self._mcp.snapshot(self._rules) if self._mcp is not None else McpSnapshot()
            runner = AgentRunner(
                llm=llm,
                tools=agent_setup.tool_registry(
                    self._config,
                    context,
                    llm=llm,
                    events=bus,
                    write=writes,
                    subagents=settings.subagents,
                    restored=restored,
                    mcp=mcp.tools,
                ),
                system=agent_setup.system_prompt(
                    tasks=tasks is not None,
                    bash=shell is not None,
                    write=writes,
                    sandbox=self._sandboxes is not None,
                    memory=memory,
                    skills=skills,
                    subagents=settings.subagents,
                    mcp=bool(mcp.tools),
                ),
                bus=bus,
                max_steps=settings.max_steps,
                recorder=recorder,
                opening=opening,
                memory=memory.event(),
                skills=skills.event(),
                mcp=mcp.event(),
                restored=restored,
                compactor=agent_setup.compactor(self._config),
            )
        except BaseException:
            if recorder is not None:
                recorder.close()
            raise
        use = _Use(self._clock)
        session = _Session(
            session_id,
            settings.owner,
            runner,
            use,
            approvals,
            str(context.workspace),
            llm_name,
        )
        opened_seq = runner.opening_seq
        assert opened_seq is not None  # every session here has an opening
        # From the opening on: what came before it is the file's, not this run's.
        since = 0 if restored is None else restored.last_seq
        if restored is not None:
            session.turns = restored.turns
            session.last_outcome = restored.last_outcome
            session.usage = restored.usage
            # A turn the file left open was just ended: count it, before anyone is told.
            runner.subscribe(session.observe_quietly, since_seq=since).unsubscribe()
        if trace is not None:
            # Before _observe, which pushes the overview's events at once: in the trace, an
            # event must come before the pushes it causes. since: the opening too.
            runner.subscribe(trace.on_record, since_seq=since)
        runner.subscribe(lambda record: self._observe(session, record))
        self._sessions[session_id] = session
        # Not the key of a subscription: the creator may also subscribe, and unsubscribe.
        connection.add_subscription(f"created {session_id}", use.hold())
        self._announce(session, SessionCreatedEvent(summary=session.summary()))
        session_file = str(recorder.path) if recorder else None
        log.info(
            "session resumed" if restored else "session created",
            extra={
                "session_id": session_id,
                "owner": settings.owner,
                "llm": llm_name,
                "workspace": str(context.workspace),
                "session_file": session_file,
                "bash": bash,
                "write": write,
                "repo": shown_url(settings.repo.url) if settings.repo else None,
            },
        )
        return SessionCreatedResult(
            session_id=session_id,
            workspace=str(context.workspace),
            llm_name=llm_name,
            session_file=session_file,
            opened_seq=opened_seq,
        )

    async def _open_to_resume(
        self, session_dir: Path, session_id: str | None, connection: Connection
    ) -> tuple[JsonlRecorder, Restored, str]:
        """The session file to resume, locked and restored, and its session's id.

        Without an id, the newest file nobody records to: one that another hare process
        holds (a second hare-core on the same session_dir) is passed over, as this
        hare-core's own open sessions are. Asked for by id, it is SESSION_OPEN. A session
        the connection does not reach is passed over too; by id, it is not found, before
        anything else about its file could be told.
        """
        for path, found in self._files_to_resume(session_dir, session_id, connection):
            if connection.owner is not None:
                owner = await asyncio.to_thread(recorded_owner, path)
                if not _reaches(connection, owner):
                    if session_id is None:
                        continue
                    raise _not_found(found)
            try:
                # In a thread: a long session's file takes a while to read.
                recorder, restored = await asyncio.to_thread(
                    open_to_resume, path, tail_size=REPLAY_BUFFER_EVENTS
                )
            except FileInUseError as exc:
                if session_id is None:
                    continue
                raise _open(found) from exc
            except FileNotFoundError as exc:  # gone since it was found
                if session_id is None:
                    continue
                raise _not_found(found) from exc
            except ResumeError as exc:
                raise _cannot_resume(found, str(exc)) from exc
            except OSError as exc:
                log.error("cannot resume from %s: %s", path, exc)
                raise RpcError(
                    INTERNAL_ERROR, f"hare-core cannot read the session file: {exc.strerror}"
                ) from exc
            return recorder, restored, found
        raise RpcError(SESSION_NOT_FOUND, "No session to resume", {"session_dir": str(session_dir)})

    def _files_to_resume(
        self, session_dir: Path, session_id: str | None, connection: Connection
    ) -> list[tuple[Path, str]]:
        """The session files that may be resumed, newest first, each with its session's id.

        Only by id, within session_dir: a client never names a path, or hare-core would
        read any file it is pointed at (docs/design/session-resume.md 6). Without an id,
        every hare-core session that is not open here. `hare chat --local` files share the
        directory but are not hare-core's sessions: they are resumed with --local.
        """
        if session_id is not None:
            if not _SESSION_ID.fullmatch(session_id):
                raise _not_found(session_id)
            if session_id in self._sessions:
                self._session(session_id, connection)  # not found, when it is another's
                raise _open(session_id)
        candidates: list[tuple[Path, str]] = []
        for path in session_files(session_dir):
            found = _id_in_name(path)
            if session_id is None:
                if found is not None and found not in self._sessions:
                    candidates.append((path, found))
            elif found == session_id:
                return [(path, found)]
        if session_id is not None:
            raise _not_found(session_id)
        return candidates

    async def subscribe(
        self, command: SessionSubscribeCommand, connection: Connection
    ) -> SubscribedResult:
        session = self._session(command.session_id, connection)
        runner = session.runner
        # No await from here on: no record can slip between the replay and the subscription.
        subscription = runner.subscribe(
            connection.follow(command.session_id), since_seq=command.since_seq
        )
        unsubscribe, release = subscription.unsubscribe, session.use.hold()

        def end() -> None:  # the connection keeps this: it must not refer to the session
            unsubscribe()
            release()

        connection.add_subscription(command.session_id, end)
        return SubscribedResult(
            last_seq=subscription.last_seq,
            turn_running=runner.turn_running,
            replay_from=subscription.replay_from,
        )

    async def unsubscribe(
        self, command: SessionUnsubscribeCommand, connection: Connection
    ) -> EmptyResult:
        self._session(command.session_id, connection)
        connection.drop_subscription(command.session_id)
        return EmptyResult()

    async def start_turn(
        self, command: TurnStartCommand, connection: Connection
    ) -> TurnStartResult:
        runner = self._session(command.session_id, connection).runner
        try:
            turn = await runner.start_turn(command.text, skill=command.skill)
        except SkillError as exc:
            raise RpcError(
                INVALID_PARAMS,
                "Invalid params",
                {"session_id": command.session_id, "error": str(exc)},
            ) from exc
        except TurnInProgressError as exc:
            raise RpcError(TURN_IN_PROGRESS, str(exc), {"session_id": command.session_id}) from exc
        except RunnerClosedError as exc:  # a session.close got there first
            raise _not_found(command.session_id) from exc
        return TurnStartResult(turn=turn)

    async def compact(
        self, command: SessionCompactCommand, connection: Connection
    ) -> SessionCompactResult:
        runner = self._session(command.session_id, connection).runner
        details: dict[str, JsonValue] = {"session_id": command.session_id}
        try:
            turns = runner.start_compaction(command.focus)
        except TurnInProgressError as exc:
            raise RpcError(TURN_IN_PROGRESS, str(exc), details) from exc
        except CompactionError as exc:
            raise RpcError(CANNOT_COMPACT, str(exc), details) from exc
        except RunnerClosedError as exc:  # a session.close got there first
            raise _not_found(command.session_id) from exc
        log.info("session.compact", extra={"session_id": command.session_id, "turns": turns})
        return SessionCompactResult(turns_summarized=turns)

    async def cancel_turn(
        self, command: TurnCancelCommand, connection: Connection
    ) -> TurnCancelResult:
        runner = self._session(command.session_id, connection).runner
        return TurnCancelResult(cancelled=runner.cancel())

    async def approve(
        self, command: ToolApproveCommand, connection: Connection
    ) -> ToolApproveResult:
        session = self._session(command.session_id, connection)
        reason = command.reason if command.decision == "deny" else None
        approval = Approval(command.decision, by=connection.name, reason=reason)
        accepted = session.approvals.answer(command.call_id, approval, agent=command.agent)
        log.info(
            "tool.approve",
            extra={
                "session_id": command.session_id,
                "agent": command.agent,
                "call_id": command.call_id,
                "decision": command.decision,
                "by": connection.name,
                "accepted": accepted,
            },
        )
        return ToolApproveResult(accepted=accepted)

    async def close(self, command: SessionCloseCommand, connection: Connection) -> EmptyResult:
        session = self._session(command.session_id, connection)
        # Forget it first: from here on, every method on this id is SESSION_NOT_FOUND.
        del self._sessions[command.session_id]
        await self._end(session)
        return EmptyResult()

    async def subscribe_overview(
        self, _: CoreSubscribeCommand, connection: Connection
    ) -> CoreSubscribedResult:
        # No await from here on: no change can slip between the snapshot and the subscription.
        sessions = [s.summary() for s in self._sessions.values() if _reaches(connection, s.owner)]
        overview = self._overview_of(connection.owner)
        connection.add_subscription(OVERVIEW_KEY, overview.subscribe(connection.send_event))
        return CoreSubscribedResult(last_seq=overview.last_seq, sessions=sessions)

    async def unsubscribe_overview(
        self, _: CoreUnsubscribeCommand, connection: Connection
    ) -> EmptyResult:
        connection.drop_subscription(OVERVIEW_KEY)
        return EmptyResult()

    async def aclose(self) -> None:
        """Close every session: cancel its turn, wait for it to end, close its file.

        From here on session.create is refused, so no session outlives this.
        """
        self._closed = True
        sessions, self._sessions = self._sessions, {}
        if sessions:
            log.info("closing sessions", extra={"count": len(sessions)})
            await asyncio.gather(*(self._end(session) for session in sessions.values()))

    # ---- closing what nobody uses ----

    async def close_unused_forever(self) -> None:
        """Run close_unused every so often, until cancelled. Returns at once when
        session_idle_hours is 0."""
        while self._idle_limit_s > 0:
            await asyncio.sleep(min(UNUSED_CHECK_S, max(self._idle_limit_s, 1.0)))
            try:
                await self.close_unused()
            except Exception:
                log.exception("closing unused sessions failed")  # try again next time

    async def close_unused(self) -> None:
        """Close every session nobody has used for session_idle_hours."""
        if self._idle_limit_s <= 0:
            return
        for session_id, session in tuple(self._sessions.items()):
            unused_s = session.use.unused_s()
            if session.runner.turn_running or unused_s < self._idle_limit_s:
                continue
            log.info(
                "closing a session nobody uses",
                extra={"session_id": session_id, "unused_hours": round(unused_s / 3600, 1)},
            )
            # Forgotten first, as in close(). No turn runs, so _end has nothing to wait for.
            if self._sessions.pop(session_id, None) is not None:
                await self._end(session)

    # ---- helpers ----

    async def _end(self, session: _Session) -> None:
        """Cancel the turn and close the file (the turn's end updates the overview), then
        announce the close."""
        await session.runner.aclose()
        # No await since its file was closed: whoever resumes it finds the sandbox given up.
        if self._sandboxes is not None:
            self._sandboxes.release(session.session_id)
        self._announce(session, SessionClosedEvent())
        log.info("session closed", extra={"session_id": session.session_id})

    def _observe(self, session: _Session, record: Record) -> None:
        if session.observe(record):
            session.use.touch()  # a turn started, waits for an approval, or ended
            self._announce(session, SessionUpdatedEvent(summary=session.summary()))

    def _overview_of(self, owner: str | None) -> OverviewBus:
        if owner is None:
            return self._overview
        return self._overviews.setdefault(owner, OverviewBus())

    def _announce(self, session: _Session, event: OverviewEvent) -> None:
        """Tell the local connections that follow the overview, and the session's owner."""
        self._overview.emit(session.session_id, event)
        if session.owner is not None:
            self._overview_of(session.owner).emit(session.session_id, event)

    def _session(self, session_id: str, connection: Connection) -> _Session:
        """The open session a message on `connection` is about. The only way to one, so that
        no method forgets whose it is (ADR 0014)."""
        session = self._sessions.get(session_id)
        if session is None or not _reaches(connection, session.owner):
            raise _not_found(session_id)
        return session

    def _memory_of(self, owner: str | None) -> Path | None:
        """The memory directory of an owner's sessions. The global memory goes into every
        system prompt, so what one person's model wrote must not reach another's."""
        if self._memory_dir is None or owner is None:
            return self._memory_dir
        if not is_name(owner):  # from a session file: never a way out of the directory
            raise RpcError(INTERNAL_ERROR, "the session's owner is not a name")
        return self._memory_dir / "owners" / owner

    def _capped(
        self,
        connection: Connection,
        tool: Literal["bash", "write"],
        asked: ToolMode | None,
        otherwise: ToolMode,
    ) -> ToolMode:
        """asked, else otherwise; over WebSocket, asking above the cap is refused and
        otherwise is lowered to it."""
        mode = asked or otherwise
        if not connection.remote:
            return mode
        cap = self._config.remote_bash_max if tool == "bash" else self._config.remote_write_max
        if asked is not None and _MODE_RANK[asked] > _MODE_RANK[cap]:
            raise RpcError(
                INVALID_PARAMS,
                "Invalid params",
                {
                    tool: asked,
                    "error": f"over WebSocket {tool} may be {cap} at most "
                    f"(hare-core's HARE_REMOTE_{tool.upper()}_MAX)",
                },
            )
        return mode if _MODE_RANK[mode] <= _MODE_RANK[cap] else cap

    def _workspace(self, workspace: str) -> ToolContext:
        path = Path(workspace)
        # Relative would mean relative to hare-core's cwd, never what the client meant.
        if not path.is_absolute():
            raise _bad_workspace(workspace, "must be an absolute path")
        try:
            return ToolContext(path)
        except ValueError as exc:
            raise _bad_workspace(workspace, str(exc)) from exc

    def _recorder(self, name: str) -> JsonlRecorder | None:
        session_dir = self._config.session_dir
        if session_dir is None:
            return None
        path = session_dir / f"{name}.jsonl"
        try:
            return JsonlRecorder(path)
        except OSError as exc:
            log.error("cannot record to %s: %s", path, exc)
            raise RpcError(
                INTERNAL_ERROR, f"hare-core cannot write its session file: {exc.strerror}"
            ) from exc


_MODE_RANK: dict[ToolMode, int] = {"off": 0, "ask": 1, "allow": 2}

# What a session id in a file name looks like: `s-` and hex from new_session_id, or a
# test's own ids. Nothing a glob or a path could make more of.
_SESSION_ID = re.compile(r"s-[0-9A-Za-z_]+")


def _id_in_name(path: Path) -> str | None:
    """The hare-core session id in a session file's name, `<date>-<time>-<id>.jsonl`."""
    parts = path.stem.split("-", 2)
    if len(parts) == 3 and _SESSION_ID.fullmatch(parts[2]):
        return parts[2]
    return None


def _reaches(connection: Connection, owner: str | None) -> bool:
    """Whether a session of `owner`'s is there at all for this connection (ADR 0014)."""
    return connection.owner is None or connection.owner == owner


def _open(session_id: str) -> RpcError:
    return RpcError(SESSION_OPEN, "Session is open", {"session_id": session_id})


def _cannot_resume(session_id: str, error: str) -> RpcError:
    return RpcError(INVALID_PARAMS, "Invalid params", {"session_id": session_id, "error": error})


def _not_found(session_id: str) -> RpcError:
    return RpcError(SESSION_NOT_FOUND, "Session not found", {"session_id": session_id})


def _bad_workspace(workspace: str, error: str) -> RpcError:
    return RpcError(INVALID_PARAMS, "Invalid params", {"workspace": workspace, "error": error})

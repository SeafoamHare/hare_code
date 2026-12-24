"""A session in hare-core, driven over one connection: what `hare chat` talks to.

    session = await RemoteSession.open(host, port, command, on_event=show, timeout=5.0)
    await session.run_turn("How long is README.md?")   # returns once the turn has ended
    await session.aclose()                             # session.close, then hang up

A turn runs in hare-core and reports only through events, so run_turn waits for the
turn's last event (turn.finished, turn.failed or turn.cancelled), not for a reply. Every
event of the session goes to on_event first, so the screen shows the end before
run_turn returns.

Cancelling run_turn (Ctrl+C) sends turn.cancel and waits for that turn's
turn.cancelled before the cancel goes on: hare-core keeps the session, and the next
turn starts from a valid history, as with `hare chat --local`. After leave(), it returns
at once instead: aclose() comes next, and closing the session stops its turn.

If the connection ends while run_turn waits, it raises AgentUnavailable instead of
waiting forever.

With `ask`, run_turn also answers the turn's approval.requested events: it asks (the
terminal), then sends tool.approve. Sessions are shared, so another client may answer
first; then approval.resolved arrives meanwhile, and the question is withdrawn. Without
`ask`, someone else must answer, or hare-core's timeout does.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Self

from pydantic import BaseModel

from hare_code.agent.skills import parse_skill_request
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
    SessionSubscribeCommand,
    SubscribedResult,
    ToolApproveCommand,
    ToolApproveResult,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import Decision
from hare_code.protocol.events import (
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    CallKey,
    EventParams,
    SkillsLoadedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    call_key,
)
from hare_code.protocol.transport import WsEndpoint
from hare_code.rpc_client import AgentUnavailable, ClientError, EventHandler, RpcClient

TURN_ENDS = (TurnFinishedEvent, TurnFailedEvent, TurnCancelledEvent)

# Asks a person about one command: (decision, what the model is told on deny or None).
type Ask = Callable[[ApprovalRequestedEvent], Awaitable[tuple[Decision, str | None]]]


class RemoteSession:
    def __init__(self, on_event: EventHandler, timeout: float, ask: Ask | None = None) -> None:
        """Use open(): it connects, then creates and subscribes the session."""
        self._on_event = on_event
        self._timeout = timeout
        self._ask = ask
        # approval.requested not resolved yet, by call; and those already asked about
        self._pending: dict[CallKey, ApprovalRequestedEvent] = {}
        self._asked: set[CallKey] = set()
        self._client: RpcClient | None = None
        self._created: SessionCreatedResult | None = None
        # The newest turn hare-core said started, and the newest it said ended.
        self._started = 0
        self._ended = 0
        self._skills: frozenset[str] = frozenset()  # those skills.loaded lists as usable
        self._changed = asyncio.Event()
        self._lost: str | None = None  # how the connection ended, once it has
        self._leaving = False
        self._watch: asyncio.Task[None] | None = None

    @classmethod
    async def open(
        cls,
        host: str,
        port: int,
        command: SessionCreateCommand | SessionResumeCommand,
        *,
        on_event: EventHandler,
        timeout: float = 5.0,
        ask: Ask | None = None,
        ws: WsEndpoint | None = None,
        open_timeout: float | None = None,
    ) -> Self:
        """Connect, create (or resume) the session, subscribe to its events.

        open_timeout: for session.create, which waits for a clone.

        Raises what RpcClient raises: AgentUnavailable when hare-core is not there,
        RpcCallError when it refuses the session (LLM_UNAVAILABLE, INVALID_PARAMS, and
        for a resume SESSION_NOT_FOUND, SESSION_OPEN).
        """
        session = cls(on_event, timeout, ask)
        client = await RpcClient.connect(host, port, timeout, on_event=session._receive, ws=ws)
        session._client = client
        try:
            session._created = await client.call(
                command.METHOD, command, SessionCreatedResult, open_timeout or timeout
            )
            # From the opening on: what the session read (memory.loaded) is shown first.
            subscribe = SessionSubscribeCommand(
                session_id=session.session_id, since_seq=session.created.opened_seq
            )
            await session._call(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)
        except BaseException:
            await client.close()
            raise
        session._watch = asyncio.get_running_loop().create_task(session._watch_connection())
        return session

    @property
    def created(self) -> SessionCreatedResult:
        """hare-core's answer to session.create: the id, workspace, LLM and session file."""
        assert self._created is not None, "use RemoteSession.open()"
        return self._created

    @property
    def session_id(self) -> str:
        return self.created.session_id

    async def run_turn(self, text: str) -> None:
        """Start a turn and return once it has ended, however it ended."""
        try:
            request = parse_skill_request(text, self._skills)
            if request is None:
                command = TurnStartCommand(session_id=self.session_id, text=text)
            else:
                command = TurnStartCommand(
                    session_id=self.session_id, text=request[1], skill=request[0]
                )
            # A project's skill may first need the session's sandbox to start, which hare-core
            # puts a limit on. Giving up earlier would show a turn that starts as failed.
            started = await self._call(
                TurnStartCommand.METHOD, command, TurnStartResult, patient=request is not None
            )
            await self._until_ended(started.turn)
        except asyncio.CancelledError:
            if not self._leaving:
                await self._cancel_turn()
            raise

    def leave(self) -> None:
        """The session is about to be closed: a cancelled run_turn need not stop its turn.

        _cancel_turn waits as long as the turn takes to stop; aclose() waits `timeout`.
        """
        self._leaving = True

    async def aclose(self) -> None:
        """Close the session in hare-core (its turn, its file), then the connection.

        Safe to repeat, and quiet when hare-core is already gone.
        """
        if self._watch is not None:
            self._watch.cancel()
        if self._client is None:
            return
        if self._lost is None and self._created is not None:
            command = SessionCloseCommand(session_id=self.session_id)
            with contextlib.suppress(ClientError):
                await self._call(SessionCloseCommand.METHOD, command, EmptyResult)
        await self._client.close()

    # ---- inside ----

    async def _call[R: BaseModel](
        self, method: str, params: BaseModel, result: type[R], *, patient: bool = False
    ) -> R:
        """patient: wait for the reply as long as the connection lasts."""
        assert self._client is not None
        return await self._client.call(method, params, result, None if patient else self._timeout)

    def _receive(self, params: EventParams) -> None:
        if self._created is None or params.session_id != self.session_id:
            return  # not ours (this connection subscribes to nothing else)
        event = params.event
        if isinstance(event, SkillsLoadedEvent):
            self._skills = frozenset(f.name for f in event.sources if f.status == "listed")
        # The turns counted are the session's own: a subagent's run inside one of them.
        if isinstance(event, TurnStartedEvent) and event.agent is None:
            self._started = max(self._started, event.turn)
        elif isinstance(event, TURN_ENDS):
            if event.agent is None:
                self._ended = max(self._ended, event.turn)
            # A cancelled turn resolves nothing it was asking.
            self._pending = {k: e for k, e in self._pending.items() if k[0] != event.agent}
        elif isinstance(event, ApprovalRequestedEvent):
            self._pending[call_key(event)] = event
        elif isinstance(event, ApprovalResolvedEvent):
            self._pending.pop(call_key(event), None)
        self._on_event(params)
        self._changed.set()

    async def _until_ended(self, turn: int) -> None:
        while self._ended < turn:
            if self._lost is not None:
                raise AgentUnavailable(f"the connection {self._lost}")
            waiting = [e for c, e in self._pending.items() if c not in self._asked]
            if self._ask is not None and waiting:
                self._asked.add(call_key(waiting[0]))
                await self._answer(waiting[0])
                continue
            self._changed.clear()
            await self._changed.wait()

    async def _answer(self, request: ApprovalRequestedEvent) -> None:
        """Ask, then send the answer; withdraw the question if it is answered elsewhere."""
        assert self._ask is not None
        asking = asyncio.ensure_future(self._ask(request))
        try:
            while not asking.done():
                if call_key(request) not in self._pending or self._lost is not None:
                    return  # answered by another client, timed out, or hare-core is gone
                self._changed.clear()
                changed = asyncio.ensure_future(self._changed.wait())
                try:
                    await asyncio.wait({asking, changed}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    changed.cancel()
            decision, reason = asking.result()
        finally:
            asking.cancel()
        if call_key(request) not in self._pending:
            return
        command = ToolApproveCommand(
            session_id=self.session_id,
            agent=request.agent,
            call_id=request.call_id,
            decision=decision,
            reason=reason,
        )
        # accepted: false means another answer got there first; approval.resolved says whose.
        await self._call(ToolApproveCommand.METHOD, command, ToolApproveResult)

    async def _cancel_turn(self) -> None:
        """Stop the turn run_turn was waiting for, and wait until hare-core says it stopped.

        turn.cancel is answered after every event sent before it (one connection, in
        order), so by then turn.started has arrived if the turn started at all.
        """
        command = TurnCancelCommand(session_id=self.session_id)
        await self._call(TurnCancelCommand.METHOD, command, TurnCancelResult)
        await self._until_ended(self._started)

    async def _watch_connection(self) -> None:
        assert self._client is not None
        self._lost = await self._client.wait_closed()
        self._changed.set()

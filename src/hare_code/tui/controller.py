"""TuiController: what `hare tui` does, apart from how it looks (docs/design/tui-scrollback.md 6).

One connection does it all (docs/design/s2-protocol.md, diagram D): the overview stream
keeps the summaries current, and the one session being watched sends its events, which the
same TerminalRenderer as `hare chat` turns into lines of text. Choosing another session
unsubscribes the old one and subscribes the new one with since_seq=0: hare-core replays its
buffer before the live events follow. What was shown stays shown (the terminal's
scrollback), so only the events not shown before are printed; all of them count for the
approvals waiting (docs/design/tui-scrollback.md 4).

A View shows it all: the lines of the transcript, the sessions, a status line, and whether
the watched session waits for an answer. The controller never imports a screen library, so
it can be tested with a View that only records what it is told.

What is typed goes to the session being watched, so only the user changes which one that
is. The one exception is an empty overview at the start: the first session to appear is
watched. When the watched session closes, none is chosen until the user picks one.

When the watched session waits for approval of a command or a file write
(approval.requested), what is typed answers it instead of starting a turn: `y` allows it
once, `a` for the rest of the session, `n` (or `n why not`) denies it, and tool.approve
sends the answer. Any client may answer, so one from elsewhere also ends the wait here.
However the TUI ends, aclose() closes only the sessions it created.

A line that starts with `/` is a command (tui-scrollback.md 3): /sessions, /watch N,
/new, /resume, /compact, /close, /quit, /help. `//` sends the rest, starting with one `/`,
to the model.
Sessions are numbered in the order this TUI first saw them, and never renumbered.

Everything runs on one event loop, RpcClient's reader included, so the event handler
calls the view directly.
"""

import asyncio
import contextlib
import io
from collections.abc import Callable, Coroutine, Mapping
from typing import Any, Protocol

from pydantic import BaseModel

from hare_code.agent.approval import denied
from hare_code.agent.skills import parse_skill_request
from hare_code.cli.render import TerminalRenderer
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    EmptyResult,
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
from hare_code.protocol.common import Decision, SessionSummary
from hare_code.protocol.events import (
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    CallKey,
    EventParams,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
    SkillsLoadedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
    call_key,
)
from hare_code.protocol.transport import WsEndpoint
from hare_code.rpc_client import AgentUnavailable, ClientError, RpcCallError, RpcClient
from hare_code.tui import table

OVERVIEW_EVENTS = (SessionCreatedEvent, SessionUpdatedEvent, SessionClosedEvent)
TURN_ENDS = (TurnFinishedEvent, TurnFailedEvent, TurnCancelledEvent)
ANSWERS: dict[str, Decision] = {"y": "allow", "a": "allow_session", "n": "deny"}
COMMANDS = ("/sessions", "/watch", "/new", "/resume", "/compact", "/close", "/quit", "/help")
HELP = (
    "/sessions      list every session, numbered",
    "/watch N       watch session N (or the session whose id starts with N)",
    "/new           start a new session and watch it",
    "/resume [ID]   go on with closed session ID (default: the newest) and watch it",
    "/compact [KEEP] summarize all but the last turn of the watched session, to make room;",
    "               KEEP: what the summary should keep in particular",
    "/close         close the session being watched",
    "/quit          quit; the sessions started here are closed",
    "/NAME [words]  ask for the skill NAME, if the session lists it",
    "//text         send text that starts with /",
)


class View(Protocol):
    """What the controller shows, and how. Each call is quick and never awaits."""

    def show_line(self, text: str) -> None:
        """A line of the watched session's transcript, or a note about it."""

    def start_transcript(self, summary: SessionSummary) -> None:
        """From now on the lines are this session's."""

    def session_changed(self, summary: SessionSummary) -> None:
        """A session appeared, or its summary changed."""

    def session_removed(self, session_id: str) -> None:
        """A session closed."""

    def set_status(self, text: str) -> None: ...

    def set_waiting(self, tool: str | None, label: str | None = None) -> None:
        """The tool whose call waits for an answer in the watched session, or None; and
        the label of the subagent that asks (None: the session's own agent)."""

    def inform(self, message: str, *, error: bool = False) -> None:
        """Something the user should know that is not part of the transcript."""

    def fail(self, message: str) -> None:
        """End the TUI with exit code 1, saying why (without the "hare: ")."""

    def quit(self) -> None:
        """End the TUI with exit code 0: the user asked to."""


class _Lines(io.StringIO):
    """What TerminalRenderer writes to: each whole line goes to `show`."""

    def __init__(self, show: Callable[[str], None]) -> None:
        super().__init__()
        self._show = show
        self._partial = ""

    def write(self, text: str) -> int:
        *lines, self._partial = (self._partial + text).split("\n")
        for line in lines:
            self._show(line)
        return len(text)


class TuiController:
    def __init__(
        self,
        view: View,
        host: str,
        port: int,
        new_session: SessionCreateCommand,
        *,
        timeout: float = 5.0,
        ws: WsEndpoint | None = None,
        create_timeout: float | None = None,
    ) -> None:
        """new_session: what a new session (or a question with none chosen) asks for.
        ws: connect over WebSocket to it instead of TCP to host:port.
        create_timeout: for a session.create that clones a repo."""
        self._view = view
        self._host = host
        self._port = port
        self._ws = ws
        self._new_session = new_session
        self._timeout = timeout
        self._create_timeout = max(timeout, create_timeout or timeout)
        self._client: RpcClient | None = None
        self._summaries: dict[str, SessionSummary] = {}
        self._numbers: dict[str, int] = {}  # session id -> its number in /sessions
        self._watching: str | None = None
        # Per session, the last event in the transcript (tui-scrollback.md 4).
        self._shown: dict[str, int] = {}
        self._skills: dict[str, frozenset[str]] = {}  # per session: the skills a user may ask for
        self._seen_seq = 0  # the last event of the watched session taken in since watching
        # The watched session's tool calls that wait for approval, oldest first.
        self._approvals: dict[CallKey, ApprovalRequestedEvent] = {}
        self._watched_any = False
        # Overview events that arrive before the snapshot is in; then None.
        self._early: list[EventParams] | None = []
        self._switching = asyncio.Lock()  # one switch of the watched session at a time
        self._mine: set[str] = set()  # sessions this TUI created, closed when it ends
        self._creating = 0  # session.create calls not answered yet
        self._created = asyncio.Event()  # set while _creating is 0
        self._created.set()
        self._tasks: set[asyncio.Task[None]] = set()
        self.renderer = TerminalRenderer(_Lines(view.show_line), show_user_text=True)
        self.quitting = False
        """From here on nothing that happens is news to the user: the view may be gone."""

    # ---- what the view reads ----

    @property
    def watching(self) -> str | None:
        return self._watching

    @property
    def approvals(self) -> Mapping[CallKey, ApprovalRequestedEvent]:
        return self._approvals

    @property
    def summaries(self) -> Mapping[str, SessionSummary]:
        return self._summaries

    def numbered(self) -> list[tuple[int, SessionSummary]]:
        """Every session with its number, in the order they appeared."""
        return [(self._numbers[sid], summary) for sid, summary in self._summaries.items()]

    # ---- the start and the end ----

    async def start(self) -> None:
        """Connect, show every session, and watch the first. A failure ends the TUI."""
        try:
            self._client = await RpcClient.connect(
                self._host, self._port, self._timeout, on_event=self._on_event, ws=self._ws
            )
            snapshot = await self._call(
                CoreSubscribeCommand.METHOD, CoreSubscribeCommand(), CoreSubscribedResult
            )
        except AgentUnavailable as exc:
            self._view.fail(f"{exc}; start it with: uv run hare-core")
            return
        except ClientError as exc:
            self._view.fail(str(exc))
            return
        self.spawn(self._watch_connection())
        for summary in snapshot.sessions:
            self._add(summary)
        # The reader may have delivered newer events before this coroutine got the reply.
        early, self._early = self._early or [], None
        for params in early:
            if params.seq > snapshot.last_seq:
                self._on_overview(params)
        if self._summaries:
            await self.watch(next(iter(self._summaries)))
        else:
            self._view.set_status(f"No session yet: Enter starts one in {self._where()}")

    async def aclose(self) -> None:
        """Close the sessions this TUI created, then the connection. However it ends."""
        self.quitting = True
        # A session.create on its way: its session is closed too, once its id is known.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max(self._timeout * 2, self._create_timeout)):
                await self._created.wait()
        for task in list(self._tasks):
            task.cancel()
        if self._client is None:
            return
        # All at once: with a hare-core that does not answer, one timeout for them all.
        await asyncio.gather(*(self._close(session_id) for session_id in self._mine))
        await self._client.close()

    def spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        """Run `coroutine` on its own; aclose() cancels it if it is still running."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- what the user does ----

    async def submit(self, text: str) -> bool:
        """Send what was typed: True once it is done with, False to leave it to edit."""
        if not text.strip():
            return False
        if text.startswith("/") and not text.startswith("//"):
            return await self._command(text)
        if text.startswith("//"):
            text = text[1:]
        if self._watching is not None and self._approvals:
            return await self._answer(self._watching, text)
        session_id = self._watching or await self._create()
        if session_id is None:
            return False
        command = TurnStartCommand(session_id=session_id, text=text)
        return await self._ask(TurnStartCommand.METHOD, command, TurnStartResult) is not None

    async def new_session(self) -> None:
        await self._create()

    async def _command(self, text: str) -> bool:
        name, _, argument = text.strip().partition(" ")
        argument = argument.strip()
        match name:
            case "/sessions":
                for line in table.lines(self.numbered(), self._watching):
                    self._view.show_line(line)
            case "/watch":
                session_id = self._find(argument)
                if session_id is None:
                    return False
                await self.watch(session_id)
            case "/new":
                await self.new_session()
            case "/resume":
                return await self._resume(argument)
            case "/compact":
                return await self._compact(argument)
            case "/close":
                if self._watching is None:
                    self._view.inform("No session is being watched.", error=True)
                    return False
                await self.close_session()
            case "/quit":
                self.quitting = True
                self._view.quit()
            case "/help":
                for line in HELP:
                    self._view.show_line(line)
            case _:
                # A skill the watched session lists, asked for as /name words; the commands
                # above come first (docs/design/skills.md 6.2).
                names = self._skills.get(self._watching or "", frozenset())
                request = parse_skill_request(text.strip(), names)
                if self._watching is not None and request is not None:
                    command = TurnStartCommand(
                        session_id=self._watching, text=request[1], skill=request[0]
                    )
                    # patient: a project's skill may first need the session's sandbox to
                    # start, which hare-core puts a limit on. Esc cancels it meanwhile.
                    started = await self._ask(
                        TurnStartCommand.METHOD, command, TurnStartResult, patient=True
                    )
                    return started is not None
                self._view.inform(f"unknown command {name}; /help lists them", error=True)
                return False
        return True

    async def _compact(self, focus: str) -> bool:
        """session.compact for the watched session. It answers at once; the summary comes
        later, as history.compacted, shown like any event."""
        if self._watching is None:
            self._view.inform("No session is being watched.", error=True)
            return False
        command = SessionCompactCommand(session_id=self._watching, focus=focus or None)
        result = await self._ask(
            SessionCompactCommand.METHOD, command, SessionCompactResult, refused="Cannot compact: "
        )
        if result is None:
            return False
        turns = result.turns_summarized
        self._view.inform(
            f"summarizing {turns} earlier turn{'s' if turns > 1 else ''}; esc stops it"
        )
        return True

    def _find(self, ref: str) -> str | None:
        """The session `ref` names: its number, or the start of its id. None: said why."""
        if not ref:
            self._view.inform("/watch N: which session? /sessions lists them", error=True)
            return None
        if ref.isdigit():
            found = [sid for sid in self._summaries if self._numbers[sid] == int(ref)]
        else:
            found = [sid for sid in self._summaries if sid.startswith(ref)]
        if len(found) == 1:
            return found[0]
        if found:
            self._view.inform(f"{ref} could be {', '.join(found)}", error=True)
        else:
            self._view.inform(f"no session {ref}; /sessions lists them", error=True)
        return None

    async def cancel_turn(self) -> None:
        if self._watching is None:
            return
        command = TurnCancelCommand(session_id=self._watching)
        result = await self._ask(TurnCancelCommand.METHOD, command, TurnCancelResult)
        if result is not None and not result.cancelled:
            self._view.inform("No turn is running in this session.")

    async def close_session(self) -> None:
        if self._watching is None:
            return
        command = SessionCloseCommand(session_id=self._watching)
        await self._ask(SessionCloseCommand.METHOD, command, EmptyResult)
        # session.closed takes it away.

    async def watch(self, session_id: str) -> None:
        """Show this session's transcript: stop the old subscription, replay the new one."""
        async with self._switching:
            if session_id == self._watching or session_id not in self._summaries:
                return
            previous, self._watching = self._watching, session_id
            self._watched_any = True
            self._seen_seq = 0
            shown = self._shown.get(session_id, 0)
            self._approvals.clear()  # the replay brings back any still waiting
            self._show_waiting()
            self._view.start_transcript(self._summaries[session_id])
            self._show_status(session_id)
            if previous is not None and previous in self._summaries:
                # Failing is harmless (it may just have been closed): _on_event skips the
                # events of a session that is not watched.
                unsubscribe = SessionUnsubscribeCommand(session_id=previous)
                with contextlib.suppress(ClientError):
                    await self._call(SessionUnsubscribeCommand.METHOD, unsubscribe, EmptyResult)
            # Its replayed events arrive before this reply, and _on_event already shows
            # them: _watching was set above.
            subscribe = SessionSubscribeCommand(session_id=session_id, since_seq=0)
            result = await self._ask(SessionSubscribeCommand.METHOD, subscribe, SubscribedResult)
            if result is None:
                if self._watching == session_id:  # not closed meanwhile
                    self._watching = None  # so that choosing it again tries again
                    number = self._numbers[session_id]
                    self._view.set_status(f"Could not watch {session_id}: /watch {number} to retry")
                return
            if result.replay_from is not None and result.replay_from > shown + 1:
                self._view.show_line(
                    f"(events {shown + 1}-{result.replay_from - 1} left hare-core's "
                    "buffer; the session file has them)"
                )
            if shown and result.last_seq <= shown:
                self._view.show_line("(nothing new)")

    # ---- what hare-core sends ----

    def _on_event(self, params: EventParams) -> None:
        if self.quitting:
            return  # the view may be gone
        if isinstance(params.event, OVERVIEW_EVENTS):
            if self._early is not None:
                self._early.append(params)
            else:
                self._on_overview(params)
            return
        # A session no longer watched may still send its last events, and subscribing again
        # after a timeout may replay what is already taken in: skip both.
        session_id = params.session_id
        if session_id != self._watching or params.seq <= self._seen_seq:
            return
        self._seen_seq = params.seq
        if isinstance(params.event, SkillsLoadedEvent):
            self._skills[session_id] = frozenset(
                f.name for f in params.event.sources if f.status == "listed"
            )
        # Every replayed event counts for the approvals waiting, but only those not
        # shown before are printed again (tui-scrollback.md 4).
        if params.seq > self._shown.get(session_id, 0):
            self._shown[session_id] = params.seq
            self.renderer(params.event)
        else:
            self.renderer.remember(params.event)
        self._track_approval(params.event)

    def _track_approval(self, event: object) -> None:
        before = next(iter(self._approvals), None)  # the call the prompt asks about
        match event:
            case ApprovalRequestedEvent():
                self._approvals[call_key(event)] = event
            case ApprovalResolvedEvent():
                self._approvals.pop(call_key(event), None)
            case _ if isinstance(event, TURN_ENDS):
                # Cancelled while waiting: no answer comes for what that agent asked.
                self._approvals = {k: e for k, e in self._approvals.items() if k[0] != event.agent}
            case _:
                return
        # Another call is asked about: none, or the next once the first is answered.
        if next(iter(self._approvals), None) != before:
            self._show_waiting()

    def _show_waiting(self) -> None:
        waiting = next(iter(self._approvals.values()), None)
        label = None
        if waiting is not None and waiting.agent is not None:
            label = self.renderer.label(waiting.agent)
        self._view.set_waiting(None if waiting is None else waiting.tool, label)
        if waiting is not None:
            whose = "A tool call" if label is None else f"A tool call of {label}"
            self._view.set_status(f"{whose} waits for approval: answer y, a or n [why] below")
        elif self._watching is not None and self._watching in self._summaries:
            self._show_status(self._watching)

    async def _answer(self, session_id: str, text: str) -> bool:
        """Answer the oldest call waiting; False when the text is no answer."""
        word, _, why = text.strip().partition(" ")
        decision = ANSWERS.get(word.lower())
        if decision is None:
            self._view.inform("Answer y, a or n (n can take a reason: n use uv instead)")
            return False
        agent, call_id = next(iter(self._approvals))
        command = ToolApproveCommand(
            session_id=session_id,
            agent=agent,
            call_id=call_id,
            decision=decision,
            reason=denied(why) if decision == "deny" else None,
        )
        result = await self._ask(ToolApproveCommand.METHOD, command, ToolApproveResult)
        if result is not None and not result.accepted:
            self._view.inform("Already answered elsewhere, or no longer waiting.")
        return result is not None

    def _on_overview(self, params: EventParams) -> None:
        match params.event:
            case SessionCreatedEvent(summary=summary):
                self._add(summary)
                if not self._watched_any:
                    self.spawn(self._watch_first(summary.session_id))
            case SessionUpdatedEvent(summary=summary):
                self._add(summary)
            case SessionClosedEvent():
                self._remove(params.session_id)
            case _:
                pass

    async def _watch_connection(self) -> None:
        assert self._client is not None
        why = await self._client.wait_closed()
        if not self.quitting:
            self._view.fail(f"lost the connection to hare-core: it {why}")

    # ---- helpers ----

    async def _resume(self, session_id: str) -> bool:
        """Go on with a closed session from its file (session-resume.md 7), and watch it."""
        if session_id in self._summaries:  # open: nothing to resume
            self._view.inform(f"{session_id} is open: watching it")
            await self.watch(session_id)
            return True
        command = SessionResumeCommand(session_id=session_id or None)
        return await self._create(command, refused="cannot resume: ") is not None

    async def _create(
        self,
        command: SessionCreateCommand | SessionResumeCommand | None = None,
        *,
        refused: str = "hare-core refused the session: ",
    ) -> str | None:
        """Ask hare-core for a new (or resumed) session and watch it; None if it refused.

        Either way it is this TUI's, closed when it quits, like one /new started.
        """
        command = command or self._new_session
        cloning = isinstance(command, SessionCreateCommand) and command.repo is not None
        self._creating += 1
        self._created.clear()
        try:
            created = await self._ask(
                command.METHOD,
                command,
                SessionCreatedResult,
                refused=refused,
                timeout=self._create_timeout if cloning else None,
            )
            if created is not None:
                self._mine.add(created.session_id)
        finally:
            self._creating -= 1
            if self._creating == 0:
                self._created.set()
        if created is None or self.quitting:
            return None
        await self.watch(created.session_id)
        return created.session_id

    async def _watch_first(self, session_id: str) -> None:
        if not self._watched_any:  # still: another watch may have come first
            await self.watch(session_id)

    async def _close(self, session_id: str) -> None:
        command = SessionCloseCommand(session_id=session_id)
        with contextlib.suppress(ClientError):
            await self._call(SessionCloseCommand.METHOD, command, EmptyResult)

    async def _call[R: BaseModel](
        self,
        method: str,
        params: BaseModel,
        result: type[R],
        timeout: float | None = None,
        *,
        patient: bool = False,
    ) -> R:
        """patient: wait for the reply as long as the connection lasts."""
        if self._client is None:
            raise AgentUnavailable(f"{method}: not connected")
        limit = None if patient else timeout or self._timeout
        return await self._client.call(method, params, result, limit)

    async def _ask[R: BaseModel](
        self,
        method: str,
        params: BaseModel,
        result: type[R],
        *,
        refused: str = "",
        timeout: float | None = None,
        patient: bool = False,
    ) -> R | None:
        """_call, but a failure is shown as a notification and returns None.

        `refused` goes before hare-core's reason when it answers with an error. A lost
        connection is not shown here: _watch_connection says so.
        """
        try:
            return await self._call(method, params, result, timeout, patient=patient)
        except AgentUnavailable:
            pass
        except RpcCallError as exc:
            self._view.inform(f"{refused}{_reason(exc)}", error=True)
        except ClientError as exc:  # a timeout, or a message too long to send
            self._view.inform(str(exc), error=True)
        return None

    def _where(self) -> str:
        """Where a new session works: the path, or the repo hare-core will clone."""
        repo = self._new_session.repo
        if repo is None:
            return str(self._new_session.workspace)
        return f"a clone of {repo.url}" + (f" at {repo.ref}" if repo.ref else "")

    def _add(self, summary: SessionSummary) -> None:
        self._summaries[summary.session_id] = summary
        self._numbers.setdefault(summary.session_id, len(self._numbers) + 1)
        self._view.session_changed(summary)

    def _remove(self, session_id: str) -> None:
        if self._summaries.pop(session_id, None) is None:
            return
        self._mine.discard(session_id)
        self._shown.pop(session_id, None)
        if session_id == self._watching:
            self._watching = None
            self._approvals.clear()
            self._show_waiting()
            self._view.show_line("(session closed)")
            self._view.set_status("No session chosen: Enter starts a new one")
        self._view.session_removed(session_id)

    def _show_status(self, session_id: str) -> None:
        summary = self._summaries[session_id]
        self._view.set_status(f"{session_id} · {summary.llm_name} · {summary.workspace}")


def _reason(exc: RpcCallError) -> str:
    """hare-core's reason for an error: its message, and the detail in data if any."""
    error = exc.error
    if isinstance(error.data, dict) and isinstance(detail := error.data.get("error"), str):
        return f"{error.message}: {detail}"
    return error.message

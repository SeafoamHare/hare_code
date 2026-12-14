"""`hare tui`: watch every session in hare-core and chat in any of them.

    ┌ hare ─ hare-core 127.0.0.1:7437 ───────────────────────────────┐
    │ session     state    turns  last      tokens  llm       ...    │  the overview
    │ s-1a2b3c4d  running  3      finished  -       fake LLM  ...    │  (core.subscribe)
    │ s-5e6f7a8b  idle     1      cancelled -       fake LLM  ...    │
    ├────────────────────────────────────────────────────────────────┤
    │ > How long is README.md?                                       │  the chosen session
    │   -> read_file path=README.md                                  │  (session.subscribe,
    │ ...                                                            │   since_seq=0)
    │ s-1a2b3c4d · fake LLM · /work                                  │  status
    │ > _                                                            │  Enter: turn.start
    └ ^n New session  esc Stop turn  ^w Close session  ^q Quit ──────┘

One connection does it all (docs/design/s2-protocol.md, diagram D): the overview stream
keeps the table current, and the one session being watched sends its events, which the
same TerminalRenderer as `hare chat` writes into the transcript. Choosing another row
unsubscribes the old session and subscribes the new one with since_seq=0, so its
transcript is replayed from hare-core's buffer before the live events follow.

Enter with no session chosen creates one (with the `hare tui` flags), as Ctrl+N does.

When the watched session waits for approval of a command or a file write
(approval.requested; its row says `waiting`), the prompt box answers it instead of
starting a turn: `y` allows it once, `a` for the rest of the session (the same command, or
writes to the same file), `n` (or `n why not`) denies it, and tool.approve sends
the answer. Any client may answer, so one from elsewhere also ends the wait here.
Sessions are shared: the table shows every client's, and any of them can be watched or
driven. However the TUI ends (Ctrl+Q, the terminal closed, `kill`, an error in it), it
closes only the sessions it created.

What is typed goes to the session being watched, so only the user changes which one that
is. The one exception is an empty table at the start: the first session to appear is
shown. When the watched session closes, none is chosen until the user picks one. Table
changes made here therefore never post RowHighlighted (_quietly): only the user's do.

Everything runs on Textual's event loop, RpcClient's reader included, so the event
handler updates widgets directly.
"""

import asyncio
import contextlib
import io
import signal
from collections.abc import Iterator
from typing import ClassVar

from pydantic import BaseModel
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.driver import Driver
from textual.widgets import DataTable, Footer, Header, Input, Log, Static

from hare_code.agent.approval import denied
from hare_code.cli.render import TerminalRenderer
from hare_code.cli.signals import end_signals, exit_code
from hare_code.protocol.commands import (
    CoreSubscribeCommand,
    CoreSubscribedResult,
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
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
    EventParams,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
)
from hare_code.rpc_client import AgentUnavailable, ClientError, RpcCallError, RpcClient
from hare_code.tui.driver import outliving_the_terminal
from hare_code.tui.table import COLUMNS, row

OVERVIEW_EVENTS = (SessionCreatedEvent, SessionUpdatedEvent, SessionClosedEvent)
TURN_ENDS = (TurnFinishedEvent, TurnFailedEvent, TurnCancelledEvent)
SESSION_ACTIONS = frozenset({"new_session", "cancel_turn", "close_session"})
PROMPT_PLACEHOLDER = "Ask the agent; Enter sends it"
APPROVAL_PLACEHOLDER = "Allow the request above? y: once  a: for this session  n [why]: no"
ANSWERS: dict[str, Decision] = {"y": "allow", "a": "allow_session", "n": "deny"}


def _cells(summary: SessionSummary) -> tuple[Text, ...]:
    """Text, not str: DataTable would read [brackets] in a str as markup."""
    return tuple(Text(value) for value in row(summary))


class _LogStream(io.StringIO):
    """What TerminalRenderer writes to: every write goes to the transcript widget."""

    def __init__(self, log: Log) -> None:
        super().__init__()
        self._log = log

    def write(self, text: str) -> int:
        self._log.write(text)
        return len(text)


class HareTui(App[None]):
    TITLE = "hare"
    CSS = """
    #sessions { height: auto; max-height: 12; }
    #transcript { height: 1fr; border-top: solid $primary; }
    #status { height: 1; color: $text-muted; padding: 0 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+n", "new_session", "New session", priority=True),
        Binding("escape", "cancel_turn", "Stop turn", priority=True),
        Binding("ctrl+w", "close_session", "Close session", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(
        self, host: str, port: int, new_session: SessionCreateCommand, *, timeout: float = 5.0
    ) -> None:
        """new_session: what Ctrl+N (or Enter with no session chosen) asks hare-core for."""
        super().__init__()
        self._host = host
        self._port = port
        self._new_session = new_session
        self._timeout = timeout
        self._client: RpcClient | None = None
        self._summaries: dict[str, SessionSummary] = {}
        self._watching: str | None = None
        self._shown_seq = 0  # the last event of the watched session in the transcript
        # The watched session's tool calls that wait for approval, oldest first.
        self._approvals: dict[str, ApprovalRequestedEvent] = {}
        self._watched_any = False
        # Overview events that arrive before the snapshot is in the table; then None.
        self._early: list[EventParams] | None = []
        self._switching = asyncio.Lock()  # one switch of the watched session at a time
        self._mine: set[str] = set()  # sessions this TUI created, closed when it ends
        self._quitting = False  # from here on nothing that happens is news to the user
        self._renderer: TerminalRenderer | None = None
        self.failure: str | None = None
        """Why the TUI ended with exit code 1, for the CLI to print; None otherwise."""

    def get_driver_class(self) -> type[Driver]:
        return outliving_the_terminal(super().get_driver_class())

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True)
        yield Log(id="transcript")
        yield Static("", id="status", markup=False)  # paths may hold [brackets]
        yield Input(placeholder=PROMPT_PLACEHOLDER, id="prompt")
        yield Footer()

    async def on_mount(self) -> None:
        self._exit_on_signals()
        self.sub_title = f"hare-core {self._host}:{self._port}"
        table = self._table()
        for column in COLUMNS:
            table.add_column(column, key=column)
        self._renderer = TerminalRenderer(_LogStream(self._transcript()), show_user_text=True)
        self.query_one("#prompt", Input).focus()
        try:
            self._client = await RpcClient.connect(
                self._host, self._port, self._timeout, on_event=self._on_event
            )
            snapshot = await self._call(
                CoreSubscribeCommand.METHOD, CoreSubscribeCommand(), CoreSubscribedResult
            )
        except AgentUnavailable as exc:
            self._fail(f"{exc}; start it with: uv run hare-core")
            return
        except ClientError as exc:
            self._fail(str(exc))
            return
        self.run_worker(self._watch_connection(), name="connection")
        for summary in snapshot.sessions:
            self._add_row(summary)
        # The reader may have delivered newer events before this coroutine got the reply.
        early, self._early = self._early or [], None
        for params in early:
            if params.seq > snapshot.last_seq:
                self._on_overview(params)
        if self._summaries:
            await self._watch(next(iter(self._summaries)))
        else:
            self._status(f"No session yet: Enter starts one in {self._new_session.workspace}")

    async def on_unmount(self) -> None:
        # Here, not in action_quit: every way out comes through, also a signal and an error
        # inside Textual. Whatever was creating a session has finished, so _mine is whole.
        self._quitting = True
        if self._client is None:
            return
        # All at once: with a hare-core that does not answer, one timeout for them all.
        await asyncio.gather(*(self._close(session_id) for session_id in self._mine))
        await self._client.close()

    # ---- what the user does ----

    async def on_input_submitted(self, message: Input.Submitted) -> None:
        text = message.value
        if not text.strip():
            return
        if self._watching is not None and self._approvals:
            if await self._answer(self._watching, text):
                message.input.value = ""
            return
        session_id = self._watching or await self._create()
        if session_id is None:
            return
        command = TurnStartCommand(session_id=session_id, text=text)
        started = await self._ask(TurnStartCommand.METHOD, command, TurnStartResult)
        # A refused prompt stays in the box, to send again.
        if started is not None and message.input.value == text:
            message.input.value = ""

    async def on_data_table_row_highlighted(self, message: DataTable.RowHighlighted) -> None:
        if message.row_key.value is not None:
            await self._watch(message.row_key.value)

    async def on_data_table_row_selected(self, message: DataTable.RowSelected) -> None:
        # Enter or a click on the row the cursor is already on: after a close, or a
        # subscribe that failed, no highlight would come for it.
        if message.row_key.value is not None:
            await self._watch(message.row_key.value)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # Priority bindings run before those of a screen on top (the command palette),
        # which has its own Esc and Ctrl+W.
        if action in SESSION_ACTIONS and len(self.screen_stack) > 1:
            return False
        return super().check_action(action, parameters)

    async def action_new_session(self) -> None:
        await self._create()

    async def action_cancel_turn(self) -> None:
        if self._watching is None:
            return
        command = TurnCancelCommand(session_id=self._watching)
        result = await self._ask(TurnCancelCommand.METHOD, command, TurnCancelResult)
        if result is not None and not result.cancelled:
            self.notify("No turn is running in this session.")

    async def action_close_session(self) -> None:
        if self._watching is None:
            return
        command = SessionCloseCommand(session_id=self._watching)
        await self._ask(SessionCloseCommand.METHOD, command, EmptyResult)
        # session.closed takes the row away.

    async def action_quit(self) -> None:
        self._quit(0)

    # ---- what hare-core sends ----

    def _on_event(self, params: EventParams) -> None:
        if self._quitting:
            return  # the widgets may be gone
        if isinstance(params.event, OVERVIEW_EVENTS):
            if self._early is not None:
                self._early.append(params)
            else:
                self._on_overview(params)
            return
        # A session no longer watched may still send its last events, and subscribing again
        # after a timeout may replay what is already shown: skip both.
        fresh = params.session_id == self._watching and params.seq > self._shown_seq
        if fresh and self._renderer is not None:
            self._shown_seq = params.seq
            self._renderer(params.event)
            self._track_approval(params.event)

    def _track_approval(self, event: object) -> None:
        before = bool(self._approvals)
        match event:
            case ApprovalRequestedEvent(call_id=call_id):
                self._approvals[call_id] = event
            case ApprovalResolvedEvent(call_id=call_id):
                self._approvals.pop(call_id, None)
            case _ if isinstance(event, TURN_ENDS):
                self._approvals.clear()  # cancelled while waiting: no answer comes
            case _:
                return
        if bool(self._approvals) != before:
            self._show_prompt()

    def _show_prompt(self) -> None:
        waiting = bool(self._approvals)
        prompt = self.query_one("#prompt", Input)
        prompt.placeholder = APPROVAL_PLACEHOLDER if waiting else PROMPT_PLACEHOLDER
        if waiting:
            self._status("A tool call waits for approval: y, a or n [why] in the box below")
        elif self._watching is not None and self._watching in self._summaries:
            self._show_status(self._watching)

    async def _answer(self, session_id: str, text: str) -> bool:
        """Answer the oldest command waiting; False when the text is no answer."""
        word, _, why = text.strip().partition(" ")
        decision = ANSWERS.get(word.lower())
        if decision is None:
            self.notify("Answer y, a or n (n can take a reason: n use uv instead)")
            return False
        call_id = next(iter(self._approvals))
        command = ToolApproveCommand(
            session_id=session_id,
            call_id=call_id,
            decision=decision,
            reason=denied(why) if decision == "deny" else None,
        )
        result = await self._ask(ToolApproveCommand.METHOD, command, ToolApproveResult)
        if result is not None and not result.accepted:
            self.notify("Already answered elsewhere, or no longer waiting.")
        return result is not None

    def _on_overview(self, params: EventParams) -> None:
        match params.event:
            case SessionCreatedEvent(summary=summary):
                self._add_row(summary)
                if not self._watched_any:
                    self.run_worker(self._watch_first(summary.session_id))
            case SessionUpdatedEvent(summary=summary):
                self._update_row(summary)
            case SessionClosedEvent():
                self._remove_row(params.session_id)
            case _:
                pass

    async def _watch_connection(self) -> None:
        assert self._client is not None
        why = await self._client.wait_closed()
        if not self._quitting:
            self._fail(f"lost the connection to hare-core: it {why}")

    # ---- the end ----

    def _exit_on_signals(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in end_signals():
            # Not on Windows; there `kill` ends the TUI at once.
            with contextlib.suppress(NotImplementedError):
                # Kept until the loop closes: a repeated signal must not stop on_unmount.
                loop.add_signal_handler(sig, self._on_end_signal, sig)

    def _on_end_signal(self, sig: signal.Signals) -> None:
        if not self._quitting:
            self._quit(exit_code(sig))

    def _quit(self, return_code: int) -> None:
        """End the TUI; on_unmount closes its sessions."""
        self._quitting = True
        self.exit(return_code=return_code)

    async def _close(self, session_id: str) -> None:
        command = SessionCloseCommand(session_id=session_id)
        with contextlib.suppress(ClientError):
            await self._call(SessionCloseCommand.METHOD, command, EmptyResult)

    # ---- helpers ----

    async def _create(self) -> str | None:
        """Ask hare-core for a new session and watch it; None if it refused."""
        created = await self._ask(
            SessionCreateCommand.METHOD,
            self._new_session,
            SessionCreatedResult,
            refused="hare-core refused the session: ",
        )
        if created is None:
            return None
        self._mine.add(created.session_id)
        await self._watch(created.session_id)
        return created.session_id

    async def _watch_first(self, session_id: str) -> None:
        if not self._watched_any:  # still: another watch may have come first
            await self._watch(session_id)

    async def _watch(self, session_id: str) -> None:
        """Show this session's transcript: stop the old subscription, replay the new one."""
        async with self._switching:
            if session_id == self._watching or session_id not in self._summaries:
                return
            previous, self._watching = self._watching, session_id
            self._watched_any = True
            self._shown_seq = 0
            self._approvals.clear()  # the replay brings back any still waiting
            self._show_prompt()
            self._transcript().clear()
            self._show_status(session_id)
            self._select_row(session_id)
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
                    self._status(f"Could not watch {session_id}: choose it again to retry")
            elif result.replay_from is not None and result.replay_from > 1:
                self._transcript().write_line(
                    f"(from event {result.replay_from}: earlier ones left hare-core's "
                    "buffer; the session file has them)"
                )

    async def _call[R: BaseModel](self, method: str, params: BaseModel, result: type[R]) -> R:
        if self._client is None:
            raise AgentUnavailable(f"{method}: not connected")
        return await self._client.call(method, params, result, self._timeout)

    async def _ask[R: BaseModel](
        self, method: str, params: BaseModel, result: type[R], *, refused: str = ""
    ) -> R | None:
        """_call, but a failure is shown as a notification and returns None.

        `refused` goes before hare-core's reason when it answers with an error. A lost
        connection is not shown here: _watch_connection says so.
        """
        try:
            return await self._call(method, params, result)
        except AgentUnavailable:
            pass
        except RpcCallError as exc:
            self._warn(f"{refused}{exc.error.message}")
        except ClientError as exc:  # a timeout, or a message too long to send
            self._warn(str(exc))
        return None

    def _warn(self, message: str) -> None:
        self.notify(message, severity="error", markup=False)

    def _add_row(self, summary: SessionSummary) -> None:
        if summary.session_id in self._summaries:
            self._update_row(summary)
            return
        self._summaries[summary.session_id] = summary
        with self._quietly() as table:
            table.add_row(*_cells(summary), key=summary.session_id)

    def _update_row(self, summary: SessionSummary) -> None:
        if summary.session_id not in self._summaries:
            self._add_row(summary)
            return
        self._summaries[summary.session_id] = summary
        table = self._table()
        for column, value in zip(COLUMNS, _cells(summary), strict=True):
            # Without update_width a longer value is cut: "in 3072 out 224" showed "in 307".
            table.update_cell(summary.session_id, column, value, update_width=True)

    def _remove_row(self, session_id: str) -> None:
        if self._summaries.pop(session_id, None) is None:
            return
        self._mine.discard(session_id)
        if session_id == self._watching:
            self._watching = None
            self._approvals.clear()
            self._show_prompt()
            self._transcript().write_line("(session closed)")
            self._status("No session chosen: Enter starts a new one")
        with self._quietly() as table:
            table.remove_row(session_id)
        if self._watching is not None:
            self._select_row(self._watching)  # the rows below the removed one moved up

    def _select_row(self, session_id: str) -> None:
        with self._quietly() as table:
            index = table.get_row_index(session_id)
            if table.cursor_row != index:
                table.move_cursor(row=index)

    @contextlib.contextmanager
    def _quietly(self) -> Iterator[DataTable[Text]]:
        """The table, to change without the cursor's move counting as the user's choice."""
        table = self._table()
        with table.prevent(DataTable.RowHighlighted):
            yield table

    def _show_status(self, session_id: str) -> None:
        summary = self._summaries[session_id]
        self._status(f"{session_id} · {summary.llm_name} · {summary.workspace}")

    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def _fail(self, message: str) -> None:
        self.failure = f"hare: {message}"
        self.exit(return_code=1)

    def _table(self) -> DataTable[Text]:
        return self.query_one("#sessions", DataTable)

    def _transcript(self) -> Log:
        return self.query_one("#transcript", Log)

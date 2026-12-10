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
Sessions are shared: the table shows every client's, and any of them can be watched or
driven. Quitting closes only the sessions this TUI created.

Everything runs on Textual's event loop, RpcClient's reader included, so the event
handler updates widgets directly.
"""

import asyncio
import contextlib
import io
from collections.abc import Iterator
from typing import ClassVar

from pydantic import BaseModel
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.widgets import DataTable, Footer, Header, Input, Log, Static

from hare_code.cli.render import TerminalRenderer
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
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.common import SessionSummary
from hare_code.protocol.events import (
    EventParams,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
)
from hare_code.rpc_client import AgentUnavailable, ClientError, RpcCallError, RpcClient
from hare_code.tui.table import COLUMNS, row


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
        self._switching = asyncio.Lock()  # one switch of the watched session at a time
        self._mine: set[str] = set()  # sessions this TUI created, closed when it quits
        self._quitting = False
        self._renderer: TerminalRenderer | None = None
        self.failure: str | None = None
        """Why the TUI ended with exit code 1, for the CLI to print; None otherwise."""

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True)
        yield Log(id="transcript")
        yield Static("", id="status")
        yield Input(placeholder="Ask the agent; Enter sends it", id="prompt")
        yield Footer()

    async def on_mount(self) -> None:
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
        if snapshot.sessions:
            await self._watch(snapshot.sessions[0].session_id)
        else:
            self._status(f"No session yet: Enter starts one in {self._new_session.workspace}")

    async def on_unmount(self) -> None:
        if self._client is not None:
            await self._client.close()

    # ---- what the user does ----

    async def on_input_submitted(self, message: Input.Submitted) -> None:
        text = message.value
        if not text.strip():
            return
        message.input.value = ""
        session_id = self._watching or await self._create()
        if session_id is None:
            return
        command = TurnStartCommand(session_id=session_id, text=text)
        with self._reported():
            await self._call(TurnStartCommand.METHOD, command, TurnStartResult)

    async def on_data_table_row_highlighted(self, message: DataTable.RowHighlighted) -> None:
        if message.row_key.value is not None:
            await self._watch(message.row_key.value)

    async def action_new_session(self) -> None:
        await self._create()

    async def action_cancel_turn(self) -> None:
        if self._watching is None:
            return
        command = TurnCancelCommand(session_id=self._watching)
        with self._reported():
            result = await self._call(TurnCancelCommand.METHOD, command, TurnCancelResult)
            if not result.cancelled:
                self.notify("No turn is running in this session.")

    async def action_close_session(self) -> None:
        if self._watching is None:
            return
        command = SessionCloseCommand(session_id=self._watching)
        with self._reported():
            await self._call(SessionCloseCommand.METHOD, command, EmptyResult)
        # session.closed takes the row away.

    async def action_quit(self) -> None:
        self._quitting = True
        for session_id in sorted(self._mine):
            with contextlib.suppress(ClientError):
                command = SessionCloseCommand(session_id=session_id)
                await self._call(SessionCloseCommand.METHOD, command, EmptyResult)
        self.exit(return_code=0)

    # ---- what hare-core sends ----

    def _on_event(self, params: EventParams) -> None:
        match params.event:
            case SessionCreatedEvent(summary=summary):
                self._add_row(summary)
                if self._watching is None:
                    self.run_worker(self._watch(summary.session_id))
            case SessionUpdatedEvent(summary=summary):
                self._update_row(summary)
            case SessionClosedEvent():
                self._remove_row(params.session_id)
            case event if params.session_id == self._watching and self._renderer is not None:
                self._renderer(event)
            case _:
                pass  # a session no longer watched; its last events may still arrive

    async def _watch_connection(self) -> None:
        assert self._client is not None
        why = await self._client.wait_closed()
        if not self._quitting:
            self._fail(f"lost the connection to hare-core: it {why}")

    # ---- helpers ----

    async def _create(self) -> str | None:
        """Ask hare-core for a new session and watch it; None if it refused."""
        try:
            created = await self._call(
                SessionCreateCommand.METHOD, self._new_session, SessionCreatedResult
            )
        except RpcCallError as exc:
            self.notify(f"hare-core refused the session: {exc.error.message}", severity="error")
            return None
        except ClientError:
            return None  # the connection is gone: _watch_connection says so
        self._mine.add(created.session_id)
        await self._watch(created.session_id)
        return created.session_id

    async def _watch(self, session_id: str) -> None:
        """Show this session's transcript: stop the old subscription, replay the new one."""
        async with self._switching:
            if session_id == self._watching or session_id not in self._summaries:
                return
            previous, self._watching = self._watching, session_id
            self._transcript().clear()
            self._show_status(session_id)
            self._select_row(session_id)
            with self._reported():
                if previous is not None and previous in self._summaries:
                    unsubscribe = SessionUnsubscribeCommand(session_id=previous)
                    await self._call(SessionUnsubscribeCommand.METHOD, unsubscribe, EmptyResult)
                # Its replayed events arrive before this reply, and _on_event already
                # shows them: _watching was set above.
                subscribe = SessionSubscribeCommand(session_id=session_id, since_seq=0)
                result = await self._call(
                    SessionSubscribeCommand.METHOD, subscribe, SubscribedResult
                )
                if result.replay_from is not None and result.replay_from > 1:
                    self._transcript().write_line(
                        f"(from event {result.replay_from}: earlier ones left hare-core's "
                        "buffer; the session file has them)"
                    )

    async def _call[R: BaseModel](self, method: str, params: BaseModel, result: type[R]) -> R:
        if self._client is None:
            raise AgentUnavailable(f"{method}: not connected")
        return await self._client.call(method, params, result, self._timeout)

    @contextlib.contextmanager
    def _reported(self) -> Iterator[None]:
        """Show hare-core's refusal (an RpcCallError) as a notification and go on.

        Any other ClientError means the connection is gone; _watch_connection says so.
        """
        try:
            yield
        except RpcCallError as exc:
            self.notify(exc.error.message, severity="error")
        except ClientError:
            pass

    def _add_row(self, summary: SessionSummary) -> None:
        if summary.session_id in self._summaries:
            self._update_row(summary)
            return
        self._summaries[summary.session_id] = summary
        self._table().add_row(*row(summary), key=summary.session_id)

    def _update_row(self, summary: SessionSummary) -> None:
        if summary.session_id not in self._summaries:
            self._add_row(summary)
            return
        self._summaries[summary.session_id] = summary
        table = self._table()
        for column, value in zip(COLUMNS, row(summary), strict=True):
            table.update_cell(summary.session_id, column, value)

    def _remove_row(self, session_id: str) -> None:
        if self._summaries.pop(session_id, None) is None:
            return
        self._mine.discard(session_id)
        if session_id == self._watching:
            self._watching = None
            self._transcript().write_line("(session closed)")
            self._status("No session chosen: Enter starts a new one")
        self._table().remove_row(session_id)

    def _select_row(self, session_id: str) -> None:
        table = self._table()
        index = table.get_row_index(session_id)
        if table.cursor_row != index:
            table.move_cursor(row=index)

    def _show_status(self, session_id: str) -> None:
        summary = self._summaries[session_id]
        self._status(f"{session_id} · {summary.llm_name} · {summary.workspace}")

    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def _fail(self, message: str) -> None:
        self.failure = f"hare: {message}"
        self.exit(return_code=1)

    def _table(self) -> DataTable[str]:
        return self.query_one("#sessions", DataTable)

    def _transcript(self) -> Log:
        return self.query_one("#transcript", Log)

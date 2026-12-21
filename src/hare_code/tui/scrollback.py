"""`hare tui` in the terminal's own scrollback: a View of TuiController on prompt_toolkit.

    hare tui: hare-core 127.0.0.1:7437. /help lists the commands, Ctrl+D quits.
    ── s-1a2b3c4d · fake LLM · /work ──                ← the terminal's scrollback:
    > How long is README.md?                              printed once, never redrawn
      -> read_file path=README.md
      ok read_file  1ms
    (fake LLM) README.md: 120 lines
    > _                                                ← redrawn: the line typed in,
    s-1a2b3c4d · fake LLM · /work │ 1 session: 1 idle     the status, the keys
    esc stop turn  ^d quit  /sessions  /watch N  /new  /close  /help

docs/design/tui-scrollback.md has the why. Every line of the transcript goes through
StdoutProxy, which prints it above the three bottom lines and draws them again, so what is
being typed is never disturbed. Control characters in those lines (a command's output may
hold any) are made visible first: they must not drive the terminal (cli.render.visible(),
which TerminalRenderer already applies; the lines the TUI adds itself need it too).

Keys: Enter sends; Esc, or Ctrl+C while the watched session runs a turn, stops it; Ctrl+C
otherwise clears the line; Ctrl+D on an empty line quits; Tab completes commands and
`/watch`'s sessions, listing them above when there are several. Every other key is
prompt_toolkit's readline-like editing (Ctrl+W deletes a word, Ctrl+N/P and the arrows go
through the history).

Exit codes: 0 on Ctrl+D or /quit; 1 when hare-core cannot be
reached or goes away (TuiController.fail); 129 when the terminal is closed, 143 on `kill`.
However it ends, the sessions it created are closed (TuiController.aclose).
"""

import asyncio
import contextlib
import signal
import sys
from collections.abc import Coroutine, Iterable, Iterator
from typing import IO, Any, Protocol, TextIO

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.bindings.completion import display_completions_like_readline
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.patch_stdout import StdoutProxy
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from hare_code.cli.approval_prompt import prompt_for
from hare_code.cli.render import visible
from hare_code.cli.signals import end_signals, exit_code
from hare_code.protocol.commands import SessionCreateCommand
from hare_code.protocol.common import SessionSummary
from hare_code.protocol.transport import WsEndpoint
from hare_code.tui.controller import COMMANDS, TuiController

PROMPT_TEXT = "> "
KEYS = "esc stop turn  ^d quit  /sessions  /watch N  /new  /close  /help"
ESCAPE_WAIT_S = 0.05  # how long Esc waits to be sure it is not the start of Alt+key
WRITE_DELAY_S = 0.02  # StdoutProxy gathers what is printed this long before drawing it
STATES = ("running", "waiting", "idle")
STYLE = Style.from_dict({"status": "reverse", "keys": "#888888"})


def counts(summaries: Iterable[SessionSummary]) -> str:
    """`3 sessions: 1 running, 1 waiting, 1 idle`; states with none are left out."""
    states = [summary.state for summary in summaries]
    if not states:
        return "no sessions"
    each = ", ".join(f"{states.count(s)} {s}" for s in STATES if s in states)
    return f"{len(states)} session{'s' if len(states) > 1 else ''}: {each}"


class _Writer(Protocol):
    def write(self, text: str, /) -> int: ...

    def flush(self) -> None: ...


class _Terminal:
    """The real stdout, for prompt_toolkit: once a write fails (the terminal is gone), all
    writes do nothing, so that the TUI can still end and close its sessions."""

    def __init__(self, file: TextIO) -> None:
        self._file = file
        self._gone = False
        self.encoding = file.encoding
        self.errors = file.errors

    def write(self, text: str) -> int:
        if not self._gone:
            try:
                self._file.write(text)
            except OSError:
                self._gone = True
        return len(text)

    def flush(self) -> None:
        if not self._gone:
            try:
                self._file.flush()
            except OSError:
                self._gone = True

    def fileno(self) -> int:
        return self._file.fileno()

    def isatty(self) -> bool:
        return not self._gone and self._file.isatty()


class _Sessions(Completer):
    """Tab after `/`: the commands; after `/watch `: the sessions, by number or id."""

    def __init__(self, controller: TuiController) -> None:
        self._controller = controller

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            for name in COMMANDS:
                if name.startswith(text):
                    yield Completion(name, -len(text))
            return
        if not text.startswith("/watch "):
            return
        word = text.removeprefix("/watch ").strip()
        for number, summary in self._controller.numbered():
            choice = summary.session_id if word and not word.isdigit() else str(number)
            if choice.startswith(word):
                shown = f"{number} {summary.session_id} {summary.state}"
                yield Completion(choice, -len(word), display=shown)


class ScrollbackTui:
    def __init__(
        self,
        host: str,
        port: int,
        new_session: SessionCreateCommand,
        *,
        timeout: float = 5.0,
        out: IO[str] | None = None,
        input: Input | None = None,
        output: Output | None = None,
        ws: WsEndpoint | None = None,
        create_timeout: float | None = None,
    ) -> None:
        """out: where the scrollback goes (StdoutProxy on the terminal by default);
        input and output: prompt_toolkit's (the terminal by default). Tests give all three.
        ws: connect over WebSocket to it instead of TCP to host:port.
        create_timeout: how long creating a session with a repo may take (TuiController).
        """
        self._agent = ws.url if ws is not None else f"{host}:{port}"
        self._out: _Writer | None = out
        self._input = input
        self._output = output or Vt100_Output.from_pty(_Terminal(sys.stdout))  # type: ignore[arg-type]
        self._controller = TuiController(
            self,
            host,
            port,
            new_session,
            timeout=timeout,
            ws=ws,
            create_timeout=create_timeout,
        )
        self._status = ""
        self._waiting: str | None = None
        self._waiting_label: str | None = None  # the subagent that asks, if one does
        self._sending = False  # a line is on its way: Enter waits for it
        self._ending: int | None = None  # the exit code asked for before the app ran
        self._closed = False
        self._app = self._application()
        self.return_code: int | None = None
        self.failure: str | None = None
        """Why the TUI ended with exit code 1, for the CLI to print; None otherwise."""

    # ---- running ----

    def run(self) -> None:
        """Run on the terminal until the TUI ends; then return_code says how."""
        asyncio.run(self.run_async(signals=True))

    async def run_async(self, *, signals: bool = False) -> int:
        """signals: end on SIGHUP and SIGTERM too, with their exit codes."""
        if signals:
            self._exit_on_signals()
        with create_app_session(input=self._input, output=self._output):
            proxy = None if self._out is not None else StdoutProxy(WRITE_DELAY_S)
            if proxy is not None:
                self._out = proxy
            try:
                self.show_line(
                    f"hare tui: hare-core {self._agent}. /help lists the commands, Ctrl+D quits."
                )
                try:
                    self.return_code = await self._app.run_async(pre_run=self._pre_run)
                except EOFError:  # the terminal is gone: as if SIGHUP had come first
                    self.return_code = exit_code(signal.SIGHUP)
            finally:
                self._controller.quitting = True
                await self._controller.aclose()
                self._closed = True
                if proxy is not None:
                    proxy.close()
        return self.return_code

    def _pre_run(self) -> None:
        if self._ending is not None:
            self._app.exit(result=self._ending)
            return
        self._app.create_background_task(self._controller.start())

    def _end(self, return_code: int) -> None:
        """End the TUI; run_async closes its sessions."""
        self._controller.quitting = True
        if self._app.is_running and self._app.future is not None and not self._app.future.done():
            self._app.exit(result=return_code)
        elif self._ending is None:
            self._ending = return_code

    def _exit_on_signals(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in end_signals():
            # Not on Windows; there `kill` ends the TUI at once.
            with contextlib.suppress(NotImplementedError):
                # Kept until the loop closes: a repeated signal must not stop aclose().
                loop.add_signal_handler(sig, self._on_end_signal, sig)

    def _on_end_signal(self, sig: signal.Signals) -> None:
        if not self._controller.quitting:
            self._end(exit_code(sig))

    # ---- the screen ----

    def _application(self) -> Application[int]:
        self._prompt = TextArea(
            multiline=False,
            prompt=self._prompt_text,
            accept_handler=self._accept,
            completer=_Sessions(self._controller),
            complete_while_typing=False,
            style="class:prompt",
        )
        status = Window(FormattedTextControl(self._status_text), height=1, style="class:status")
        keys = Window(FormattedTextControl(KEYS), height=1, style="class:keys")
        app: Application[int] = Application(
            layout=Layout(HSplit([self._prompt, status, keys]), focused_element=self._prompt),
            key_bindings=self._keys(),
            style=STYLE,
            full_screen=False,
            erase_when_done=True,
            input=self._input,
            output=self._output,
        )
        app.ttimeoutlen = ESCAPE_WAIT_S
        return app

    def _keys(self) -> KeyBindings:
        keys = KeyBindings()
        empty = Condition(lambda: not self._prompt.text)

        @keys.add("escape")
        def _(event: KeyPressEvent) -> None:
            self._spawn(self._controller.cancel_turn())

        @keys.add("c-c")
        def _(event: KeyPressEvent) -> None:
            if self._turn_running():
                self._spawn(self._controller.cancel_turn())
            else:
                self._prompt.buffer.reset()

        @keys.add("c-d", filter=empty)
        def _(event: KeyPressEvent) -> None:
            self._end(0)

        keys.add("tab")(display_completions_like_readline)
        return keys

    def _prompt_text(self) -> str:
        if self._waiting is None:
            return PROMPT_TEXT
        return prompt_for(self._waiting, self._waiting_label).lstrip()

    def _status_text(self) -> str:
        return f" {self._status} │ {counts(self._controller.summaries.values())}"

    def _turn_running(self) -> bool:
        watching = self._controller.watching
        summary = self._controller.summaries.get(watching) if watching else None
        return summary is not None and summary.state != "idle"

    def _accept(self, buffer: Buffer) -> bool:
        """Enter: send the line. It stays until hare-core took it, to edit if refused."""
        if not self._sending:
            self._sending = True
            self._spawn(self._send(buffer.text))
        return True  # keep the text: _send takes it away

    async def _send(self, text: str) -> None:
        try:
            done = await self._controller.submit(text)
        finally:
            self._sending = False
        if done and self._prompt.text == text:
            self._prompt.buffer.reset()
        self._app.invalidate()

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        self._controller.spawn(coroutine)

    # ---- View ----

    def show_line(self, text: str) -> None:
        if self._closed or self._out is None:
            return
        self._out.write(f"{visible(text)}\n")
        self._out.flush()

    def start_transcript(self, summary: SessionSummary) -> None:
        self.show_line(f"── {summary.session_id} · {summary.llm_name} · {summary.workspace} ──")

    def session_changed(self, summary: SessionSummary) -> None:
        self._app.invalidate()

    def session_removed(self, session_id: str) -> None:
        self._app.invalidate()

    def set_status(self, text: str) -> None:
        self._status = visible(text)
        self._app.invalidate()

    def set_waiting(self, tool: str | None, label: str | None = None) -> None:
        self._waiting, self._waiting_label = tool, label
        self._app.invalidate()

    def inform(self, message: str, *, error: bool = False) -> None:
        self.show_line(f"hare: {message}")

    def fail(self, message: str) -> None:
        self.failure = f"hare: {message}"
        self._end(1)

    def quit(self) -> None:
        self._end(0)

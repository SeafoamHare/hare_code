"""SIGHUP (the terminal was closed) and SIGTERM (kill): end, but clean up first.

By default both kill a process on the spot, and a session it made stays in hare-core until
hare-core stops. `hare chat` and `hare tui` end in order instead, with exit code 128 + the
signal's number, like Ctrl+C's 130.

Only the first signal counts. Closing one window can send SIGHUP several times (from the
kernel, the shell and `uv run`), so a second one must not cut the cleanup short. What runs
after the first must therefore be bounded by timeouts; `kill -9` works regardless.

(Once the terminal is gone the exit code may be 120 instead: Python's own, for output it
could not flush. No shell is left to see it.)

`hare tui` always runs an event loop, so it takes the signals from that. `hare chat` on a
pipe waits in input(), with no loop in the main thread, so it uses EndSignals.
"""

import asyncio
import os
import signal
import threading
import time
from collections.abc import Callable, Coroutine
from types import FrameType, TracebackType
from typing import Any, Self

REPEAT_S = 0.02


def end_signals() -> list[signal.Signals]:
    """SIGHUP and SIGTERM, without those this process was started to ignore.

    `nohup hare chat` is meant to outlive its terminal.
    """
    names = ("SIGHUP", "SIGTERM")  # Windows has no SIGHUP
    present = [signal.Signals[name] for name in names if hasattr(signal, name)]
    return [sig for sig in present if signal.getsignal(sig) != signal.SIG_IGN]


def exit_code(sig: signal.Signals) -> int:
    return 128 + sig


class Ended(BaseException):
    """SIGHUP or SIGTERM arrived. Like KeyboardInterrupt, not for `except Exception`."""

    def __init__(self, sig: signal.Signals) -> None:
        super().__init__(sig.name)
        self.exit_code = exit_code(sig)


class EndSignals:
    """While entered, a signal raises Ended from read_line() and guard(), nowhere else.

        with EndSignals() as ending:
            text = ending.read_line("> ")
            runner.run(ending.guard(work(), on_end=...))

    Anywhere else it is only remembered, and the next of those two calls raises at once:
    no other code has to expect an exception between any two of its lines.

    Python runs _on_signal between two bytecodes of the main thread, and relies on the
    signal to interrupt whatever that thread blocks in. One that arrives just before input()
    or select() blocks interrupts nothing, and _on_signal would wait for a key press that
    never comes. So a helper thread hears of every signal through signal.set_wakeup_fd,
    written the moment it arrives, and repeats it until _on_signal has run.
    """

    def __init__(self) -> None:
        self.received: signal.Signals | None = None
        self._reading = False
        self._interrupt: Callable[[], object] | None = None  # stops what guard() waits for
        self._previous: dict[signal.Signals, Any] = {}
        self._stop_repeating: Callable[[], None] = lambda: None

    def __enter__(self) -> Self:
        for sig in end_signals():
            self._previous[sig] = signal.signal(sig, self._on_signal)
        if hasattr(signal, "pthread_kill"):  # not on Windows
            self._stop_repeating = self._start_repeating()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop_repeating()
        for sig, handler in self._previous.items():
            signal.signal(sig, handler)

    def read_line(self, prompt: str) -> str:
        """input(), until a signal raises Ended."""
        self._reading = True  # before the check: no signal may fall between the two
        try:
            if self.received is not None:
                raise Ended(self.received)
            return input(prompt)
        finally:
            self._reading = False

    async def guard(self, work: Coroutine[Any, Any, None], *, on_end: Callable[[], None]) -> None:
        """Await `work`. A signal calls on_end, cancels `work` and then raises Ended."""
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        assert task is not None

        def stop() -> None:
            on_end()
            task.cancel()

        # The signal handler runs between any two lines, so it only wakes the loop.
        self._interrupt = lambda: loop.call_soon_threadsafe(stop)
        try:
            if self.received is not None:  # it came just before the loop started
                stop()
            await work
        except asyncio.CancelledError:
            if self.received is not None:
                raise Ended(self.received) from None
            raise  # Ctrl+C
        finally:
            self._interrupt = None

    def _start_repeating(self) -> Callable[[], None]:
        """Start the helper thread; returns what stops it."""
        arrived, wakeup = os.pipe()
        os.set_blocking(wakeup, False)  # set_wakeup_fd insists
        main = threading.get_ident()

        def repeat() -> None:
            while number := os.read(arrived, 1):  # a signal's number; empty once closed
                while number[0] in self._previous and self.received is None:
                    signal.pthread_kill(main, number[0])
                    time.sleep(REPEAT_S)

        thread = threading.Thread(target=repeat, name="end-signals", daemon=True)
        thread.start()
        previous = signal.set_wakeup_fd(wakeup, warn_on_full_buffer=False)

        def stop() -> None:
            signal.set_wakeup_fd(previous)
            os.close(wakeup)
            thread.join()
            os.close(arrived)

        return stop

    def _on_signal(self, signum: int, _: FrameType | None) -> None:
        if self.received is not None:
            return
        self.received = signal.Signals(signum)
        if self._reading:
            raise Ended(self.received)
        if self._interrupt is not None:
            self._interrupt()

"""Let Textual finish when its terminal is already gone.

Textual writes the screen from a thread of its own, fed by a queue of 30 writes. Once the
terminal is closed, a write fails and ends that thread. Nothing empties the queue any more,
so a TUI that is drawing soon blocks in its next write for good: it neither ends nor closes
its sessions. With the output file wrapped in Screen, the thread lives on.
"""

from typing import IO, Any

from textual.driver import Driver


class Screen:
    """What Textual's writer thread uses of a file. After a failed write, all do nothing."""

    def __init__(self, file: IO[str]) -> None:
        self._file = file
        self._gone = False

    def write(self, text: str) -> None:
        if not self._gone:
            try:
                self._file.write(text)
            except OSError:
                self._gone = True

    def flush(self) -> None:
        if not self._gone:
            try:
                self._file.flush()
            except OSError:
                self._gone = True

    def fileno(self) -> int:
        return self._file.fileno()


def outliving_the_terminal(driver_class: type[Driver]) -> type[Driver]:
    """The same driver, writing through a Screen."""

    class OutlivingDriver(driver_class):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            # Textual has no public way to choose the file. tests/e2e/test_end_signals.py
            # closes the terminal of a busy TUI, so it notices if this stops working.
            file = getattr(self, "_file", None)
            if file is not None:
                self._file: Any = Screen(file)

    return OutlivingDriver

"""EndSignals: where a signal raises, where it waits, and that none gets lost.

What hare chat and hare tui do with it is in tests/e2e/test_end_signals.py.
"""

import asyncio
import contextlib
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from hare_code.cli.signals import Ended, EndSignals, end_signals

GIVE_UP_S = 3.0


@contextlib.contextmanager
def signal_that_interrupts_nothing() -> Iterator[None]:
    """SIGTERM soon, taken by another thread: whatever this one waits in is not woken.

    A signal that arrives just before a blocking call starts has the same effect, but only
    when the timing is right.
    """

    def send() -> None:
        time.sleep(0.1)
        signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

    sender = threading.Thread(target=send)
    sender.start()
    yield
    sender.join()


@pytest.fixture
def silent_input(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """input() blocks as it does on a terminal nobody types on, for GIVE_UP_S at most."""
    reader, writer = os.pipe()
    answer = threading.Timer(GIVE_UP_S, os.write, (writer, b"\n"))
    answer.start()
    monkeypatch.setattr("builtins.input", lambda prompt: os.read(reader, 1).decode())
    yield
    answer.cancel()
    answer.join()
    os.close(reader)
    os.close(writer)


def test_a_signal_ends_read_line_even_if_it_interrupted_nothing(silent_input: None) -> None:
    started = time.monotonic()

    with EndSignals() as ending, signal_that_interrupts_nothing(), pytest.raises(Ended) as ended:
        ending.read_line("> ")

    assert ended.value.exit_code == 143
    assert time.monotonic() - started < GIVE_UP_S


def test_a_signal_ends_guard_even_if_it_interrupted_nothing() -> None:
    ends: list[str] = []
    started = time.monotonic()

    with EndSignals() as ending, signal_that_interrupts_nothing(), pytest.raises(Ended):
        asyncio.run(ending.guard(asyncio.sleep(GIVE_UP_S), on_end=lambda: ends.append("end")))

    assert ends == ["end"]
    assert time.monotonic() - started < GIVE_UP_S


def test_elsewhere_a_signal_waits_for_the_next_read_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked for input"))

    with EndSignals() as ending:
        signal.raise_signal(signal.SIGTERM)
        assert ending.received == signal.SIGTERM  # and nothing was raised here

        with pytest.raises(Ended):
            ending.read_line("> ")


def test_elsewhere_a_signal_waits_for_the_next_guard() -> None:
    with EndSignals() as ending:
        signal.raise_signal(signal.SIGTERM)

        with pytest.raises(Ended):
            asyncio.run(ending.guard(asyncio.sleep(GIVE_UP_S), on_end=lambda: None))


def test_only_the_first_signal_counts() -> None:
    with EndSignals() as ending:
        signal.raise_signal(signal.SIGHUP)
        signal.raise_signal(signal.SIGTERM)

        assert ending.received == signal.SIGHUP


def test_afterwards_everything_is_as_it_was() -> None:
    def handlers() -> list[object]:
        return [signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)]

    before, threads = handlers(), threading.active_count()

    with EndSignals():
        assert handlers() != before

    assert handlers() == before
    assert threading.active_count() == threads
    assert signal.set_wakeup_fd(-1) == -1


@pytest.fixture
def ignore() -> Iterator[Callable[[signal.Signals], None]]:
    """Returns `ignore(sig)`, undone afterwards."""
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)}

    def ignore_(sig: signal.Signals) -> None:
        signal.signal(sig, signal.SIG_IGN)

    yield ignore_
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def test_a_signal_ignored_from_the_start_stays_ignored(
    ignore: Callable[[signal.Signals], None],
) -> None:
    ignore(signal.SIGHUP)  # nohup starts its command like this

    assert end_signals() == [signal.SIGTERM]
    with EndSignals() as ending:
        signal.raise_signal(signal.SIGHUP)
        assert ending.received is None

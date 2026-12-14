"""The process guard with real processes: it kills what is still listed when its pipe closes."""

import os
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hare_code.agent.tools.shell import BashGuard, GuardError


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    """A process in a group of its own, as every bash command is."""
    process = subprocess.Popen(["sleep", "100"], start_new_session=True)
    yield process
    if process.poll() is None:
        process.kill()
    process.wait()


def test_kills_a_listed_group_when_its_parent_lets_go(
    tmp_path: Path, sleeper: subprocess.Popen[bytes]
) -> None:
    log = tmp_path / "bash-guard.log"
    guard = BashGuard(log)
    guard.watch(sleeper.pid)
    guard.close()  # as the kernel does when the parent dies
    assert sleeper.wait(timeout=5) == -signal.SIGKILL
    assert f"killed process groups {sleeper.pid}" in log.read_text()


def test_leaves_a_forgotten_group_alone(tmp_path: Path, sleeper: subprocess.Popen[bytes]) -> None:
    log = tmp_path / "bash-guard.log"
    guard = BashGuard(log)
    guard.watch(sleeper.pid)
    guard.forget(sleeper.pid)
    guard.close()
    assert sleeper.poll() is None
    assert not log.exists()  # nothing to say after a clean end


def test_starts_again_after_it_died(sleeper: subprocess.Popen[bytes]) -> None:
    guard = BashGuard()
    guard.start()
    first = guard.pid
    assert first is not None
    os.kill(first, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while guard.pid is not None and time.monotonic() < deadline:  # poll() reaps it
        time.sleep(0.01)
    guard.watch(sleeper.pid)
    assert guard.pid not in (None, first)
    guard.close()
    assert sleeper.wait(timeout=5) == -signal.SIGKILL


def test_cannot_start(tmp_path: Path) -> None:
    guard = BashGuard(python=str(tmp_path / "no-python"))
    with pytest.raises(GuardError, match="cannot start the process guard"):
        guard.start()

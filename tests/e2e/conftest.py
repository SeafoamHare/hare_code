import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator

import pytest


def _wait_until_listening(agent: subprocess.Popen[str], port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if agent.poll() is not None:
            _, stderr = agent.communicate()
            raise RuntimeError(f"agent exited early:\n{stderr}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"agent did not listen on port {port} within {timeout}s")


@pytest.fixture
def agent_process(free_port: Callable[[], int]) -> Iterator[int]:
    """A real `hare-core` subprocess; yields the port it listens on."""
    port = free_port()
    agent = subprocess.Popen(
        [sys.executable, "-m", "hare_code.core", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until_listening(agent, port)
        yield port
    finally:
        agent.terminate()
        agent.communicate(timeout=5)

"""Resuming a session after hare-core was killed with SIGKILL in the middle of a turn.

Only a real process shows this: nothing in hare-core ran on the way out, so the session
file ends inside the turn and its lock went with the process.
"""

import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]


def wait_for(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} did not appear"
        time.sleep(0.05)


def test_a_session_killed_mid_turn_goes_on_with_resume(
    run_hare: RunHare,
    start_agent: StartAgent,
    free_port: Callable[[], int],
    hare_env: dict[str, str],
    tmp_path: Path,
) -> None:
    port = free_port()
    agent = start_agent(port=port, env={"HARE_BASH": "allow"})
    typed = tmp_path / "first.in"
    typed.write_text("hello\n$ touch started; until [ -e never ]; do sleep 0.05; done\n")
    with typed.open() as stdin:
        chat = subprocess.Popen(
            [sys.executable, "-m", "hare_code.cli", "chat", "--port", str(port)],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=tmp_path,
            env=hare_env,
        )
    try:
        wait_for(tmp_path / "started")  # the second turn is running its command
        agent.send_signal(signal.SIGKILL)
        agent.wait(timeout=5)
        chat.communicate(timeout=10)
    finally:
        if chat.poll() is None:
            chat.kill()
            chat.communicate()
    assert chat.returncode == 1

    port = free_port()
    start_agent(port=port)  # HARE_BASH=off now: the session keeps its recorded allow
    resumed = run_hare("chat", "--port", str(port), "--resume", stdin="again\n")

    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout == "> again\n(fake LLM) You said: again\n\n"
    (session_file,) = (tmp_path / "core-sessions").glob("*.jsonl")
    replay = run_hare("replay", str(session_file))
    assert replay.returncode == 0, replay.stderr
    end_of_crash, after = replay.stdout.split("── resumed ──\n")
    assert "! turn failed: the process ended before this turn did" in end_of_crash
    assert "cancelled while running" in end_of_crash
    assert after == "> again\n(fake LLM) You said: again\n\n"

    # The session goes on with what it was built with: its bash, still allowed.
    again = run_hare("chat", "--port", str(port), "--resume", stdin="$ echo still-allowed\n")
    assert again.returncode == 0, again.stderr
    assert "still-allowed" in again.stdout

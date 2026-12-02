"""Walking skeleton end-to-end test.

`hare ping` must travel through every layer and come back as `pong`.

It runs the real command in a separate process on purpose: it checks only
what a user sees (stdout, exit code) and assumes nothing about the protocol
or transport inside, so it stays valid while you redesign those layers.
"""

import subprocess
import sys


def test_ping_returns_pong() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "hare_code.cli", "ping"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pong"

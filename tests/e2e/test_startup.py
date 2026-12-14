"""What `hare` loads before it knows the command: only what every command needs."""

import subprocess
import sys


def test_commands_other_than_tui_do_not_load_prompt_toolkit() -> None:
    # prompt_toolkit takes longer to import than `hare ping` takes to run.
    code = (
        "import sys, hare_code.cli.main; "
        "print(sorted(m for m in sys.modules if m.split('.')[0] == 'prompt_toolkit'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=30
    )
    assert result.stdout.strip() == "[]"

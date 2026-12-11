"""`hare replay [FILE]`: print a recorded chat session again, as it looked live.

Without FILE it replays the most recently written session in HARE_SESSION_DIR.

    $ hare replay
    > How long is README.md?
      -> read_file path=README.md
      ok read_file  1ms
    (fake LLM) README.md: 120 lines

Exit codes: 0 when the whole file was shown, 1 when there is nothing to replay or the
file cannot be read or is damaged (the records before the damage are still shown).
"""

import argparse
import sys
from pathlib import Path

from hare_code.agent.recorder import RecordFileError, read_records
from hare_code.cli.render import TerminalRenderer
from hare_code.config import Config
from hare_code.core.wire import wire_event


def run(args: argparse.Namespace, config: Config) -> int:
    path: Path | None = args.file or _latest(config.session_dir)
    if path is None:
        print(
            "hare: no session to replay: pass a file, or record one with `hare chat --local`",
            file=sys.stderr,
        )
        return 1

    renderer = TerminalRenderer(sys.stdout)
    try:
        for record in read_records(path):
            renderer(wire_event(record.event))  # as a client of hare-core would see it
    except FileNotFoundError:
        print(f"hare: no such session file: {path}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"hare: cannot read {path}: {exc.strerror}", file=sys.stderr)
        return 1
    except (RecordFileError, UnicodeDecodeError) as exc:
        print(f"hare: {path}: damaged session file: {exc}", file=sys.stderr)
        return 1
    return 0


def _latest(session_dir: Path | None) -> Path | None:
    if session_dir is None or not session_dir.is_dir():
        return None
    sessions = list(session_dir.glob("*.jsonl"))
    return max(sessions, key=lambda path: path.stat().st_mtime) if sessions else None

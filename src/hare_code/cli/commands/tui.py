"""`hare tui`: the terminal UI on hare-core (hare_code.tui.scrollback).

Exit codes: 0 on Ctrl+D or /quit; 1 when hare-core cannot be reached or goes away (the
reason is printed once the bottom lines are gone); 2 for a bad flag or an unwritable log;
129 when its terminal was closed (SIGHUP) and 143 on `kill` (SIGTERM), after closing its
sessions.
"""

import argparse
import logging
import sys

from hare_code.cli.commands.chat import repo_flags_problem, session_command
from hare_code.config import Config
from hare_code.logs import configure_logging
from hare_code.tui.scrollback import ScrollbackTui

log = logging.getLogger(__name__)

LOG_FILE_NAME = "hare-tui.log"


def run(args: argparse.Namespace, config: Config) -> int:
    """cli.main has already checked --host, --port, --url and --timeout."""
    if args.max_steps is not None and args.max_steps < 1:
        print(f"hare: --max-steps {args.max_steps}: must be at least 1", file=sys.stderr)
        return 2
    if problem := repo_flags_problem(args):
        print(f"hare: {problem}", file=sys.stderr)
        return 2
    try:
        # Never to stderr: the screen is the TUI's.
        log_file = configure_logging(config, LOG_FILE_NAME, to_stream=False)
    except OSError as exc:
        print(f"hare: cannot write logs to {config.log_dir}: {exc}", file=sys.stderr)
        return 2
    log.info(
        "tui started",
        extra={
            "agent": args.agent,
            "log_file": str(log_file) if log_file else None,
        },
    )

    app = ScrollbackTui(
        args.host,
        args.port,
        session_command(args),
        timeout=args.timeout,
        ws=args.ws,
        # hare-core answers once the clone is done: up to its HARE_CLONE_TIMEOUT.
        create_timeout=config.clone_timeout_s + args.timeout if args.repo else None,
    )
    app.run()
    if app.failure is not None:
        print(app.failure, file=sys.stderr)
    return app.return_code or 0

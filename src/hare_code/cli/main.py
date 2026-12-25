"""Entry point for the `hare` command."""

import argparse
import math
import sys
from pathlib import Path

from hare_code.cli.commands import chat, ping, replay, trace, version
from hare_code.config import TOOL_MODES, Config, ConfigError, get_config, with_overrides
from hare_code.protocol.transport import WsEndpoint, check_agent_url


def _connection_options(config: Config) -> argparse.ArgumentParser:
    """Options shared by every subcommand that talks to the agent.

    --host and --port default to None so `_apply_connection_flags` can tell "given" from
    "not given", and so a given value is validated by Config exactly like HARE_HOST /
    HARE_PORT (and like hare-core's own flags) instead of reaching the socket unchecked.
    """
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--host", help=f"agent host (default: {config.host})")
    options.add_argument("--port", type=int, help=f"agent port (default: {config.port})")
    options.add_argument(
        "--url",
        help="connect over WebSocket instead, e.g. wss://hare.local:8443 or "
        "ws://127.0.0.1:7438 (hare-core's HARE_WS_HOST and HARE_WS_PORT); ws:// only to "
        "a loopback address; not with --host or --port",
    )
    options.add_argument(
        "--token-file",
        type=Path,
        help="with --url: a file holding the token to show hare-core (default: HARE_TOKEN); "
        "there is no --token, since a flag shows in ps and the shell's history",
    )
    options.add_argument(
        "--ca-file",
        type=Path,
        help="with a wss:// --url: trust this CA (PEM) instead of the system's, e.g. the "
        "cluster's self-signed one",
    )
    options.add_argument(
        "--timeout", type=float, default=5.0, help="seconds to wait (default: %(default)s)"
    )
    return options


def _session_options(config: Config) -> argparse.ArgumentParser:
    """Options for the sessions a command starts: hare chat's, and hare tui's."""
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument(
        "--llm",
        choices=("echo", "nim"),
        help="echo: a fake LLM, no network; nim: a real model on NVIDIA NIM, needs "
        "NVIDIA_API_KEY (default: echo; with --resume, the session's)",
    )
    options.add_argument(
        "--model",
        help=f"the NIM model for --llm nim (default: {config.nim_model}, or HARE_NIM_MODEL)",
    )
    options.add_argument(
        "--workspace",
        type=Path,
        help="directory the tools may read (default: the current directory)",
    )
    options.add_argument(
        "--repo",
        metavar="URL",
        help="have hare-core clone this public https:// git repository for each new session "
        "and work in it, instead of --workspace; the way over --url, where no path is taken "
        "(needs hare-core's HARE_CLONE_DIR; not with --local or --resume)",
    )
    options.add_argument(
        "--ref",
        help="with --repo: the branch, tag or commit to check out (default: the "
        "repository's default branch)",
    )
    options.add_argument(
        "--bash",
        choices=TOOL_MODES,
        help="ask: approve every command the model wants to run; allow: run them without "
        "asking; off: no bash (default: HARE_BASH where the session runs, hare-core's or "
        "this process's with --local; else ask)",
    )
    options.add_argument(
        "--write",
        choices=TOOL_MODES,
        help="the same for write_file and edit_file: ask: approve every change the model wants "
        "to make to a file; allow: write without asking; off: neither (default: HARE_WRITE "
        "where the session runs; else ask)",
    )
    options.add_argument(
        "--max-steps",
        type=int,
        help="LLM calls allowed per turn (default: HARE_MAX_STEPS where the session runs, "
        "hare-core's or this process's with --local; else 20)",
    )
    return options


def build_parser(config: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hare",
        description="hare_code: a learning-focused AI coding agent.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="print the installed version",
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "ping",
        parents=[_connection_options(config)],
        help="send ping through every layer and expect pong back",
    )

    chat_parser = commands.add_parser(
        "chat",
        parents=[_connection_options(config), _session_options(config)],
        help="talk to the agent",
        description="Talk to the agent in hare-core (or, with --local, in this process). "
        "Ctrl+D quits, Ctrl+C stops the current turn.",
    )
    chat_parser.add_argument(
        "--local",
        action="store_true",
        help="run the agent loop in this process, without hare-core; "
        "--host, --port, --url and --timeout are then unused",
    )
    recording = chat_parser.add_mutually_exclusive_group()
    recording.add_argument(
        "--record",
        type=Path,
        metavar="FILE",
        help="--local only: record the session to FILE (default: a new file in "
        "HARE_SESSION_DIR; through hare-core, hare-core's HARE_SESSION_DIR)",
    )
    recording.add_argument("--no-record", action="store_true", help="do not record the session")
    recording.add_argument(
        "--resume",
        nargs="?",
        const="",
        metavar="ID|FILE",
        help="go on with a session from its session file, where it was left: hare-core's "
        "session ID (default: its newest that is not open), or with --local, FILE "
        "(default: the newest in HARE_SESSION_DIR). It keeps its workspace and its "
        "settings; --llm, --model, --bash, --write and --max-steps change them",
    )

    tui_parser = commands.add_parser(
        "tui",
        parents=[_connection_options(config), _session_options(config)],
        help="watch every session in hare-core and chat in any of them",
        description="A terminal UI on hare-core: the watched session's turns go to the "
        "terminal's scrollback, a prompt and a status line stay below. The session flags "
        "apply to the sessions it starts. Esc stops the turn, Ctrl+D quits, /help lists "
        "the commands (/sessions, /watch N, /new, /resume, /close).",
    )
    tui_parser.add_argument(
        "--no-record",
        action="store_true",
        help="ask hare-core not to record the sessions this starts",
    )

    replay_parser = commands.add_parser(
        "replay",
        help="print a recorded chat session again",
        description="Print a recorded chat session again, as it looked live.",
    )
    replay_parser.add_argument(
        "file",
        nargs="?",
        type=Path,
        help="session file (default: the newest one in HARE_SESSION_DIR)",
    )

    trace_parser = commands.add_parser(
        "trace",
        help="read hare-core's trace: requests, events, pushes and LLM calls",
        description="Read the trace hare-core writes with HARE_TRACE_DIR or --trace-dir, "
        "filtered, and with -f as it is written. Every record is printed, left out by "
        "the filters, or reported missing on stderr.",
    )
    trace.add_arguments(trace_parser)
    return parser


def _read_token(path: Path) -> str:
    """The token in --token-file: its only line. The message never repeats the content."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
        raise ConfigError(f"--token-file {str(path)!r}: cannot read it: {reason}") from None
    if not token or any(c.isspace() for c in token):
        raise ConfigError(f"--token-file {str(path)!r}: must hold one token and nothing else")
    return token


def _ws_endpoint(config: Config, args: argparse.Namespace) -> WsEndpoint | None:
    """--url, --token-file and --ca-file (or HARE_TOKEN) as one WsEndpoint; None without --url."""
    if args.url is None:
        for flag, value in (("--token-file", args.token_file), ("--ca-file", args.ca_file)):
            if value is not None:
                raise ConfigError(f"{flag}: only with --url")
        return None
    if args.host is not None or args.port is not None:
        raise ConfigError("--url: give either --url or --host/--port, not both")
    try:
        check_agent_url(args.url)
    except ValueError as exc:
        raise ConfigError(f"--url {args.url!r}: {exc}") from exc
    if args.ca_file is not None:
        if not args.url.startswith("wss://"):
            raise ConfigError("--ca-file: only with a wss:// --url")
        if not args.ca_file.is_file():
            raise ConfigError(f"--ca-file {str(args.ca_file)!r}: no such file")
    if args.token_file is not None:
        token: str | None = _read_token(args.token_file)
    else:
        token = config.token.get_secret_value() if config.token is not None else None
    return WsEndpoint(args.url, token=token, ca_file=args.ca_file)


def _apply_connection_flags(config: Config, args: argparse.Namespace) -> None:
    """Validate --host / --port / --url / --token-file / --ca-file / --timeout on top of
    `config`; store the results on `args` (args.ws: the WsEndpoint, or None for TCP), and
    on args.agent what to call the agent in messages (the url, or host:port).

    Raises ConfigError naming the flag or variable, e.g. "--port 99999: ...".
    """
    args.ws = _ws_endpoint(config, args)
    resolved = with_overrides(config, host=args.host, port=args.port)
    if resolved.port == 0:
        # Config allows 0 because hare-core binds "any free port" with it; a client cannot
        # connect to that, it needs the port the agent actually listens on.
        source = f"--port {args.port}" if args.port is not None else "HARE_PORT='0'"
        raise ConfigError(f"{source}: hare needs the port the agent listens on, not 0")
    if not (math.isfinite(args.timeout) and args.timeout > 0):
        raise ConfigError(f"--timeout {args.timeout}: must be a number of seconds greater than 0")
    args.host, args.port = resolved.host, resolved.port
    args.agent = args.url or f"{args.host}:{args.port}"


def main(argv: list[str] | None = None) -> int:
    # A broken config is reported only once a command needs it: --version and --help
    # must keep working, since they are the first things you run when something is off.
    # Until then the parser shows the built-in defaults.
    config_error: ConfigError | None = None
    try:
        config = get_config()
    except ConfigError as exc:
        config, config_error = Config(), exc

    parser = build_parser(config)
    args = parser.parse_args(argv)

    if args.version:
        return version.run(args)

    if config_error is not None:
        print(f"hare: invalid config: {config_error}", file=sys.stderr)
        return 2

    match args.command:
        case "ping":
            try:
                _apply_connection_flags(config, args)
            except ConfigError as exc:
                print(f"hare: invalid config: {exc}", file=sys.stderr)
                return 2
            return ping.run(args)
        case "chat":
            if not args.local:
                try:
                    _apply_connection_flags(config, args)
                except ConfigError as exc:
                    print(f"hare: invalid config: {exc}", file=sys.stderr)
                    return 2
            return chat.run(args, config)
        case "tui":
            try:
                _apply_connection_flags(config, args)
            except ConfigError as exc:
                print(f"hare: invalid config: {exc}", file=sys.stderr)
                return 2
            # Imported here: prompt_toolkit takes longer to import than `hare ping` runs.
            from hare_code.cli.commands import tui

            return tui.run(args, config)
        case "replay":
            return replay.run(args, config)
        case "trace":
            return trace.run(args, config)
        case _:
            parser.print_help()
            return 1

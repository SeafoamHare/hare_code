"""Entry point for the `hare` command."""

import argparse
import sys

from hare_code.cli.commands import ping, version
from hare_code.config import Config, ConfigError, get_config


def _connection_options(config: Config) -> argparse.ArgumentParser:
    """Options shared by every subcommand that talks to the agent."""
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--host", default=config.host, help="agent host (default: %(default)s)")
    options.add_argument(
        "--port", type=int, default=config.port, help="agent port (default: %(default)s)"
    )
    options.add_argument(
        "--timeout", type=float, default=5.0, help="seconds to wait (default: %(default)s)"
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
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        config = get_config()
    except ConfigError as exc:
        print(f"hare: invalid config: {exc}", file=sys.stderr)
        return 2

    parser = build_parser(config)
    args = parser.parse_args(argv)

    if args.version:
        return version.run(args)

    match args.command:
        case "ping":
            return ping.run(args)
        case _:
            parser.print_help()
            return 1

"""Entry point for the `hare` command."""

import argparse

from hare_code.cli.commands import ping, version


def build_parser() -> argparse.ArgumentParser:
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
    commands.add_parser("ping", help="send ping through every layer and expect pong back")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.version:
        return version.run(args)

    match args.command:
        case "ping":
            return ping.run(args)
        case _:
            parser.print_help()
            return 1

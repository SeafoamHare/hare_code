"""`hare --version`: print the installed version.

A flag, not a subcommand: cli/main.py handles it before any command runs, so it keeps
working when the config is broken.
"""

import argparse

import hare_code


def run(args: argparse.Namespace) -> int:
    print(hare_code.__version__)
    return 0

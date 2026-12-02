"""`hare version`: print the installed version."""

import argparse

import hare_code


def run(args: argparse.Namespace) -> int:
    print(hare_code.__version__)
    return 0

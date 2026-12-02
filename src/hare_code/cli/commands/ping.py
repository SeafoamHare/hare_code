"""`hare ping`: send ping through every layer and expect pong back."""

import argparse
import sys


def run(args: argparse.Namespace) -> int:
    # TODO(S0): replace with a real round trip
    # client -> protocol -> agent -> protocol -> client.
    print("hare: ping is not implemented yet", file=sys.stderr)
    return 1

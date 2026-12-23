"""Whether the sandbox's network rules are in force (docs/design/cloud-native-phase5.md 3.7).

A new Pod can reach everything for a few hundred milliseconds, until the CNI has applied
its NetworkPolicy; on a cluster whose CNI ignores NetworkPolicy, forever. So the runner
tries an address that only the rules keep it from, and takes no call until it cannot reach
it.

Only silence counts as blocked: a connection that times out, or a network that says there
is no way there. A refused connection was answered by the other end, so the packets got
through; a name that does not resolve says nothing. One lost packet looks like silence too,
so it takes CONFIRM attempts in a row.
"""

import asyncio
import contextlib
import errno
import time
from collections.abc import Awaitable, Callable

ATTEMPT_TIMEOUT_S = 0.5
CONFIRM = 2
RETRY_S = 0.05

type Attempt = Callable[[str, int], Awaitable[bool]]


async def blocked(host: str, port: int) -> bool:
    """One attempt: True when nothing came back from host:port."""
    try:
        async with asyncio.timeout(ATTEMPT_TIMEOUT_S):
            _, writer = await asyncio.open_connection(host, port)
    except TimeoutError:
        return True
    except OSError as exc:
        return exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH)
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return False


async def wait_until_blocked(
    host: str, port: int, within_s: float, *, attempt: Attempt = blocked
) -> bool:
    """Try host:port until it is blocked; False when it still is not after within_s."""
    deadline = time.monotonic() + within_s
    silent = 0
    while True:
        silent = silent + 1 if await attempt(host, port) else 0
        if silent >= CONFIRM:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(RETRY_S)


def parse_address(text: str) -> tuple[str, int]:
    """`host:port`, or `[v6]:port`; ValueError for anything else."""
    host, colon, port = text.strip().rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    if not colon or not host or not port.isascii() or not port.isdigit():
        raise ValueError(f"not host:port: {text!r}")
    if not 0 < int(port) < 65536:
        raise ValueError(f"not a port: {port}")
    return host, int(port)

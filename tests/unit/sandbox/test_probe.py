"""When the runner takes the network rules to be in force (design 3.7)."""

import asyncio
import errno
import socket
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from hare_code.sandbox.probe import blocked, parse_address, wait_until_blocked


def attempts(*results: bool) -> tuple[Callable[[str, int], Awaitable[bool]], list[bool]]:
    left = list(results)

    async def attempt(host: str, port: int) -> bool:
        return left.pop(0) if len(left) > 1 else left[0]

    return attempt, left


async def test_two_silent_attempts_in_a_row_are_enough() -> None:
    attempt, left = attempts(False, True, False, True, True, False)
    assert await wait_until_blocked("h", 1, 5, attempt=attempt)
    assert left == [False]  # the single silence before was not


async def test_an_address_that_stays_reachable_is_never_blocked() -> None:
    attempt, _ = attempts(False)
    assert not await wait_until_blocked("h", 1, 0.2, attempt=attempt)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (TimeoutError(), True),
        (OSError(errno.EHOSTUNREACH, "no route"), True),
        (OSError(errno.ENETUNREACH, "no network"), True),
        (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), False),  # it was answered
        (socket.gaierror(socket.EAI_NONAME, "no such name"), False),
    ],
)
async def test_only_silence_counts_as_blocked(
    monkeypatch: pytest.MonkeyPatch, raised: OSError, expected: bool
) -> None:
    async def open_connection(*_: Any) -> Any:
        raise raised

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    assert await blocked("h", 1) is expected


@pytest.mark.parametrize(
    ("text", "address"),
    [("169.254.169.254:80", ("169.254.169.254", 80)), ("[fd00::1]:443", ("fd00::1", 443))],
)
def test_an_address_is_a_host_and_a_port(text: str, address: tuple[str, int]) -> None:
    assert parse_address(text) == address


@pytest.mark.parametrize("text", ["", "host", ":80", "host:", "host:http", "host:0", "host:70000"])
def test_anything_else_is_not_an_address(text: str) -> None:
    with pytest.raises(ValueError):
        parse_address(text)

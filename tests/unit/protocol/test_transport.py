"""protocol.transport: the TCP line framing, and which URLs a client may connect to."""

import asyncio

import pytest

from hare_code.protocol.transport import (
    LineTooLong,
    TcpLineReader,
    check_agent_url,
    is_loopback_host,
)


def reader_with(data: bytes, limit: int = 64) -> TcpLineReader:
    stream = asyncio.StreamReader(limit=limit)
    stream.feed_data(data)
    stream.feed_eof()
    return TcpLineReader(stream)


async def test_lines_come_without_their_newline_then_none() -> None:
    reader = reader_with(b'{"a": 1}\n\n{"b": 2}')

    assert await reader.read_line() == b'{"a": 1}'
    assert await reader.read_line() == b""  # an empty line is a message, not the end
    assert await reader.read_line() == b'{"b": 2}'  # cut short by EOF: still a message
    assert await reader.read_line() is None


async def test_a_line_past_the_limit_is_line_too_long() -> None:
    reader = reader_with(b"x" * 100 + b"\n", limit=10)

    with pytest.raises(LineTooLong):
        await reader.read_line()


@pytest.mark.parametrize(
    "url",
    [
        "ws://127.0.0.1:7438",
        "ws://localhost:7438/",
        "ws://[::1]:7438",
        "ws://127.0.0.1",
        "wss://hare.local:8443",  # TLS, so anywhere
        "wss://10.0.0.5",
    ],
)
def test_urls_a_client_may_use(url: str) -> None:
    assert check_agent_url(url) == url


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://127.0.0.1:7438", "must start with ws:// or wss://"),
        ("https://hare.local", "must start with ws:// or wss://"),
        ("127.0.0.1:7438", "must start with ws:// or wss://"),
        ("ws://user:secret@127.0.0.1:7438", "user name or password"),
        ("wss://user:secret@hare.local", "user name or password"),
        ("wss://hare.local/?token=abc", "query"),
        ("ws://:7438", "has no host"),
        ("ws://127.0.0.1:99999", "bad port"),
        ("ws://10.0.0.5:7438", "loopback"),
        ("ws://hare.local:7438", "use wss://"),
    ],
)
def test_urls_a_client_refuses(url: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        check_agent_url(url)


@pytest.mark.parametrize(
    ("host", "expected"),
    [("127.0.0.1", True), ("::1", True), ("localhost", True), ("0.0.0.0", False)],
)
def test_is_loopback_host(host: str, expected: bool) -> None:
    assert is_loopback_host(host) is expected

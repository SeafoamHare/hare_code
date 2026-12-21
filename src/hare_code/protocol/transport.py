"""Where messages travel and how big one may be (docs/adr/0002-tcp-ndjson-transport.md).

Lives in protocol because both sides must agree on it; the CLI must not import core.

A connection carries one JSON-RPC message per line. The server, its EventForwarder and
the client's RpcClient see a connection only through two small interfaces, so none of
them knows what carries the lines:

    LineReader   read_line()                       one message, None at the end
    LineWriter   write_line(), close(), abort()    one message; close gently or at once

Two transports implement them:

    TCP         TcpLineReader, TcpLineWriter (here): one message is one line ending in
                a newline. hare-core always listens on it.
    WebSocket   protocol.transport_ws: one message is one text message, no newline.
                hare-core listens on it only when HARE_WS_HOST is set.
"""

import asyncio
import ipaddress
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7437
DEFAULT_WS_PORT = 7438

# The longest line either side will read, as the asyncio StreamReader `limit`. A line up
# to this many bytes, newline included, always fits. Past it the reader cannot find where
# the message ends, so it drops the connection. Raise it here, and both sides follow.
#
# 1 MiB since S2: events carry the model's replies and the user's text, which a pasted
# file can push past the old 64 KiB. Tool results never travel whole (see
# events.PREVIEW_MAX_CHARS), so this is headroom, not a size anyone should aim for.
MAX_LINE_BYTES = 1024 * 1024


class LineTooLong(ValueError):
    """A message longer than MAX_LINE_BYTES: where it ends is lost, so the link must go.

    A ValueError, as asyncio's StreamReader raises for a line past its limit."""


class LineReader(Protocol):
    async def read_line(self) -> bytes | None:
        """The next message, without its line ending; None once the other side has closed.

        Raises LineTooLong for a message past MAX_LINE_BYTES, OSError when the link breaks.
        """
        ...


class LineWriter(Protocol):
    async def write_line(self, line: bytes) -> None:
        """Send one message (without its line ending); return once it is handed to the
        connection and the connection is not backed up.

        A message goes out whole, so messages from overlapping calls never interleave.
        Raises OSError when the link breaks.
        """
        ...

    def is_closing(self) -> bool:
        """True once close() or abort() was called, or the link is gone."""
        ...

    def close(self) -> None:
        """Close after sending what is already queued. wait_closed() says when that is done."""
        ...

    async def wait_closed(self) -> None:
        """Until the connection is closed. May raise OSError if it broke on the way."""
        ...

    def abort(self) -> None:
        """Close at once, dropping anything not yet sent: for a peer that is not reading."""
        ...


class TcpLineReader:
    """LineReader over an asyncio stream: one message per newline-terminated line."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader

    async def read_line(self) -> bytes | None:
        try:
            line = await self._reader.readline()
        except ValueError as exc:  # no newline within the StreamReader limit
            raise LineTooLong(str(exc)) from exc
        if not line:
            return None
        # A last line cut short by EOF has no newline: it is still a message.
        return line[:-1] if line.endswith(b"\n") else line


class TcpLineWriter:
    """LineWriter over an asyncio stream: each message goes out followed by a newline."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self._writer = writer

    async def write_line(self, line: bytes) -> None:
        # write() is synchronous and takes the whole line: no other line can get in between.
        self._writer.write(line + b"\n")
        await self._writer.drain()

    def is_closing(self) -> bool:
        return self._writer.is_closing()

    def close(self) -> None:
        self._writer.close()

    async def wait_closed(self) -> None:
        await self._writer.wait_closed()

    def abort(self) -> None:
        self._writer.transport.abort()


def as_line_reader(reader: LineReader | asyncio.StreamReader) -> LineReader:
    """A LineReader as is; an asyncio StreamReader wrapped as TCP."""
    return TcpLineReader(reader) if isinstance(reader, asyncio.StreamReader) else reader


def as_line_writer(writer: LineWriter | asyncio.StreamWriter) -> LineWriter:
    """A LineWriter as is; an asyncio StreamWriter wrapped as TCP."""
    return TcpLineWriter(writer) if isinstance(writer, asyncio.StreamWriter) else writer


def is_loopback_host(host: str) -> bool:
    """Whether `host` clearly names a loopback address, without doing DNS lookups.

    Accepts any IPv4/IPv6 loopback literal (including IPv4-mapped IPv6 like
    `::ffff:127.0.0.1`) and `localhost`. Any other hostname is treated as non-loopback
    so unrecognised bind targets still trigger the exposure warning.
    """
    candidate = host.strip()
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate.rstrip(".").lower() == "localhost"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


@dataclass(frozen=True)
class WsEndpoint:
    """Where a client finds hare-core's WebSocket, and what it shows there.

    token: sent as `Authorization: Bearer <token>`; never in the URL, which goes into
    logs (docs/adr/0008-websocket-and-token-auth.md). Left out of repr for the same reason.
    ca_file: for wss://, the CA to trust instead of the system's (a self-signed one).
    """

    url: str
    token: str | None = field(default=None, repr=False)
    ca_file: Path | None = None


def check_agent_url(url: str) -> str:
    """`url` if a client may connect to it; ValueError saying why not.

    wss:// to anywhere; ws:// only to a loopback address, since it sends everything, the
    token included, in the clear (docs/adr/0008-websocket-and-token-auth.md). Never
    contains credentials: the URL goes into logs.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("ws", "wss"):
        raise ValueError("must start with ws:// or wss://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain a user name or password")
    if not parts.hostname:
        raise ValueError("has no host")
    try:
        parts.port  # noqa: B018 - parsing it is the check
    except ValueError as exc:
        raise ValueError(f"has a bad port: {exc}") from exc
    if parts.query or parts.fragment:
        raise ValueError("must not have a query or fragment (a token goes in --token-file)")
    if parts.scheme == "ws" and not is_loopback_host(parts.hostname):
        raise ValueError(
            "ws:// sends everything in the clear, so it may only reach a loopback address; "
            "use wss://"
        )
    return url

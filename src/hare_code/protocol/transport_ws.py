"""LineReader and LineWriter over a WebSocket (docs/design/cloud-native-phase3.md 3.2).

One WebSocket text message is one line of the TCP transport, without its newline: the
messages, events, seq and since_seq are the same. Both ends set the `websockets` max_size
to MAX_LINE_BYTES, so a message too long to read closes the connection, as on TCP.

A module of its own, not in protocol.transport: only what speaks WebSocket imports
`websockets`. Shared by hare-core (core.server) and the client (rpc_client).

`websockets` reports a closed connection with its own exceptions. They become what the
interfaces promise: the other side closing cleanly is the end (None), a message past
max_size is LineTooLong, anything else is a broken link (ConnectionError, an OSError).

At DEBUG, `websockets` logs every header of the opening handshake, Authorization (the
token) included. Both ends hand it SERVER_LOG or CLIENT_LOG, held at INFO whatever the
root logger's level (docs/adr/0008-websocket-and-token-auth.md).
"""

import asyncio
import contextlib
import logging

from websockets.asyncio.connection import Connection
from websockets.exceptions import ConnectionClosed, ConnectionClosedError, ConnectionClosedOK
from websockets.frames import CloseCode
from websockets.protocol import State

from hare_code.protocol.transport import LineTooLong


def _quiet(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)  # never DEBUG: it would log the Authorization header
    return logger


SERVER_LOG = _quiet("websockets.server")
CLIENT_LOG = _quiet("websockets.client")


class WsLineReader:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    async def read_line(self) -> bytes | None:
        try:
            # decode=False: the bytes as sent, whether text or binary; no decode round trip.
            message = await self._connection.recv(decode=False)
        except ConnectionClosedOK:
            return None
        except ConnectionClosedError as exc:
            # We sent 1009: the message we were reading was past max_size.
            if exc.sent is not None and exc.sent.code == CloseCode.MESSAGE_TOO_BIG:
                raise LineTooLong(str(exc)) from exc
            raise ConnectionError(str(exc)) from exc
        assert isinstance(message, bytes)
        return message


class WsLineWriter:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        # close() starts the closing handshake; this is it, kept so it is not lost.
        self._closing: asyncio.Task[None] | None = None

    async def write_line(self, line: bytes) -> None:
        try:
            # One text message; send waits while the connection's write buffer is full.
            await self._connection.send(line, text=True)
        except ConnectionClosed as exc:
            raise ConnectionError(str(exc)) from exc

    def is_closing(self) -> bool:
        return self._closing is not None or self._connection.state in (
            State.CLOSING,
            State.CLOSED,
        )

    def close(self) -> None:
        # The interface's close is synchronous; the WebSocket's is a handshake, so run it
        # in a task. wait_closed() waits for it; abort() cuts it short.
        if self._closing is None:
            self._closing = asyncio.get_running_loop().create_task(self._connection.close())

    async def wait_closed(self) -> None:
        await self._connection.wait_closed()
        if self._closing is not None:
            with contextlib.suppress(asyncio.CancelledError, ConnectionClosed, OSError):
                await self._closing

    def abort(self) -> None:
        self._connection.transport.abort()

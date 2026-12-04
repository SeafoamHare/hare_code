"""TCP server speaking newline-delimited JSON-RPC (docs/adr/0002-tcp-ndjson-transport.md).

Owns connections and framing only. It never looks inside a message: every complete
line goes to the Dispatcher, and whatever comes back is written out as one line.
"""

import asyncio
import contextlib
import logging

from hare_code.core.dispatch import Dispatcher
from hare_code.protocol.transport import DEFAULT_HOST, DEFAULT_PORT

log = logging.getLogger(__name__)


class SocketServer:
    def __init__(
        self, dispatcher: Dispatcher, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT
    ) -> None:
        self._dispatcher = dispatcher
        self._host = host
        self._port = port
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_connection, self._host, self._port)

    @property
    def port(self) -> int:
        """The bound port, which differs from the requested one when that was 0."""
        if self._server is None:
            raise RuntimeError("server not started")
        return int(self._server.sockets[0].getsockname()[1])

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        log.info("connection opened: %s", peer)
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    # No newline within the StreamReader limit: framing is lost, so drop the link.
                    log.warning("line from %s exceeds the read limit; closing", peer)
                    break
                if not line:
                    break  # EOF
                if not line.strip():
                    continue
                response = await self._dispatcher.handle_line(line)
                writer.write(response + b"\n")
                await writer.drain()
        except ConnectionError:
            log.info("connection lost: %s", peer)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            log.info("connection closed: %s", peer)

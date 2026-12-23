"""TCP server speaking newline-delimited JSON-RPC (docs/adr/0002-tcp-ndjson-transport.md),
and, after start_websocket, the same JSON-RPC over WebSocket (protocol.transport_ws).

Both listeners feed one loop (_serve) through LineReader / LineWriter, so a connection
behaves the same whatever carries it, and shutdown treats every connection alike.

Owns connections and framing only. It never looks inside a message: every complete
line goes to the Dispatcher, and whatever comes back is sent as one line (nothing, for a
notification). Each connection gets an EventForwarder, its only writer: replies and the
events its subscriptions bring share one queue, and when the connection ends the
forwarder ends its subscriptions. The next request is read once the one before is handled
(but for those the Dispatcher answers later) and that queue has room, so requests sent
faster than their replies are read wait in the socket.

One check comes before that: a connection must open with a JSON object. Any web page can
make the browser POST a text body to a local port, without asking and without being able
to read the answer. The HTTP headers would only be bad lines, each answered with an error,
and then the body's lines would run as requests. An HTTP request never starts with `{`, so
such a connection is closed after its first line. This is not authentication: any program
on this machine can still connect. A WebSocket connection gets the same check; what guards
it against web pages is the handshake.

A WebSocket handshake is checked before the connection is upgraded (core.auth.WsGate,
docs/adr/0008-websocket-and-token-auth.md): an Origin that is not allowed gets HTTP 403,
a missing or unknown token HTTP 401. Such a connection never reaches _serve, so the
Dispatcher, the forwarder and the tap never see it; it gets one line in the log. One that
gets in is known by its principal from then on (Peer).

Shutdown (`close`) is graceful: stop accepting, drop idle connections at once, let a
request already being handled finish and send its reply (up to `grace` seconds), then
cancel whatever is left.

A LineTap, if given, hears every connection open and close, and every line it reads or
writes, at the moment it happens: these two places are the only way in and out, so they
see every request, reply and pushed event. The server numbers its connections (c1, c2,
...) for it. hare-core's trace is the tap (core.trace.TraceTap); the server does not know.
"""

import asyncio
import functools
import itertools
import logging
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal, Protocol

from websockets.asyncio.server import Server as WsServer
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

from hare_code.core.auth import Identity, WsGate
from hare_code.core.dispatch import Dispatcher
from hare_code.core.forwarder import EventForwarder
from hare_code.protocol.transport import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    MAX_LINE_BYTES,
    LineReader,
    LineTooLong,
    LineWriter,
    TcpLineReader,
    TcpLineWriter,
)
from hare_code.protocol.transport_ws import SERVER_LOG, WsLineReader, WsLineWriter

log = logging.getLogger(__name__)

type Transport = Literal["tcp", "ws"]


@dataclass(frozen=True)
class Peer:
    """Who is on the other end of a connection.

    address: the client's (host, port), as the socket gives it.
    principal, owner: for WebSocket with tokens, which token it showed, and whose that is
    (core.auth); else None.
    """

    address: object
    transport: Transport
    principal: str | None = None
    owner: str | None = None

    def __str__(self) -> str:
        address = self.address
        if isinstance(address, tuple) and len(address) >= 2:
            address = f"{address[0]}:{address[1]}"
        text = f"{address}" if self.transport == "tcp" else f"ws {address}"
        if self.principal is None:
            return text
        if self.owner in (None, self.principal):  # a token without a name
            return f"{text} as {self.principal}"
        return f"{text} as {self.owner} ({self.principal})"


class LineTap(Protocol):
    """Hears the connections' traffic. Called inline, so each call must be quick and must
    not raise."""

    def opened(self, conn: str, peer: Peer) -> None: ...

    def line(self, conn: str, direction: Literal["in", "out"], line: bytes) -> None:
        """One line without its newline: "in" as read, "out" once written to the socket."""
        ...

    def closed(self, conn: str) -> None: ...


class _NullTap:
    def opened(self, conn: str, peer: Peer) -> None:
        pass

    def line(self, conn: str, direction: Literal["in", "out"], line: bytes) -> None:
        pass

    def closed(self, conn: str) -> None:
        pass


NULL_TAP: LineTap = _NullTap()


class SocketServer:
    def __init__(
        self,
        dispatcher: Dispatcher,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        tap: LineTap = NULL_TAP,
    ) -> None:
        self._dispatcher = dispatcher
        self._host = host
        self._port = port
        self._tap = tap
        self._conn_ids = itertools.count(1)
        self._server: asyncio.Server | None = None
        self._ws_server: WsServer | None = None
        self._gate = WsGate()
        # What the handshake found, for the handler that runs once it succeeded.
        self._admitted: weakref.WeakKeyDictionary[ServerConnection, Identity | None] = (
            weakref.WeakKeyDictionary()
        )
        self._closing = False
        # One task per connection; the busy ones are between reading a line and queuing its reply.
        self._connections: set[asyncio.Task[object]] = set()
        self._busy: set[asyncio.Task[object]] = set()

    async def start(self, prepare: Callable[[], Awaitable[None]] | None = None) -> None:
        """Bind and start accepting. Raises OSError (e.g. EADDRINUSE) if the address is taken.

        prepare runs between the two: once the address is ours, so no other hare-core is
        running here, and before anyone can connect. When it raises, nothing listens.
        """
        server = await asyncio.start_server(
            self._handle_connection,
            self._host,
            self._port,
            limit=MAX_LINE_BYTES,
            start_serving=False,
        )
        try:
            if prepare is not None:
                await prepare()
            await server.start_serving()
        except BaseException:
            server.close()
            raise
        self._server = server

    @property
    def port(self) -> int:
        """The bound port, which differs from the requested one when that was 0."""
        if self._server is None:
            raise RuntimeError("server not started")
        return int(self._server.sockets[0].getsockname()[1])

    async def start_websocket(self, host: str, port: int, gate: WsGate | None = None) -> None:
        """Also accept WebSocket connections on host:port; call after start().

        gate decides each handshake (core.auth). The default asks for no token and only
        refuses browsers (an Origin header): hare-core allows that on loopback only.

        Raises OSError (e.g. EADDRINUSE) if the address is taken. `websockets` pings every
        20 seconds, its default: a proxy in front (a Gateway) cuts a connection idle for
        longer than its own timeout (300 s for Envoy).
        """
        if self._server is None:
            raise RuntimeError("start() the TCP listener first")
        if gate is not None:
            self._gate = gate
        self._ws_server = await serve(
            self._handle_websocket,
            host,
            port,
            max_size=MAX_LINE_BYTES,
            process_request=self._check_handshake,
            logger=SERVER_LOG,
        )

    @property
    def ws_port(self) -> int | None:
        """The bound WebSocket port, or None when there is no WebSocket listener."""
        if self._ws_server is None:
            return None
        return int(self._ws_server.sockets[0].getsockname()[1])

    async def close(self, grace: float = 0.0) -> None:
        """Stop accepting, finish in-flight requests within `grace` seconds, close everything."""
        if self._server is None or self._closing:
            return
        self._closing = True
        await self._stop_accepting()
        self._server.close()
        if self._ws_server is not None:
            # Not close_connections: like TCP, an in-flight request gets its grace period.
            # The connections are closed below, through the same path as TCP's.
            self._ws_server.close(close_connections=False)

        for task in self._connections - self._busy:
            task.cancel()
        busy = set(self._busy)
        if busy:
            log.info("waiting for in-flight requests", extra={"count": len(busy), "grace_s": grace})
            _, unfinished = await asyncio.wait(busy, timeout=grace)
            if unfinished:
                log.warning(
                    "grace period over; cancelling requests", extra={"count": len(unfinished)}
                )
            for task in unfinished:
                task.cancel()
        if self._connections:
            await asyncio.gather(*self._connections, return_exceptions=True)
        await self._server.wait_closed()
        if self._ws_server is not None:
            await self._ws_server.wait_closed()

    async def _stop_accepting(self) -> None:
        """Stop taking connections off the listener, keeping the ones already taken.

        asyncio accepts a socket in one callback and builds its transport in a task that
        runs later. If `Server.close()` runs in between, building the transport fails
        (`Server._attach` asserts the server is open), asyncio swallows the error, and the
        socket is never closed: that client waits forever for EOF. So first stop reading
        the listening sockets (the selector loop accepts by watching them), then yield
        once. Tasks run in the order they were scheduled, so every transport already on
        its way attaches to the still-open server, and its handler later sees `_closing`.
        Connections still in the kernel's backlog are reset when the listener closes.
        """
        assert self._server is not None
        loop = asyncio.get_running_loop()
        # websockets' Server sits on an asyncio.Server too: the same race, the same fix.
        listening = [*self._server.sockets]
        if self._ws_server is not None:
            listening += self._ws_server.sockets
        for sock in listening:
            loop.remove_reader(sock.fileno())
        await asyncio.sleep(0)

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """asyncio's callback for each accepted TCP connection."""
        await self._serve(
            TcpLineReader(reader),
            TcpLineWriter(writer),
            Peer(writer.get_extra_info("peername"), "tcp"),
        )

    def _check_handshake(self, connection: ServerConnection, request: Request) -> Response | None:
        """websockets' process_request: None lets the handshake go on, a Response refuses it.

        Never logs or answers with the request's headers: Authorization holds the token.
        """
        verdict = self._gate.check(
            request.headers.get("Origin"), request.headers.get("Authorization")
        )
        if verdict.status is None:
            self._admitted[connection] = verdict.identity
            return None
        log.warning(
            "refused a WebSocket handshake from %s: %s",
            Peer(connection.remote_address, "ws"),
            verdict.reason,
            extra={"status": int(verdict.status)},
        )
        response = connection.respond(
            verdict.status, f"{verdict.status.phrase}: {verdict.reason}\n"
        )
        if verdict.status == HTTPStatus.UNAUTHORIZED:
            response.headers["WWW-Authenticate"] = 'Bearer realm="hare-core"'
        return response

    async def _handle_websocket(self, connection: ServerConnection) -> None:
        """websockets' handler for each connection whose handshake succeeded."""
        # No default: without an owner a connection may use every session, so one the gate
        # said nothing about must fail here.
        who = self._admitted.pop(connection)
        peer = (
            Peer(connection.remote_address, "ws")
            if who is None
            else Peer(connection.remote_address, "ws", who.principal, who.owner)
        )
        await self._serve(WsLineReader(connection), WsLineWriter(connection), peer)

    async def _serve(self, reader: LineReader, writer: LineWriter, peer: Peer) -> None:
        """Run one connection until it ends, whatever carries its lines."""
        task = asyncio.current_task()
        assert task is not None
        if self._closing:
            # Accepted just before close() stopped the listener.
            writer.close()
            return
        self._connections.add(task)
        conn = f"c{next(self._conn_ids)}"
        forwarder = EventForwarder(
            writer,
            peer=peer,
            name=conn,
            remote=peer.transport == "ws",
            owner=peer.owner,
            on_written=functools.partial(self._tap.line, conn, "out"),
        )
        log.info(
            "connection opened: %s",
            peer,
            extra={
                "conn": conn,
                "transport": peer.transport,
                "principal": peer.principal,
                "owner": peer.owner,
            },
        )
        self._tap.opened(conn, peer)
        opened = False  # has a first line that is a JSON object arrived?
        try:
            while not self._closing:
                await forwarder.wait_for_room()
                try:
                    line = await reader.read_line()
                except LineTooLong:
                    # Where the message ends is lost, so drop the link.
                    log.warning("line from %s exceeds the read limit; closing", peer)
                    break
                if line is None:
                    break  # EOF
                if not line.strip():
                    continue
                self._tap.line(conn, "in", line.rstrip(b"\r\n"))
                self._busy.add(task)
                try:
                    response = await self._dispatcher.handle_line(line, forwarder)
                    if response is not None:  # None: no reply (a notification), or a later one
                        forwarder.send_line(response)
                finally:
                    self._busy.discard(task)
                if not opened and not line.lstrip().startswith(b"{"):
                    log.warning("%s does not speak JSON-RPC; closing", peer)
                    break
                opened = True
        except OSError:  # a reset, or any other socket error while reading
            log.info("connection lost: %s", peer)
        finally:
            self._connections.discard(task)
            # Ends this connection's subscriptions and sends what is still queued.
            await forwarder.aclose()
            self._tap.closed(conn)
            log.info("connection closed: %s", peer, extra={"conn": conn})

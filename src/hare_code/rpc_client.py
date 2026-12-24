"""Client side of the agent connection: typed calls, and the events the agent pushes.

Shared by every client (the CLI and the TUI). One connection carries both answers to
our calls and events nobody asked for, in any order. So nothing reads in `call`: one
reader task per connection runs `_read_loop`, reads every line and routes it:

    response to a waiting call     -> that call's Future, found by id
    response to a call given up on -> dropped (it timed out or was cancelled)
    event notification             -> on_event, the handler given to connect()
    other notification             -> skipped (a newer agent may send kinds we do not know)
    anything else                  -> the connection is broken

    async with await RpcClient.connect(host, port, on_event=screen.on_agent_event) as client:
        started = await client.call(TurnStartCommand.METHOD, command, TurnStartResult)

on_event runs inside the reader: it must be quick and must not block, or the replies
queued behind it wait too. A slow consumer puts the event on its own queue.

Each way a call can fail raises its own ClientError subclass:

    connect fails / connection drops   AgentUnavailable
    handshake refused (401, 403)       AccessDenied    (WebSocket: the token or IP address)
    connect or reply times out         AgentTimeout
    reply breaks the protocol          ProtocolError   (bad line, unknown id, result shape)
    agent answered with an error       RpcCallError    (carries the JSON-RPC ErrorObject)
    request longer than one line       RequestTooLarge (never sent: the agent would hang up)

A timeout, a cancel or a request too large fails only that call: the connection stays
usable. A lost connection, or a line that breaks the protocol, fails every waiting call
and closes the connection; every later call raises AgentUnavailable: open a new one. An
RpcCallError or a result-shape ProtocolError leaves the connection usable.
"""

import asyncio
import contextlib
import itertools
import logging
import os
import ssl
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from types import TracebackType
from typing import Self

from pydantic import BaseModel, ValidationError

from hare_code.protocol.envelope import (
    ErrorObject,
    JsonRpcError,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
)
from hare_code.protocol.events import EventNotification, EventParams, parse_server_line
from hare_code.protocol.transport import (
    MAX_LINE_BYTES,
    LineReader,
    LineTooLong,
    LineWriter,
    WsEndpoint,
    as_line_reader,
    as_line_writer,
    check_agent_url,
)

log = logging.getLogger(__name__)

type EventHandler = Callable[[EventParams], None]
"""Must be quick and must not block: it runs in the connection's only reader."""


class ClientError(Exception):
    pass


class AgentUnavailable(ClientError):
    pass


class AgentTimeout(ClientError):
    pass


class AccessDenied(ClientError):
    """The WebSocket handshake was refused.

    HTTP 401 is hare-core's: the token. 403 is most likely the Gateway's: this IP address is
    not on its allow list (docs/adr/0012-hare-core-on-the-public-internet.md). hare-core
    answers 403 for an Origin it does not allow, but this client sends none.
    """


class ProtocolError(ClientError):
    pass


class RequestTooLarge(ClientError):
    """The request does not fit on a line (MAX_LINE_BYTES), so it was not sent."""


class RpcCallError(ClientError):
    def __init__(self, error: ErrorObject) -> None:
        super().__init__(f"{error.message} ({error.code})")
        self.error = error


def _refused(url: str, status: int, sent_token: bool) -> ClientError:
    """What to say when the agent answers the handshake with `status` instead of 101."""
    if status == HTTPStatus.UNAUTHORIZED:
        hint = (
            "it does not know this token"
            if sent_token
            else "it needs a token: set HARE_TOKEN or give --token-file"
        )
        return AccessDenied(f"the agent at {url} refused the connection (HTTP 401): {hint}")
    if status == HTTPStatus.FORBIDDEN:
        return AccessDenied(
            f"the agent at {url} refused the connection (HTTP 403): "
            "this machine's IP address may not be on its allow list"
        )
    return AgentUnavailable(
        f"cannot reach the agent at {url}: it answered HTTP {status}, not a WebSocket"
    )


def _tls_context(ca_file: Path | None) -> ssl.SSLContext:
    """Trust only ca_file's CA, or without one the system's CAs and certifi's.

    Some Pythons find no CAs on the system (python.org's on macOS, slim containers). CAs
    chosen with SSL_CERT_FILE or SSL_CERT_DIR are taken as they are, with none added.
    """
    context = ssl.create_default_context(cafile=ca_file)
    if ca_file is None and not (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")):
        import certifi  # only a wss:// connection needs it

        context.load_verify_locations(certifi.where())
    return context


class RpcClient:
    """One connection to the agent. Calls may overlap; each reply finds its call by id.

    Construct it inside a running event loop (connect() does): it starts its reader.
    reader and writer are the connection's two halves; asyncio streams are taken as TCP.
    """

    def __init__(
        self,
        reader: LineReader | asyncio.StreamReader,
        writer: LineWriter | asyncio.StreamWriter,
        *,
        on_event: EventHandler | None = None,
    ) -> None:
        self._reader = as_line_reader(reader)
        self._writer = as_line_writer(writer)
        self._on_event = on_event
        self._ids = itertools.count(1)
        self._last_id = 0  # the highest id sent: a reply above it answers nothing we asked
        # id -> (method, Future) for every call still waiting for its reply.
        self._pending: dict[int, tuple[str, asyncio.Future[JsonRpcResponse]]] = {}
        # How the connection broke, finishing "connection closed after it ...", or None.
        self._broken: str | None = None
        self._read_task = asyncio.get_running_loop().create_task(self._read_loop())

    @classmethod
    async def connect(
        cls,
        host: str,
        port: int,
        timeout: float = 5.0,
        *,
        on_event: EventHandler | None = None,
        ws: WsEndpoint | None = None,
    ) -> Self:
        """Connect over TCP to host:port, or, given ws (ws:// or wss://), over WebSocket.

        A url a client may not use (protocol.transport.check_agent_url) raises ValueError.
        """
        if ws is not None:
            return await cls._connect_websocket(ws, timeout, on_event)
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(host, port, limit=MAX_LINE_BYTES)
        except TimeoutError as exc:
            raise AgentTimeout(f"connecting to {host}:{port} timed out") from exc
        except OSError as exc:
            raise AgentUnavailable(
                f"cannot reach the agent at {host}:{port} (is hare-core running?)"
            ) from exc
        return cls(reader, writer, on_event=on_event)

    @classmethod
    async def _connect_websocket(
        cls, ws: WsEndpoint, timeout: float, on_event: EventHandler | None
    ) -> Self:
        url = check_agent_url(ws.url)
        # Imported here: only a WebSocket connection pays for importing websockets.
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidHandshake, InvalidStatus

        from hare_code.protocol.transport_ws import CLIENT_LOG, WsLineReader, WsLineWriter

        headers = {"Authorization": f"Bearer {ws.token}"} if ws.token else None
        # wss:// always gets a context (websockets refuses ssl=None for it); ws:// must get none.
        secure = urllib.parse.urlsplit(url).scheme == "wss"
        tls = _tls_context(ws.ca_file) if secure else None
        try:
            async with asyncio.timeout(timeout):
                # open_timeout=None: ours covers the TCP connect and the handshake together.
                # proxy=None: always straight to the agent, whatever HTTPS_PROXY says.
                connection = await connect(
                    url,
                    max_size=MAX_LINE_BYTES,
                    open_timeout=None,
                    proxy=None,
                    additional_headers=headers,
                    ssl=tls,
                    logger=CLIENT_LOG,
                )
        except TimeoutError as exc:
            raise AgentTimeout(f"connecting to {url} timed out") from exc
        except InvalidStatus as exc:
            raise _refused(url, exc.response.status_code, ws.token is not None) from exc
        except ssl.SSLCertVerificationError as exc:
            raise AgentUnavailable(
                f"cannot trust the agent at {url}: {exc.verify_message} "
                "(for a self-signed CA, give it with --ca-file)"
            ) from exc
        except (OSError, InvalidHandshake) as exc:
            raise AgentUnavailable(
                f"cannot reach the agent at {url} (is hare-core listening for WebSocket? "
                f"see HARE_WS_HOST): {exc}"
            ) from exc
        return cls(WsLineReader(connection), WsLineWriter(connection), on_event=on_event)

    async def call[R: BaseModel](
        self,
        method: str,
        params: BaseModel,
        result_model: type[R],
        timeout: float | None = 5.0,
    ) -> R:
        """timeout None: wait as long as the connection lasts."""
        if self._broken is not None:
            raise AgentUnavailable(
                f"{method}: connection closed after it {self._broken}; reconnect"
            )
        request_id = next(self._ids)
        request = JsonRpcRequest(
            jsonrpc="2.0",
            id=request_id,
            method=method,
            params=params.model_dump(mode="json", exclude_unset=True),
        )
        line = request.model_dump_json().encode()
        size = len(line) + 1  # with the newline that ends it on the wire
        if size > MAX_LINE_BYTES:
            # The agent cannot read such a line and would drop the connection.
            raise RequestTooLarge(
                f"{method}: the message is too long to send "
                f"({size} bytes; the limit is {MAX_LINE_BYTES})"
            )
        self._last_id = request_id
        # Registered before the request goes out: the reply may arrive before we await it.
        future: asyncio.Future[JsonRpcResponse] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = (method, future)
        try:
            async with asyncio.timeout(timeout):
                await self._send(method, request_id, line)
                response = await future
        except TimeoutError as exc:
            raise AgentTimeout(f"{method}: no reply within {timeout}s") from exc
        finally:
            # A reply that arrives after this is dropped by the reader: its id is not pending.
            self._pending.pop(request_id, None)

        if isinstance(response, JsonRpcError):
            raise RpcCallError(response.error)
        try:
            return result_model.model_validate(response.result)
        except ValidationError as exc:
            # Typically client and agent run different versions of the protocol.
            raise ProtocolError(f"{method}: result does not match {result_model.__name__}") from exc

    async def _send(self, method: str, request_id: int, line: bytes) -> None:
        # write_line queues the whole line before it waits, so overlapping calls never
        # interleave half lines.
        try:
            await self._writer.write_line(line)
        except OSError as exc:
            # Turned into AgentUnavailable here: a socket-level ETIMEDOUT is a TimeoutError,
            # and call() must not mistake it for its own timeout.
            self._pending.pop(request_id, None)
            self._fail(AgentUnavailable, "lost the connection")
            raise AgentUnavailable(f"{method}: connection lost") from exc

    async def _read_loop(self) -> None:
        """Read every line until the connection ends, routing each (see the module docstring)."""
        try:
            while True:
                try:
                    line = await self._reader.read_line()
                except (OSError, LineTooLong):
                    # OSError, not just ConnectionError: EHOSTUNREACH or a socket-level
                    # ETIMEDOUT is a broken connection too.
                    self._fail(AgentUnavailable, "lost the connection", "connection lost")
                    return
                if line is None:
                    self._fail(
                        AgentUnavailable, "was closed by the agent", "agent closed the connection"
                    )
                    return
                if line.strip() and not self._route(line):
                    return
        except Exception:
            # A bug here must not leave calls waiting forever.
            log.exception("reader failed")
            self._fail(ProtocolError, "failed to read a reply", "reader failed")

    def _route(self, line: bytes) -> bool:
        """Deliver one line. False when it broke the connection."""
        try:
            message = parse_server_line(line)
        except ValidationError:
            if _is_notification(line):
                log.warning("skipping a notification this client does not understand")
                return True
            self._fail(ProtocolError, "got a line that is not JSON-RPC", "reply is not JSON-RPC")
            return False

        if isinstance(message, EventNotification):
            self._deliver_event(message.params)
            return True

        request_id = message.id
        waiting = self._pending.pop(request_id, None) if isinstance(request_id, int) else None
        if waiting is not None:
            _, future = waiting
            if not future.done():
                future.set_result(message)
            return True
        if isinstance(request_id, int) and 1 <= request_id <= self._last_id:
            log.debug("dropping the late reply to call %d", request_id)
            return True
        self._fail(
            ProtocolError,
            "got a reply with the wrong id",
            f"reply id {request_id!r} was never sent",
        )
        return False

    def _deliver_event(self, params: EventParams) -> None:
        if self._on_event is None:
            log.debug("no event handler; dropping %s", params.event.type)
            return
        try:
            self._on_event(params)
        except Exception:
            # A broken display must not break the connection.
            log.exception("event handler failed", extra={"event": params.event.type})

    def _fail(self, error: type[ClientError], why: str, detail: str | None = None) -> None:
        """Mark the connection broken, fail every waiting call, close the socket.

        `why` finishes "connection closed after it ..." for later calls; `detail` is what
        the waiting calls are told, `why` when not given.
        """
        if self._broken is not None:
            return
        self._broken = why
        pending, self._pending = self._pending, {}
        for method, future in pending.values():
            if not future.done():
                future.set_exception(error(f"{method}: {detail or why}"))
        self._writer.close()

    async def wait_closed(self) -> str:
        """Return once the connection has ended, from either side; say how it ended.

        The answer finishes "the connection ...", e.g. "was closed by the agent". Someone
        waiting only for events (a turn's end) needs this: no call fails to tell them.
        Giving up on the wait (a cancel or a timeout) leaves the connection as it is.
        """
        await asyncio.wait({self._read_task})
        return self._broken or "ended"

    async def close(self) -> None:
        """Fail any waiting call, stop the reader, close the connection. Safe to repeat."""
        self._fail(AgentUnavailable, "was closed by this client", "client closed the connection")
        self._read_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._read_task
        with contextlib.suppress(ConnectionError):
            await self._writer.wait_closed()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


def _is_notification(line: bytes) -> bool:
    try:
        JsonRpcNotification.model_validate_json(line)
    except ValidationError:
        return False
    return True

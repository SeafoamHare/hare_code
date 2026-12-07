"""Client side of the agent connection: send a typed command, get a typed result back.

Shared by every client (CLI now, TUI later). Mirrors the agent's error layering, but
from the caller's side: each way a call can fail raises its own ClientError subclass.

    connect fails / connection drops   AgentUnavailable
    connect or reply times out         AgentTimeout
    reply breaks the protocol          ProtocolError   (bad JSON, wrong id, result shape)
    agent answered with an error       RpcCallError    (carries the JSON-RPC ErrorObject)

After a timeout, a cancellation, a lost connection or an out-of-sync reply, the client
closes the connection and every later call raises AgentUnavailable: open a new one.
An RpcCallError or a result-shape ProtocolError leaves the connection usable.
"""

import asyncio
import contextlib
import itertools
from types import TracebackType
from typing import Self

from pydantic import BaseModel, ValidationError

from hare_code.protocol.envelope import ErrorObject, JsonRpcError, JsonRpcRequest, parse_response
from hare_code.protocol.transport import MAX_LINE_BYTES


class ClientError(Exception):
    pass


class AgentUnavailable(ClientError):
    pass


class AgentTimeout(ClientError):
    pass


class ProtocolError(ClientError):
    pass


class RpcCallError(ClientError):
    def __init__(self, error: ErrorObject) -> None:
        super().__init__(f"{error.message} ({error.code})")
        self.error = error


class RpcClient:
    """One connection to the agent. Calls are sent one at a time, in order (ADR 0002)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        # Why the connection can no longer be trusted, or None while it can.
        self._broken: str | None = None

    def _abandon(self, reason: str) -> None:
        """Close the connection: replies can no longer be matched to calls.

        A call that gave up before its reply arrived leaves that reply in the stream, and
        the next call would read it as its own. Closing turns every later call into a
        clear AgentUnavailable instead of an endless run of wrong-id ProtocolErrors.
        """
        self._broken = reason
        self._writer.close()

    @classmethod
    async def connect(cls, host: str, port: int, timeout: float = 5.0) -> Self:
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(host, port, limit=MAX_LINE_BYTES)
        except TimeoutError as exc:
            raise AgentTimeout(f"connecting to {host}:{port} timed out") from exc
        except OSError as exc:
            raise AgentUnavailable(
                f"cannot reach the agent at {host}:{port} (is hare-core running?)"
            ) from exc
        return cls(reader, writer)

    async def call[R: BaseModel](
        self, method: str, params: BaseModel, result_model: type[R], timeout: float = 5.0
    ) -> R:
        async with self._lock:
            if self._broken is not None:
                raise AgentUnavailable(
                    f"{method}: connection closed after an earlier call {self._broken}; reconnect"
                )
            request_id = next(self._ids)
            request = JsonRpcRequest(
                jsonrpc="2.0", id=request_id, method=method, params=params.model_dump(mode="json")
            )
            try:
                async with asyncio.timeout(timeout):
                    line = await self._send_and_receive(request)
            except TimeoutError as exc:
                self._abandon("timed out")
                raise AgentTimeout(f"{method}: no reply within {timeout}s") from exc
            except BaseException:
                # Cancelled, or the connection broke: a reply may still be on its way.
                self._abandon("was cancelled or lost the connection")
                raise

            # Checked under the lock: once the reply stream is out of sync, no other
            # call may slip in and read from it.
            try:
                response = parse_response(line)
            except ValidationError as exc:
                self._abandon("got a reply that is not JSON-RPC")
                raise ProtocolError(f"{method}: reply is not a JSON-RPC response") from exc
            if response.id != request_id:
                self._abandon("got a reply with the wrong id")
                raise ProtocolError(f"{method}: reply id {response.id!r}, expected {request_id!r}")

        if isinstance(response, JsonRpcError):
            raise RpcCallError(response.error)
        try:
            return result_model.model_validate(response.result)
        except ValidationError as exc:
            # Typically client and agent run different versions of the protocol.
            raise ProtocolError(f"{method}: result does not match {result_model.__name__}") from exc

    async def _send_and_receive(self, request: JsonRpcRequest) -> bytes:
        try:
            self._writer.write(request.model_dump_json().encode() + b"\n")
            await self._writer.drain()
            line = await self._reader.readline()
        except (OSError, ValueError) as exc:
            # OSError, not just ConnectionError: EHOSTUNREACH or a socket-level ETIMEDOUT
            # (a TimeoutError) is a broken connection too, not the call's own timeout.
            raise AgentUnavailable(f"{request.method}: connection lost") from exc
        if not line:
            raise AgentUnavailable(f"{request.method}: agent closed the connection")
        return line

    async def close(self) -> None:
        self._writer.close()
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

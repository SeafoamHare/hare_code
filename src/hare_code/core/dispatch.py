"""Dispatch table and error layering: one raw line in, at most one response out.

Each layer has its own error code, checked in this order:

    1. bytes  -> JSON             PARSE_ERROR       -32700
    2. JSON   -> JsonRpcRequest   INVALID_REQUEST   -32600
    3. method -> route            METHOD_NOT_FOUND  -32601
    4. params -> params model     INVALID_PARAMS    -32602
    5. handler runs, result dumps RpcError's code, otherwise INTERNAL_ERROR -32603

Layers 1 and 2 share one pydantic call. Layers 4 and 5 get separate try blocks on
purpose: a ValidationError raised *inside* a handler is a bug in the agent
(INTERNAL_ERROR), not bad params from the caller.

A well-formed message without `id` is a notification: layers 3 to 5 run as usual, but
JSON-RPC 2.0 forbids any reply, so nothing comes back, not even an error; failures are
logged. A message without `id` that is otherwise invalid still gets INVALID_REQUEST.

A route registered with `waits` may take long (turn.start, while a sandbox starts). Its
message is handled apart, so that the connection's next one, a turn.cancel, is not kept
waiting: handle_line returns None, and Connection.answer_later sends the reply once there is
one. JSON-RPC pairs replies with requests by id, not by their order.

Every handler also gets the Connection the line came in on, so that a subscribe can
send that connection events; the others ignore it.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, JsonValue, ValidationError

from hare_code.agent.events import Record
from hare_code.protocol.envelope import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    JsonRpcSuccess,
    RequestId,
    make_error,
)
from hare_code.protocol.events import EventParams

log = logging.getLogger(__name__)


class Connection(Protocol):
    """What a handler may do with the connection a message came in on.

    core.forwarder.EventForwarder is the real one: the server makes one per connection.
    """

    @property
    def name(self) -> str:
        """The connection's name in logs and traces ("c3"); approval.resolved's `by`."""
        ...

    @property
    def remote(self) -> bool:
        """It came in over WebSocket, so its requests are capped (ADR 0010)."""
        ...

    @property
    def owner(self) -> str | None:
        """Whose token it showed: it may use that owner's sessions only (ADR 0014). None: it
        showed none, being local, and may use every session."""
        ...

    def follow(self, session_id: str) -> Callable[[Record], None]:
        """An EventBus handler that sends that session's records to this connection."""
        ...

    def send_event(self, params: EventParams) -> None:
        """Send one event that is already in its wire form (the overview's)."""
        ...

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        """Keep a subscription until the connection ends (a key again replaces it)."""
        ...

    def drop_subscription(self, key: str) -> bool:
        """End one subscription now; False when there was none."""
        ...

    def answer_later(self, reply: Coroutine[Any, Any, JsonRpcResponse | None]) -> None:
        """Run `reply` up to its first wait now and the rest by itself, then send what it
        returns, unless that is None or the connection has ended."""
        ...


type Handler[P: BaseModel, R: BaseModel] = Callable[[P, Connection], Awaitable[R]]


class RpcError(Exception):
    """Raised by a handler to answer with a specific JSON-RPC error."""

    def __init__(self, code: int, message: str, data: JsonValue = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True, slots=True)
class Route[P: BaseModel, R: BaseModel]:
    params_model: type[P]
    handler: Handler[P, R]
    waits: bool = False


class DispatchTable:
    """method name -> (params model, handler)."""

    def __init__(self) -> None:
        self._routes: dict[str, Route[Any, Any]] = {}

    def register[P: BaseModel, R: BaseModel](
        self,
        method: str,
        params_model: type[P],
        handler: Handler[P, R],
        *,
        waits: bool = False,
    ) -> None:
        """waits: the handler may take long, so the connection goes on without it."""
        if method in self._routes:
            raise ValueError(f"method already registered: {method}")
        self._routes[method] = Route(params_model, handler, waits)

    def lookup(self, method: str) -> Route[Any, Any] | None:
        return self._routes.get(method)

    def methods(self) -> frozenset[str]:
        return frozenset(self._routes)


class Dispatcher:
    def __init__(self, table: DispatchTable) -> None:
        self._table = table

    async def handle_line(self, line: bytes, connection: Connection) -> bytes | None:
        """The response line to send back, or None when nothing is to be sent: a
        notification, or a request whose reply comes later."""
        response = await self.handle(line, connection)
        return None if response is None else response.model_dump_json().encode()

    async def handle(self, line: bytes, connection: Connection) -> JsonRpcResponse | None:
        # Layers 1 and 2: pydantic parses and validates in one call; the error type splits them.
        try:
            request = JsonRpcRequest.model_validate_json(line)
        except ValidationError as exc:
            if any(err["type"] == "json_invalid" for err in exc.errors()):
                return make_error(None, PARSE_ERROR, "Parse error")
            notification = _as_notification(line)
            if notification is None:
                return make_error(
                    _salvage_id(line), INVALID_REQUEST, "Invalid Request", _details(exc)
                )
            running = self._notify(notification, connection)
            if self._waits(notification.method):
                connection.answer_later(running)
            else:
                await running
            return None

        answering = self._answer(request, connection)
        if self._waits(request.method):
            connection.answer_later(answering)
            return None
        return await answering

    def _waits(self, method: str) -> bool:
        route = self._table.lookup(method)
        return route is not None and route.waits

    async def _answer(self, request: JsonRpcRequest, connection: Connection) -> JsonRpcResponse:
        try:
            result = await self._call(request.method, request.params, connection)
        except RpcError as exc:
            return make_error(request.id, exc.code, exc.message, exc.data)
        return JsonRpcSuccess(jsonrpc="2.0", id=request.id, result=result)

    async def _notify(self, notification: JsonRpcNotification, connection: Connection) -> None:
        """Run a notification. JSON-RPC 2.0 forbids any reply, so a failure only reaches the log."""
        try:
            await self._call(notification.method, notification.params, connection)
        except RpcError as exc:
            log.warning(
                "notification %s failed: %s",
                notification.method,
                exc.message,
                extra={"code": exc.code},
            )

    async def _call(
        self,
        method: str,
        raw_params: dict[str, JsonValue] | list[JsonValue],
        connection: Connection,
    ) -> JsonValue:
        """Layers 3 to 5, shared by requests and notifications.

        Returns the result already dumped to JSON values. Every failure is raised as an
        RpcError carrying its layer's code.
        """
        # Layer 3
        route = self._table.lookup(method)
        if route is None:
            raise RpcError(METHOD_NOT_FOUND, "Method not found", {"method": method})

        # Layer 4
        try:
            params = route.params_model.model_validate(raw_params)
        except ValidationError as exc:
            raise RpcError(INVALID_PARAMS, "Invalid params", _details(exc)) from exc

        # Layer 5: running the handler and turning its result into JSON. Serializing can
        # fail too (e.g. non-UTF-8 bytes); that is the agent's bug just like a crash.
        try:
            result = await route.handler(params, connection)
            dumped: JsonValue = result.model_dump(mode="json")
            return dumped
        except RpcError:
            raise
        except Exception as exc:
            # Full traceback goes to the agent's log; the caller only learns that it failed.
            log.exception("handler for %s failed", method)
            raise RpcError(INTERNAL_ERROR, "Internal error") from exc


def _as_notification(line: bytes) -> JsonRpcNotification | None:
    """The message as a notification if it is a well-formed one (no `id` member), else None."""
    try:
        return JsonRpcNotification.model_validate_json(line)
    except ValidationError:
        return None


def _salvage_id(line: bytes) -> RequestId | None:
    """Echo back the caller's id when the request is invalid but its id is readable."""
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    candidate = obj.get("id")
    # bool is a subclass of int, but JSON true/false is not a valid JSON-RPC id.
    if isinstance(candidate, bool):
        return None
    if isinstance(candidate, str | int):
        return candidate
    return None


def _details(exc: ValidationError) -> JsonValue:
    """Which fields failed and why, without echoing the caller's input back."""
    return [{"loc": list(err["loc"]), "msg": err["msg"]} for err in exc.errors()]

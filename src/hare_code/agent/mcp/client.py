"""McpClient: one MCP server, run as a child process and spoken to over stdio.

docs/design/mcp.md 4 explains each choice.

    client = McpClient("github", "npx", ["-y", "@modelcontextprotocol/server-github"],
                       env={"GITHUB_PERSONAL_ACCESS_TOKEN": token},
                       log_file=log_dir / "mcp-github.log")
    info = await client.start()                  # McpError: it did not start
    listing = await client.list_tools()          # Listing: the tools, and those left out
    result = await client.call_tool("search_code", {"q": "x"})   # the result object, as sent
    await client.aclose()

- Version 2025-11-25, with its initialize handshake. A server that answers with another
  version hare knows is used as it is; one hare does not know is stopped.
- One JSON-RPC message a line, each at most MAX_LINE bytes. A line that is not JSON is
  logged and skipped; a longer one stops the server, since the stream is then lost.
- stderr is the server's own log: it goes to `log_file`, or nowhere.
- The server runs in a session of its own: the terminal's Ctrl+C, which stops a turn of
  `hare chat --local`, never reaches it, and closing it ends everything it started.
- A cancelled request (the turn was cancelled, the call timed out) sends
  notifications/cancelled. An answer that comes later is ignored.
- A server that stops is started again by the next request that needs it, at most
  `max_restarts` times; a request it was answering fails with ServerExited.
- hare declares no client capability. The server's requests get: ping an empty result,
  anything else METHOD_NOT_FOUND.
- Its environment is the one bash gets (PASSED_ENV and LC_*) plus `env`: hare's own
  secrets, NVIDIA_API_KEY included, never reach a server.
"""

import asyncio
import contextlib
import itertools
import json
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

from hare_code.agent.tools.shell import PASSED_ENV

log = logging.getLogger(__name__)

# What hare tells a server it is; read here, since agent imports nothing else of hare_code.
CLIENT_VERSION = version("hare-code")
PROTOCOL_VERSION = "2025-11-25"
# For what hare uses (initialize, tools/list, tools/call) these do not differ.
SUPPORTED_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", PROTOCOL_VERSION})
MAX_LINE = 4 * 1024 * 1024
MAX_TOOLS = 1000
MAX_PAGES = 100  # of tools/list, so a server whose cursor never ends cannot keep hare waiting
STARTUP_TIMEOUT_S = 30.0
CLOSE_GRACE_S = 2.0
MAX_RESTARTS = 3
END_WAIT_S = 1.0  # after its output closed, how long to wait for its exit code
METHOD_NOT_FOUND = -32601
SHOWN_LINE_CHARS = 200  # of a line that was not JSON, in the log


class McpError(Exception):
    """The server cannot be used, or did not do what it was asked; the message says which
    server and why, and can be shown to the model."""


class ServerError(McpError):
    """The server answered a request with a JSON-RPC error (an unknown tool, bad arguments)."""

    def __init__(self, server: str, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"MCP server {server}: {message}")
        self.code = code
        self.data = data


class ServerExited(McpError):
    """The server stopped before it answered: it exited, or hare stopped it."""


class ProtocolError(McpError):
    """The server sent something MCP does not allow, such as a result that is not an object."""


@dataclass(frozen=True, slots=True)
class ServerInfo:
    """What the server said about itself in its answer to initialize."""

    protocol_version: str
    name: str | None = None
    version: str | None = None
    instructions: str | None = None
    list_changed: bool = False  # capabilities.tools.listChanged


@dataclass(frozen=True, slots=True)
class ListedTool:
    """A tool as tools/list gave it. input_schema is not checked here: the adapter does."""

    name: str
    input_schema: Any
    title: str | None = None
    description: str | None = None
    annotations: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Listing:
    tools: tuple[ListedTool, ...]
    skipped: tuple[str, ...] = ()  # "<name>: <why>", and a line for tools past MAX_TOOLS


def server_environment(
    extra: Mapping[str, str], environ: Mapping[str, str] = os.environ
) -> dict[str, str]:
    """What a server runs with: bash's allowlist of hare's environment, then `extra`."""
    picked = {
        name: value
        for name, value in environ.items()
        if name in PASSED_ENV or name.startswith("LC_")
    }
    return {**picked, **extra}


class McpClient:
    """One server, from start to close. Not thread-safe: use it from one event loop."""

    def __init__(
        self,
        name: str,
        command: str,
        args: Sequence[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        log_file: Path | None = None,
        on_list_changed: Callable[[], None] | None = None,
        startup_timeout_s: float = STARTUP_TIMEOUT_S,
        close_grace_s: float = CLOSE_GRACE_S,
        max_restarts: int = MAX_RESTARTS,
    ) -> None:
        self.name = name
        self._command = command
        self._args = tuple(args)
        self._env = server_environment(env or {})
        self._cwd = cwd
        self._log_file = log_file
        self._on_list_changed = on_list_changed
        self._startup_timeout_s = startup_timeout_s
        self._close_grace_s = close_grace_s
        self._max_restarts = max_restarts
        self._connection: _Connection | None = None
        self._info: ServerInfo | None = None
        self._restarts = 0
        self._closed = False
        self._lock = asyncio.Lock()

    @property
    def info(self) -> ServerInfo | None:
        """What the server said about itself when it last started; None before that."""
        return self._info

    @property
    def pid(self) -> int | None:
        """The server's process (and process group) while it runs; None otherwise."""
        connection = self._connection
        return connection.pid if connection is not None and connection.alive else None

    async def start(self) -> ServerInfo:
        """Start the server and shake hands; McpError when it does not start."""
        async with self._lock:
            if self._connection is not None or self._closed:
                raise RuntimeError(f"MCP server {self.name} was already started")
            return await self._open()

    async def list_tools(self) -> Listing:
        """Every page of tools/list, up to MAX_TOOLS tools."""
        connection = await self._ready()
        tools: list[ListedTool] = []
        skipped: list[str] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {} if cursor is None else {"cursor": cursor}
            result = await connection.request("tools/list", params)
            entries = result.get("tools") if isinstance(result, dict) else None
            if not isinstance(entries, list):
                raise ProtocolError(f"MCP server {self.name}: tools/list did not answer a list")
            for entry in entries:
                if len(tools) == MAX_TOOLS:
                    skipped.append(f"tools after the first {MAX_TOOLS}: not loaded")
                    return Listing(tuple(tools), tuple(skipped))
                listed = _listed(entry)
                if isinstance(listed, str):
                    skipped.append(listed)
                else:
                    tools.append(listed)
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return Listing(tuple(tools), tuple(skipped))
        skipped.append(f"tools after {MAX_PAGES} pages: not loaded")
        return Listing(tuple(tools), tuple(skipped))

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The result of tools/call as the server sent it; the adapter reads it.

        ServerError: it answered with an error. ServerExited: it stopped first.
        """
        connection = await self._ready()
        params = {"name": name, "arguments": dict(arguments)}
        result = await connection.request("tools/call", params)
        if not isinstance(result, dict):
            raise ProtocolError(f"MCP server {self.name}: tools/call did not answer an object")
        return result

    async def aclose(self) -> None:
        """Stop the server: close its stdin, then SIGTERM, then SIGKILL (close_grace_s each)."""
        self._closed = True
        connection = self._connection
        if connection is not None:
            await connection.aclose(self._close_grace_s)

    async def _ready(self) -> "_Connection":
        """The running connection; a server that stopped is started again, up to max_restarts."""
        async with self._lock:
            if self._closed:
                raise McpError(f"MCP server {self.name} is closed")
            connection = self._connection
            if connection is None:
                raise RuntimeError(f"MCP server {self.name} was not started")
            if connection.alive:
                return connection
            if self._restarts >= self._max_restarts:
                raise McpError(
                    f"MCP server {self.name} is not running: it stopped {self._restarts + 1} "
                    f"times, and hare starts it again at most {self._max_restarts} times"
                )
            self._restarts += 1
            log.warning(
                "mcp server restarting",
                extra={"server": self.name, "restart": self._restarts, "why": connection.ended},
            )
            await connection.aclose(self._close_grace_s)  # whatever it left behind
            try:
                await self._open()
            except McpError as exc:
                raise McpError(f"{connection.ended}, and it did not start again: {exc}") from exc
            assert self._connection is not None
            return self._connection

    async def _open(self) -> ServerInfo:
        connection = await _spawn(
            self.name,
            self._command,
            self._args,
            self._env,
            self._cwd,
            self._log_file,
            self._on_list_changed,
        )
        try:
            async with asyncio.timeout(self._startup_timeout_s):
                info = await _handshake(self.name, connection)
        except BaseException as exc:
            await connection.aclose(self._close_grace_s)
            if isinstance(exc, TimeoutError):
                raise McpError(
                    f"MCP server {self.name} did not answer initialize within "
                    f"{self._startup_timeout_s:g}s"
                ) from exc
            raise
        self._connection, self._info = connection, info
        log.info(
            "mcp server started",
            extra={
                "server": self.name,
                "pid": connection.pid,
                "protocol": info.protocol_version,
                "server_name": info.name,
                "server_version": info.version,
            },
        )
        return info


async def _spawn(
    name: str,
    command: str,
    args: Sequence[str],
    env: Mapping[str, str],
    cwd: Path | None,
    log_file: Path | None,
    on_list_changed: Callable[[], None] | None,
) -> "_Connection":
    if cwd is not None and not cwd.is_dir():
        raise McpError(f"MCP server {name}: cwd is not a directory: {cwd}")
    try:
        with contextlib.ExitStack() as stack:
            stderr: Any = subprocess.DEVNULL
            if log_file is not None:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                stderr = stack.enter_context(log_file.open("ab"))  # the child keeps its own copy
            process = await asyncio.create_subprocess_exec(
                command,
                *args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                env=dict(env),
                cwd=cwd,
                limit=MAX_LINE,
                start_new_session=True,
            )
    except FileNotFoundError as exc:
        raise McpError(f"MCP server {name}: command not found: {command}") from exc
    except OSError as exc:
        raise McpError(f"MCP server {name}: cannot start {command}: {exc}") from exc
    return _Connection(name, process, on_list_changed)


async def _handshake(name: str, connection: "_Connection") -> ServerInfo:
    params = {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "hare", "version": CLIENT_VERSION},
    }
    result = await connection.request("initialize", params)
    if not isinstance(result, dict):
        raise ProtocolError(f"MCP server {name}: initialize did not answer an object")
    version = result.get("protocolVersion")
    if not isinstance(version, str) or version not in SUPPORTED_VERSIONS:
        known = ", ".join(sorted(SUPPORTED_VERSIONS))
        raise McpError(f"MCP server {name} speaks MCP {version!r}; hare speaks {known}")
    server = result.get("serverInfo")
    server = server if isinstance(server, dict) else {}
    capabilities = result.get("capabilities")
    tools = capabilities.get("tools") if isinstance(capabilities, dict) else None
    await connection.notify("notifications/initialized")
    return ServerInfo(
        protocol_version=version,
        name=_text(server.get("name")),
        version=_text(server.get("version")),
        instructions=_text(result.get("instructions")),
        list_changed=isinstance(tools, dict) and tools.get("listChanged") is True,
    )


class _Connection:
    """One run of the server process: the requests waiting for it, and what it sends."""

    def __init__(
        self,
        server: str,
        process: asyncio.subprocess.Process,
        on_list_changed: Callable[[], None] | None,
    ) -> None:
        self._server = server
        self._process = process
        self._on_list_changed = on_list_changed
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.ended: str | None = None
        """Why it no longer answers ("MCP server x exited (code 1)"); None while it does."""
        self._reading = asyncio.create_task(self._read(), name=f"mcp-{server}-read")

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def alive(self) -> bool:
        return self.ended is None

    async def request(self, method: str, params: Mapping[str, Any]) -> Any:
        if self.ended is not None:
            raise ServerExited(self.ended)
        request_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}
            )
            return await future
        except asyncio.CancelledError:
            # Cancelling this task cancels the future it waits on: an answer that came in
            # time leaves it done but not cancelled.
            if future.cancelled() or not future.done():
                cancelled = {"requestId": request_id, "reason": "cancelled or timed out"}
                self._write(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": cancelled}
                )
            raise
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        await self._send(message)

    async def aclose(self, grace_s: float) -> None:
        """Close stdin; SIGTERM the group after grace_s; SIGKILL whatever is left after another.

        The SIGKILL is in `finally` and does not await, so cancelling the wait still sends it.
        """
        self._end(f"MCP server {self._server} was closed")
        stdin = self._process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()
        pgid = self._process.pid
        try:
            if not await _exits_within(self._process, grace_s):
                _signal(pgid, signal.SIGTERM)
                await _exits_within(self._process, grace_s)
        finally:
            _signal(pgid, signal.SIGKILL)  # the server, or what it started and left
        await asyncio.wait({self._reading}, timeout=END_WAIT_S)
        self._reading.cancel()

    async def _send(self, message: Mapping[str, Any]) -> None:
        self._write(message)
        stdin = self._process.stdin
        assert stdin is not None
        try:
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ServerExited(self.ended or f"MCP server {self._server} closed its input") from exc

    def _write(self, message: Mapping[str, Any]) -> None:
        """Write one line without waiting: json.dumps escapes every newline inside it."""
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            return
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        stdin.write(line.encode("utf-8"))

    async def _read(self) -> None:
        stdout = self._process.stdout
        assert stdout is not None
        why: str | None = None
        try:
            while True:
                try:
                    line = await stdout.readline()
                except ValueError:  # longer than MAX_LINE: what follows cannot be framed
                    why = (
                        f"MCP server {self._server} sent a line over {MAX_LINE} bytes "
                        "and was stopped"
                    )
                    _signal(self._process.pid, signal.SIGKILL)
                    break
                if not line:
                    break
                self._receive(line)
        finally:
            if self.ended is None and why is None:
                why = await self._exit_status()
            self._end(why or f"MCP server {self._server} stopped")

    async def _exit_status(self) -> str:
        """Why the output closed: how the process ended, or that it closed it and lives on."""
        if not await _exits_within(self._process, END_WAIT_S):
            _signal(self._process.pid, signal.SIGKILL)
            return f"MCP server {self._server} closed its output and was stopped"
        code = self._process.returncode
        assert code is not None
        how = f"code {code}" if code >= 0 else f"signal {-code}"
        return f"MCP server {self._server} exited ({how})"

    def _end(self, why: str) -> None:
        """From now on it answers nothing: fail every request still waiting."""
        if self.ended is not None:
            return
        self.ended = why
        if not why.endswith("was closed"):
            log.warning("mcp server stopped", extra={"server": self._server, "why": why})
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ServerExited(why))

    def _receive(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            shown = line[:SHOWN_LINE_CHARS].decode("utf-8", "replace").rstrip()
            log.warning("mcp line is not JSON", extra={"server": self._server, "line": shown})
            return
        if not isinstance(message, dict):
            log.warning("mcp message is not an object", extra={"server": self._server})
            return
        method = message.get("method")
        if isinstance(method, str):
            if "id" in message:
                self._answer(message["id"], method)
            elif method == "notifications/tools/list_changed" and self._on_list_changed:
                try:
                    self._on_list_changed()
                except Exception:
                    log.exception("mcp list_changed handler failed", extra={"server": self._server})
            return  # other notifications (progress, logging) are not used
        request_id = message.get("id")
        future = self._pending.get(request_id) if type(request_id) is int else None
        if future is None or future.done():
            extra = {"server": self._server, "id": request_id}
            log.debug("mcp answer nobody waits for", extra=extra)
            return
        if "result" in message:
            future.set_result(message["result"])
        else:
            future.set_exception(self._error(message.get("error")))

    def _error(self, error: Any) -> McpError:
        if not isinstance(error, dict):
            return ProtocolError(f"MCP server {self._server} answered with no result and no error")
        code = error.get("code")
        text = error.get("message")
        return ServerError(
            self._server,
            code if type(code) is int else 0,
            text if isinstance(text, str) else "an error with no message",
            error.get("data"),
        )

    def _answer(self, request_id: Any, method: str) -> None:
        """Answer a request from the server: hare declares no capability but ping."""
        if method == "ping":
            self._write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            return
        error = {"code": METHOD_NOT_FOUND, "message": f"hare does not support {method}"}
        self._write({"jsonrpc": "2.0", "id": request_id, "error": error})


def _listed(entry: Any) -> ListedTool | str:
    """A tool from tools/list, or why it was left out ("<name>: <why>")."""
    if not isinstance(entry, dict):
        return "?: not an object"
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return "?: no name"
    if "inputSchema" not in entry:
        return f"{name}: no inputSchema"
    annotations = entry.get("annotations")
    return ListedTool(
        name=name,
        input_schema=entry["inputSchema"],
        title=_text(entry.get("title")),
        description=_text(entry.get("description")),
        annotations=annotations if isinstance(annotations, dict) else {},
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


async def _exits_within(process: asyncio.subprocess.Process, seconds: float) -> bool:
    try:
        await asyncio.wait_for(process.wait(), seconds)
    except TimeoutError:
        return False
    return True


def _signal(pgid: int, sig: signal.Signals) -> bool:
    """Send sig to the group; False when it has no process left."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True

"""McpHub: every MCP server of one process, on a thread and event loop of its own.

docs/design/mcp.md 6 explains each choice.

    hub = McpHub(servers, log_dir=config.log_dir)   # servers: agent_setup.load_mcp_config
    hub.start()                       # blocks until each has started or failed
    snapshot = hub.snapshot(rules)    # a new session's MCP tools, and how each server is
    ...                               # the tools call hub.call, from any event loop
    hub.close()

- One hub for the whole process, shared by every session: a server is the user's, not a
  workspace's, and one that takes seconds to start should not cost every session that.
- Its own thread and event loop: a server's pipes belong to the loop that started it,
  and `hare chat --local` runs each turn in an asyncio.run of its own. A call from a
  session's loop is sent over (run_coroutine_threadsafe) and waited for there
  (wrap_future); cancelling that wait cancels the call, so the server is told.
- A server that does not start is left out, with why (ServerStatus.error); the others are
  not held up by it.
- The tools a session gets are fixed when it starts (snapshot). notifications/
  tools/list_changed has the hub list the server's tools again, for the sessions that
  start after.
"""

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from hare_code.agent.events import McpLoaded, McpServer
from hare_code.agent.mcp.adapter import Adapted, McpArgs, adapt, hare_name
from hare_code.agent.mcp.client import (
    CLOSE_GRACE_S,
    STARTUP_TIMEOUT_S,
    McpClient,
    McpError,
    ServerInfo,
)
from hare_code.agent.mcp.servers import ServerConfig
from hare_code.agent.policy import Rule
from hare_code.agent.tools.base import Tool

log = logging.getLogger(__name__)

CLOSE_TIMEOUT_S = 10.0  # for every server to close; each takes at most 2 grace periods
THREAD_NAME = "hare-mcp"


@dataclass(frozen=True, slots=True)
class ServerStatus:
    """How one server is, as a session that starts now sees it.

    tools: the names the session's model gets. skipped: "<the server's name for the
    tool>: <why>", for those it does not. error: why the server is not running.
    """

    name: str
    status: Literal["ready", "error"]
    protocol_version: str | None = None
    server: str | None = None  # what it calls itself: "github-mcp 1.2.0"
    tools: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class McpSnapshot:
    """A new session's MCP tools, by server name and then tool name, and every server."""

    tools: tuple[Tool[McpArgs], ...] = ()
    servers: tuple[ServerStatus, ...] = ()

    def event(self) -> McpLoaded | None:
        """mcp.loaded for the session that gets these; None when no server is set up."""
        if not self.servers:
            return None
        return McpLoaded(
            servers=tuple(
                McpServer(
                    name=s.name,
                    status=s.status,
                    protocol_version=s.protocol_version,
                    server=s.server,
                    tools=s.tools,
                    skipped=s.skipped,
                    error=s.error,
                )
                for s in self.servers
            )
        )


@dataclass(slots=True)
class _Server:
    config: ServerConfig
    client: McpClient | None = None
    info: ServerInfo | None = None
    adapted: Adapted | None = None
    originals: dict[str, str] = field(default_factory=dict)  # hare's name -> the server's
    error: str | None = None


class McpHub:
    """The process's MCP servers. start, snapshot and close from one thread at a time;
    call from any event loop."""

    def __init__(
        self,
        servers: Sequence[ServerConfig],
        *,
        log_dir: Path | None = None,
        startup_timeout_s: float = STARTUP_TIMEOUT_S,
        close_grace_s: float = CLOSE_GRACE_S,
    ) -> None:
        self._servers = {server.name: _Server(server) for server in servers}
        if len(self._servers) != len(servers):
            raise ValueError("two MCP servers have the same name")
        self._log_dir = log_dir
        self._startup_timeout_s = startup_timeout_s
        self._close_grace_s = close_grace_s
        self._lock = threading.Lock()  # what the hub's loop changes and snapshot reads
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._relisting: set[asyncio.Task[None]] = set()
        self._closed = False

    def start(self) -> None:
        """Start every server at once; return when each has started or failed (each within
        about twice startup_timeout_s: initialize, then tools/list).

        It blocks: from a coroutine, run it in a thread (asyncio.to_thread).
        """
        if self._loop is not None or self._closed:
            raise RuntimeError("the MCP hub was already started")
        if not self._servers:
            return
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, name=THREAD_NAME, daemon=True)
        thread.start()
        self._loop, self._thread = loop, thread
        asyncio.run_coroutine_threadsafe(self._start_all(), loop).result()

    def snapshot(self, rules: Sequence[Rule] = ()) -> McpSnapshot:
        """What a session that starts now gets. A tool a deny rule names whole (no pattern)
        is not given: the model would only be refused (docs/design/mcp.md 7)."""
        with self._lock:
            servers = [
                (s.config.name, s.info, s.adapted, dict(s.originals), s.error)
                for s in sorted(self._servers.values(), key=lambda s: s.config.name)
            ]
        tools: list[Tool[McpArgs]] = []
        statuses: list[ServerStatus] = []
        for name, info, adapted, originals, error in servers:
            if adapted is None or info is None:
                statuses.append(ServerStatus(name, "error", error=error or "it is not running"))
                continue
            given: list[Tool[McpArgs]] = []
            skipped = list(adapted.skipped)
            for tool in sorted(adapted.tools, key=lambda tool: tool.name):
                rule = _denied(tool.name, rules)
                if rule is None:
                    given.append(tool)
                else:
                    original = originals.get(tool.name, tool.name)
                    skipped.append(f"{original}: denied by rule {rule}")
            tools += given
            statuses.append(
                ServerStatus(
                    name,
                    "ready",
                    protocol_version=info.protocol_version,
                    server=" ".join(part for part in (info.name, info.version) if part) or None,
                    tools=tuple(tool.name for tool in given),
                    skipped=tuple(skipped),
                )
            )
        return McpSnapshot(tuple(tools), tuple(statuses))

    async def call(self, server: str, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """tools/call at `server`, from any event loop: it runs on the hub's.

        McpError: the server is not running, or anything McpClient.call_tool raises.
        """
        with self._lock:
            state = self._servers.get(server)
            client = state.client if state is not None else None
        loop = self._loop
        if client is None or loop is None or self._closed:
            raise McpError(f"MCP server {server} is not running")
        future = _send(client.call_tool(tool, arguments), loop)
        if future is None:
            raise McpError(f"MCP server {server} is not running: hare is shutting down")
        return await asyncio.wrap_future(future)

    def close(self) -> None:
        """Close every server (docs/design/mcp.md 4.4), then the hub's loop. It blocks."""
        if self._closed:
            return
        self._closed = True
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        try:
            future = _send(self._close_all(), loop)
            if future is not None:
                future.result(timeout=CLOSE_TIMEOUT_S)
        except TimeoutError:
            log.error("mcp servers did not close in time", extra={"timeout_s": CLOSE_TIMEOUT_S})
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=CLOSE_TIMEOUT_S)
            if not thread.is_alive():
                loop.close()

    # ---- on the hub's loop ----

    async def _start_all(self) -> None:
        await asyncio.gather(*(self._start(server) for server in self._servers.values()))

    async def _start(self, server: _Server) -> None:
        config = server.config
        if config.error is not None:
            self._failed(server, config.error)
            return
        log_file = self._log_dir / f"mcp-{config.name}.log" if self._log_dir else None
        client = McpClient(
            config.name,
            config.command,
            config.args,
            env=config.env,
            cwd=config.cwd,
            log_file=log_file,
            on_list_changed=lambda: self._list_changed(server),
            startup_timeout_s=self._startup_timeout_s,
            close_grace_s=self._close_grace_s,
        )
        with self._lock:  # from now on, close closes it too, even while it starts
            server.client = client
        try:
            info = await client.start()
            adapted, originals = await self._list(server, client)
        except Exception as exc:
            await client.aclose()
            with self._lock:
                server.client = None
            self._failed(server, _why(config.name, exc, self._startup_timeout_s))
            return
        with self._lock:
            server.info, server.adapted, server.originals = info, adapted, originals
        log.info(
            "mcp server ready",
            extra={
                "server": config.name,
                "tools": len(adapted.tools),
                "skipped": len(adapted.skipped),
            },
        )

    async def _list(self, server: _Server, client: McpClient) -> tuple[Adapted, dict[str, str]]:
        """Its tools as Tool, with the tools the config names that it does not list."""
        config = server.config
        async with asyncio.timeout(self._startup_timeout_s):
            listing = await client.list_tools()

        async def call(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
            return await self.call(config.name, tool, arguments)

        adapted = adapt(
            config.name,
            listing,
            call,
            timeout_s=config.timeout_s,
            overrides=config.tools,
            trust_annotations=config.trust_annotations,
        )
        listed = {tool.name for tool in listing.tools}
        unknown = tuple(
            f"{tool}: named in the MCP config, but the server does not list it"
            for tool in config.tools
            if tool not in listed
        )
        originals = {hare_name(config.name, tool.name): tool.name for tool in listing.tools}
        return Adapted(adapted.tools, adapted.skipped + unknown), originals

    def _list_changed(self, server: _Server) -> None:
        """notifications/tools/list_changed: list again, for the sessions that start after."""
        task = asyncio.get_running_loop().create_task(self._relist(server))
        self._relisting.add(task)
        task.add_done_callback(self._relisting.discard)

    async def _relist(self, server: _Server) -> None:
        client = server.client
        if client is None:
            return
        name = server.config.name
        try:
            adapted, originals = await self._list(server, client)
        except Exception as exc:  # keep what it listed before
            why = _why(name, exc, self._startup_timeout_s)
            log.warning("mcp tools not listed again", extra={"server": name, "why": why})
            return
        with self._lock:
            server.adapted, server.originals = adapted, originals
        log.info("mcp tools listed again", extra={"server": name, "tools": len(adapted.tools)})

    async def _close_all(self) -> None:
        for task in self._relisting:
            task.cancel()
        clients = [s.client for s in self._servers.values() if s.client is not None]
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)

    def _failed(self, server: _Server, why: str) -> None:
        with self._lock:
            server.error = why
        log.warning("mcp server not started", extra={"server": server.config.name, "why": why})


def _send[T](
    coroutine: Coroutine[Any, Any, T], loop: asyncio.AbstractEventLoop
) -> concurrent.futures.Future[T] | None:
    """run_coroutine_threadsafe; None, the coroutine closed unrun, when the loop is closed."""
    try:
        return asyncio.run_coroutine_threadsafe(coroutine, loop)
    except RuntimeError:
        coroutine.close()
        return None


def _why(name: str, exc: Exception, timeout_s: float) -> str:
    if isinstance(exc, McpError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return f"MCP server {name} did not list its tools within {timeout_s:g}s"
    log.error("mcp server failed to start", extra={"server": name}, exc_info=exc)
    return f"MCP server {name} could not be started: internal error {type(exc).__name__}"


def _denied(name: str, rules: Sequence[Rule]) -> Rule | None:
    """The deny rule that names the whole tool, if any."""
    for rule in rules:
        if rule.kind == "deny" and rule.pattern is None and rule.tool == name:
            return rule
    return None

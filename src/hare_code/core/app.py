"""`hare-core`: build the dispatch table and serve it over TCP (and, with HARE_WS_HOST,
over WebSocket too) until told to stop.

Lifecycle:

    start     read config, set up logging, log the banner and the full effective config;
              with HARE_WS_HOST, read HARE_TOKENS_FILE. A file that cannot be read, or one
              with no token when WebSocket listens beyond loopback: exit 2
    bind      address taken -> ping whoever holds it, say who that is, exit 1;
              with HARE_SANDBOX=k8s, delete the sandboxes an earlier run left before anyone
              can connect; exit 1 when that cannot be done
    serve     until SIGINT (Ctrl+C) or SIGTERM (kill); meanwhile, close sessions that
              nobody has used for HARE_SESSION_IDLE_HOURS
    shutdown  close every session (cancel its turn, close its session file, tell the
              overview), delete the sandboxes, then stop accepting and let in-flight requests finish
              (SHUTDOWN_GRACE_S); exit 0. A second signal skips the wait (Ctrl+C: exit
              130, SIGTERM: killed)

With --trace-dir (HARE_TRACE_DIR), every request, reply, pushed event, session event and
LLM call also goes to a trace in a new directory for this run (core.trace). It is closed
last, after the connections, so the lines they send while closing are in it too.
"""

import argparse
import asyncio
import errno
import logging
import os
import signal
import socket
import sys
from collections.abc import Sequence

import hare_code
from hare_code import agent_setup
from hare_code.agent.mcp.hub import McpHub
from hare_code.agent.mcp.servers import ServerConfig
from hare_code.agent.policy import DEFAULT_RULES, Rule
from hare_code.config import (
    LOG_FORMATS,
    LOG_LEVELS,
    Config,
    ConfigError,
    find_env_file,
    get_config,
    with_overrides,
)
from hare_code.core.auth import TokenFileError, TokenSet, WsGate
from hare_code.core.dispatch import Dispatcher, DispatchTable
from hare_code.core.handlers import make_ping_handler
from hare_code.core.server import NULL_TAP, SocketServer
from hare_code.core.sessions import SessionRegistry
from hare_code.core.trace import JsonlTraceWriter, Tracer, TraceTap
from hare_code.logs import configure_logging
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.transport import is_loopback_host
from hare_code.rpc_client import ClientError, RpcClient
from hare_code.sandbox.manager import SandboxError, SandboxManager, Settings
from hare_code.sandbox.pods import Pods, PodsError
from hare_code.sandbox.template import PodTemplate, TemplateError

log = logging.getLogger(__name__)

LOG_FILE_NAME = "hare-core.log"
SHUTDOWN_GRACE_S = 5.0
PROBE_TIMEOUT_S = 1.0


class AlreadyRunning(Exception):
    """The address is taken. The message says by what and what to do about it."""


class NoSandboxes(Exception):
    """HARE_SANDBOX=k8s, but sandboxes cannot be had here; the message says why."""


class CannotListen(Exception):
    """The WebSocket listener (HARE_WS_HOST) could not bind; the message says where."""


def build_dispatch_table(sessions: SessionRegistry) -> DispatchTable:
    table = DispatchTable()
    table.register(PingCommand.METHOD, PingCommand, make_ping_handler(hare_code.__version__))
    sessions.register(table)
    return table


def build_dispatcher(sessions: SessionRegistry) -> Dispatcher:
    return Dispatcher(build_dispatch_table(sessions))


def format_uptime(ms: int) -> str:
    seconds = ms // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def warn_if_non_loopback(host: str, port: int) -> None:
    """Warn when hare-core listens beyond loopback without authentication (ADR 0002)."""
    if is_loopback_host(host):
        return
    log.warning(
        "listening on non-loopback address without authentication; "
        "anyone who can reach this port can run commands",
        extra={"host": host, "port": port},
    )


def load_ws_gate(config: Config) -> WsGate | None:
    """What checks each WebSocket handshake (core.auth); None when there is no WebSocket.

    Raises TokenFileError when HARE_TOKENS_FILE cannot be read, or holds no token while
    WebSocket listens beyond loopback (config already insists the file is set there).
    """
    if config.ws_host is None:
        return None
    tokens: TokenSet | None = None
    if config.tokens_file is not None:
        tokens = TokenSet.load(config.tokens_file)
        if not tokens:
            if not is_loopback_host(config.ws_host):
                raise TokenFileError(
                    f"{config.tokens_file} (HARE_TOKENS_FILE) holds no token hash, so no one "
                    f"could connect to WebSocket on {config.ws_host}"
                )
            log.warning(
                "HARE_TOKENS_FILE holds no token hash: every WebSocket handshake is refused",
                extra={"tokens_file": str(config.tokens_file)},
            )
    return WsGate(tokens, config.ws_origins)


def make_sandboxes(config: Config) -> SandboxManager | None:
    """The sessions' sandboxes, not started yet; None when HARE_SANDBOX is off.

    Raises ConfigError when the template cannot be used, or this is not a Pod.
    """
    if config.sandbox == "off":
        return None
    # The config's own check: with k8s they are all set.
    assert config.sandbox_template and config.clone_dir and config.sandbox_network_probe
    settings = Settings(
        clone_dir=config.clone_dir,
        network_probe=config.sandbox_network_probe,
        max_sandboxes=config.sandbox_max,
        start_timeout_s=config.sandbox_start_timeout_s,
        idle_s=config.sandbox_idle_minutes * 60,
    )
    try:
        template = PodTemplate.load(config.sandbox_template)
        pods = Pods.in_cluster(os.environ)
    except TemplateError as exc:
        raise ConfigError(f"HARE_SANDBOX_TEMPLATE={config.sandbox_template}: {exc}") from exc
    except PodsError as exc:
        raise ConfigError(f"HARE_SANDBOX=k8s: {exc}") from exc
    return SandboxManager(pods, template, settings, core_pod=socket.gethostname())


async def describe_occupant(host: str, port: int) -> str:
    """Say who holds host:port by pinging it: another hare-core, or something else."""
    try:
        async with await RpcClient.connect(host, port, PROBE_TIMEOUT_S) as client:
            pong = await client.call(PingCommand.METHOD, PingCommand(), PongResult, PROBE_TIMEOUT_S)
    except ClientError:
        return (
            f"{host}:{port} is already in use by another program (it does not answer "
            f"core.ping). Find it with: lsof -nP -iTCP:{port} -sTCP:LISTEN"
        )
    return (
        f"hare-core {pong.server_version} is already running on {host}:{port} "
        f"(up {format_uptime(pong.uptime_ms)}). Use that one, stop it first, "
        f"or start this one on another port with --port or HARE_PORT."
    )


async def serve(
    config: Config,
    stop: asyncio.Event,
    grace: float = SHUTDOWN_GRACE_S,
    *,
    tracer: Tracer | None = None,
    rules: Sequence[Rule] = DEFAULT_RULES,
    mcp: McpHub | None = None,
    gate: WsGate | None = None,
    sandboxes: SandboxManager | None = None,
) -> None:
    """Listen on config.host:config.port until `stop` is set, then shut down gracefully.

    tracer, when given, hears every connection's lines and every session; the caller
    closes it once this returns. rules: what every session's Policy goes by
    (agent_setup.load_rules, read once at start).

    mcp: the MCP servers (docs/design/mcp.md 6), not started yet. They start before
    hare-core listens, so every session has them, and are closed when this returns.

    With config.ws_host set, it also listens for WebSocket on config.ws_host:ws_port, and
    gate checks each handshake (load_ws_gate(config) when not given; it may raise
    TokenFileError).

    sandboxes: not started yet (make_sandboxes(config) when not given); closed when this
    returns.

    Raises AlreadyRunning when the address is taken, OSError for any other bind failure,
    CannotListen when the WebSocket listener cannot bind, NoSandboxes when the sandboxes
    cannot be had.
    """
    if sandboxes is None:
        sandboxes = make_sandboxes(config)
    sessions = SessionRegistry(
        config,
        tracer=tracer,
        rules=rules,
        instructions=config.instructions,
        memory_dir=config.memory_dir,
        skills_dir=config.skills_dir,
        mcp=mcp,
        sandboxes=sandboxes,
    )
    if gate is None:
        gate = load_ws_gate(config)
    tap = TraceTap(tracer) if tracer is not None else NULL_TAP
    server = SocketServer(build_dispatcher(sessions), config.host, config.port, tap=tap)
    if mcp is None:
        await _serve(config, stop, grace, sessions, server, gate, sandboxes)
        return
    try:
        await asyncio.to_thread(mcp.start)
        await _serve(config, stop, grace, sessions, server, gate, sandboxes)
    finally:
        # Last: no session is left to call a server.
        await asyncio.to_thread(mcp.close)


async def _serve(
    config: Config,
    stop: asyncio.Event,
    grace: float,
    sessions: SessionRegistry,
    server: SocketServer,
    gate: WsGate | None = None,
    sandboxes: SandboxManager | None = None,
) -> None:
    try:
        # Once the address is ours: a second hare-core must not delete the first one's.
        await server.start(sandboxes.start if sandboxes is not None else None)
    except SandboxError as exc:
        raise NoSandboxes(f"HARE_SANDBOX=k8s: {exc}") from exc
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise AlreadyRunning(await describe_occupant(config.host, config.port)) from exc
        raise
    if config.ws_host is not None:
        try:
            await server.start_websocket(config.ws_host, config.ws_port, gate)
        except OSError as exc:
            await server.close()
            raise CannotListen(
                f"cannot listen for WebSocket on {config.ws_host}:{config.ws_port} "
                f"(HARE_WS_HOST, HARE_WS_PORT): {exc.strerror or exc}"
            ) from exc

    log.info("listening", extra={"host": config.host, "port": server.port, "pid": os.getpid()})
    if server.ws_port is not None:
        log.info(
            "listening for WebSocket",
            extra={
                "host": config.ws_host,
                "port": server.ws_port,
                "token": "required" if gate is not None and gate.needs_token else "none",
                "origins": list(config.ws_origins),
            },
        )
    warn_if_non_loopback(config.host, server.port)
    housekeeping = [asyncio.create_task(sessions.close_unused_forever())]
    if sandboxes is not None:
        housekeeping.append(asyncio.create_task(sandboxes.run_forever()))
    try:
        await stop.wait()
    finally:
        log.info("shutting down", extra={"grace_s": grace})
        for task in housekeeping:
            task.cancel()
        # Sessions first, while the connections are open: their clients see turn.cancelled
        # and session.closed. From then on session.create is refused.
        await sessions.aclose()
        if sandboxes is not None:
            await sandboxes.aclose()
        await server.close(grace)
        log.info("stopped")


def install_signal_handlers(stop: asyncio.Event) -> None:
    """First SIGINT/SIGTERM sets `stop`. A second one gets the default behavior.

    Removing the handlers puts SIGINT back to KeyboardInterrupt and SIGTERM back to
    "terminate now", so a stuck shutdown can always be forced.
    """
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)

    def on_signal(sig: signal.Signals) -> None:
        log.info("received %s; send it again to stop immediately", sig.name)
        for s in signals:
            loop.remove_signal_handler(s)
        stop.set()

    for sig in signals:
        try:
            loop.add_signal_handler(sig, on_signal, sig)
        except NotImplementedError:  # Windows: asyncio.run still turns Ctrl+C into a cancel.
            return


async def _main(
    config: Config,
    tracer: Tracer | None,
    rules: Sequence[Rule],
    servers: Sequence[ServerConfig],
    gate: WsGate | None,
    sandboxes: SandboxManager | None,
) -> None:
    stop = asyncio.Event()
    install_signal_handlers(stop)
    mcp = agent_setup.mcp_hub(config, servers) if servers else None
    await serve(config, stop, tracer=tracer, rules=rules, mcp=mcp, gate=gate, sandboxes=sandboxes)


def _parser(base: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hare-core", description="Run the hare_code agent.")
    # Defaults stay None so with_overrides can tell "given" from "not given".
    log_dir_default = base.log_dir if base.log_dir is not None else "'' (stderr only)"
    parser.add_argument("--host", help=f"(default: {base.host})")
    parser.add_argument("--port", type=int, help=f"(default: {base.port})")
    parser.add_argument("--log-level", help=f"{', '.join(LOG_LEVELS)} (default: {base.log_level})")
    parser.add_argument(
        "--log-format", help=f"{', '.join(LOG_FORMATS)} (default: {base.log_format})"
    )
    parser.add_argument(
        "--log-dir",
        help=f"rotating log files go here; '' for stderr only (default: {log_dir_default})",
    )
    trace_dir_default = base.trace_dir if base.trace_dir is not None else "'' (no trace)"
    parser.add_argument(
        "--trace-dir",
        help="record a trace of every request, event and LLM call in a new directory "
        f"in here; '' for none (default: {trace_dir_default})",
    )
    return parser


def run(argv: list[str] | None = None) -> int:
    try:
        base = get_config()
        args = _parser(base).parse_args(argv)
        config = with_overrides(
            base,
            host=args.host,
            port=args.port,
            log_level=args.log_level,
            log_format=args.log_format,
            log_dir=args.log_dir,
            trace_dir=args.trace_dir,
        )
        rules = agent_setup.load_rules(config)
        servers = agent_setup.load_mcp_config(config)
        sandboxes = make_sandboxes(config)
    except ConfigError as exc:
        print(f"hare-core: invalid config: {exc}", file=sys.stderr)
        return 2

    try:
        log_file = configure_logging(config, LOG_FILE_NAME)
    except OSError as exc:
        print(f"hare-core: cannot open the log file in {config.log_dir}: {exc}", file=sys.stderr)
        return 2

    try:
        gate = load_ws_gate(config)
    except TokenFileError as exc:
        log.error("cannot start: %s", exc)
        return 2

    trace_writer: JsonlTraceWriter | None = None
    if config.trace_dir is not None:
        try:
            trace_writer = JsonlTraceWriter.new_run(config.trace_dir)
        except OSError as exc:
            log.error("cannot open the trace in %s: %s", config.trace_dir, exc)
            return 2

    log.info(
        "starting hare-core %s",
        hare_code.__version__,
        extra={
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "env_file": find_env_file() or None,
            "log_file": str(log_file) if log_file else None,
            "trace": str(trace_writer.directory) if trace_writer else None,
        },
    )
    log.info("effective config", extra={"config": config.model_dump(mode="json")})

    tracer = Tracer(trace_writer) if trace_writer is not None else None
    try:
        asyncio.run(_main(config, tracer, rules, servers, gate, sandboxes))
    except (AlreadyRunning, CannotListen, NoSandboxes) as exc:
        log.error("cannot start: %s", exc)
        return 1
    except OSError as exc:
        log.error("cannot listen on %s:%d: %s", config.host, config.port, exc)
        return 1
    except KeyboardInterrupt:
        log.warning("stopped without finishing in-flight requests")
        return 130
    finally:
        # Last: the connections are closed by now, and what they sent while closing is in it.
        if tracer is not None:
            tracer.close()
    return 0

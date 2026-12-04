"""`hare-core`: build the dispatch table and serve it over TCP."""

import argparse
import asyncio
import logging
import sys

import hare_code
from hare_code.config import ConfigError, get_config
from hare_code.core.dispatch import Dispatcher, DispatchTable
from hare_code.core.handlers import make_ping_handler
from hare_code.core.server import SocketServer
from hare_code.protocol.commands import PingCommand

log = logging.getLogger(__name__)


def build_dispatch_table() -> DispatchTable:
    table = DispatchTable()
    table.register(PingCommand.METHOD, PingCommand, make_ping_handler(hare_code.__version__))
    return table


def build_dispatcher() -> Dispatcher:
    return Dispatcher(build_dispatch_table())


async def serve(host: str, port: int) -> None:
    server = SocketServer(build_dispatcher(), host, port)
    await server.start()
    log.info("hare-core %s listening on %s:%d", hare_code.__version__, host, server.port)
    await server.serve_forever()


def run(argv: list[str] | None = None) -> int:
    try:
        config = get_config()
    except ConfigError as exc:
        print(f"hare-core: invalid config: {exc}", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(prog="hare-core", description="Run the hare_code agent.")
    parser.add_argument("--host", default=config.host, help="(default: %(default)s)")
    parser.add_argument("--port", type=int, default=config.port, help="(default: %(default)s)")
    args = parser.parse_args(argv)

    # stderr only: stdout stays free in case a transport ever needs it.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(serve(args.host, args.port))
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        log.error("cannot listen on %s:%d: %s", args.host, args.port, exc)
        return 1
    return 0

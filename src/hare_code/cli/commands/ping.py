"""`hare ping`: send core.ping through every layer and print `pong`."""

import argparse
import asyncio
import sys

import hare_code
from hare_code.protocol.commands import PingCommand, PongResult
from hare_code.protocol.transport import WsEndpoint
from hare_code.rpc_client import ClientError, RpcClient


async def _ping(host: str, port: int, timeout: float, ws: WsEndpoint | None = None) -> PongResult:
    async with await RpcClient.connect(host, port, timeout, ws=ws) as client:
        return await client.call(PingCommand.METHOD, PingCommand(), PongResult, timeout)


def run(args: argparse.Namespace) -> int:
    try:
        pong = asyncio.run(_ping(args.host, args.port, args.timeout, args.ws))
    except ClientError as exc:
        print(f"hare: ping failed: {exc}", file=sys.stderr)
        return 1

    client_version = hare_code.__version__
    if pong.server_version != client_version:
        print(
            f"hare: warning: agent is {pong.server_version}, this client is {client_version}",
            file=sys.stderr,
        )
    print("pong")
    return 0

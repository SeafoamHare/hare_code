from collections.abc import AsyncIterator

import pytest

from hare_code.core.app import build_dispatcher
from hare_code.core.server import SocketServer


@pytest.fixture
async def agent_server() -> AsyncIterator[SocketServer]:
    """The real agent server, in this process, listening on an ephemeral port."""
    server = SocketServer(build_dispatcher(), port=0)
    await server.start()
    yield server
    await server.close()

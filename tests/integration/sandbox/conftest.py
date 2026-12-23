from collections.abc import Callable

import pytest

from hare_code.agent.tools import ToolContext
from hare_code.sandbox.client import Endpoint, SandboxExecutor, sandboxed


@pytest.fixture
def placed(start_sandbox: Callable[..., Endpoint]) -> Callable[[ToolContext], ToolContext]:
    """Give the context's workspace to a sandbox of its own."""

    def place(context: ToolContext) -> ToolContext:
        endpoint = start_sandbox(context.workspace)

        async def locate() -> Endpoint:
            return endpoint

        return sandboxed(context, SandboxExecutor(locate))

    return place

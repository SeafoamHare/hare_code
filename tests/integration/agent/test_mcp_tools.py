"""An MCP server's tools as hare's Tool, run by ToolRegistry, against a real server process
(tests/fixtures/fake_mcp_server.py; docs/design/mcp.md 5)."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import JsonValue

from hare_code.agent.mcp.adapter import ToolOverride, adapt
from hare_code.agent.mcp.client import McpClient
from hare_code.agent.messages import ToolUseBlock
from hare_code.agent.tools import Effect, ToolContext, ToolRegistry
from hare_code.agent.tools.registry import RERUN_CHECK

SERVER = Path(__file__).parents[2] / "fixtures" / "fake_mcp_server.py"
READ = ToolOverride(effect=Effect.READ)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[McpClient]:
    client = McpClient(
        "fake",
        sys.executable,
        [str(SERVER), "--record", str(tmp_path / "record.jsonl")],
        close_grace_s=0.5,
    )
    await client.start()
    yield client
    await client.aclose()


async def registry(client: McpClient, tmp_path: Path, timeout_s: float = 60) -> ToolRegistry:
    adapted = adapt(
        "fake",
        await client.list_tools(),
        client.call_tool,
        timeout_s=timeout_s,
        overrides={name: READ for name in ("echo", "slow", "image", "crash")},
    )
    return ToolRegistry(adapted.tools, ToolContext(tmp_path))


def use(name: str, **arguments: JsonValue) -> ToolUseBlock:
    return ToolUseBlock(id="t1", name=f"mcp__fake__{name}", input=arguments)


async def test_the_model_sees_the_servers_tools(client: McpClient, tmp_path: Path) -> None:
    tools = await registry(client, tmp_path)
    specs = {spec.name: spec for spec in tools.specs()}
    assert "mcp__fake__echo" in specs
    assert specs["mcp__fake__echo"].input_schema == {
        "type": "object",
        "properties": {"text": {"type": "string"}},
    }


async def test_a_call_runs_at_the_server(client: McpClient, tmp_path: Path) -> None:
    tools = await registry(client, tmp_path)

    echoed = await tools.run(use("echo", text="héllo"))
    image = await tools.run(use("image"))

    assert (echoed.content, echoed.is_error) == ("héllo", False)
    assert image.content == "[image/png from the tool, not shown]"


async def test_a_call_that_times_out_is_cancelled_at_the_server(
    client: McpClient, tmp_path: Path
) -> None:
    tools = await registry(client, tmp_path, timeout_s=0.2)

    result = await tools.run(use("slow", seconds=1))

    assert result.content == f"mcp__fake__slow timed out after 0.2s. {RERUN_CHECK}"

    def methods() -> list[str | None]:
        lines = (tmp_path / "record.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line).get("method") for line in lines]

    async with asyncio.timeout(3):  # the server records it as it reads it
        while "notifications/cancelled" not in methods():
            await asyncio.sleep(0.02)


async def test_a_server_that_exits_mid_call_is_an_error_the_model_can_read(
    client: McpClient, tmp_path: Path
) -> None:
    tools = await registry(client, tmp_path)

    crashed = await tools.run(use("crash"))
    again = await tools.run(use("echo", text="back"))

    assert crashed.is_error
    assert crashed.content == f"MCP server fake exited (code 3) during the call. {RERUN_CHECK}"
    assert again.content == "back"

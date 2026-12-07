"""ToolRegistry: every call becomes a ToolResultBlock, failures included."""

import asyncio

import pytest
from pydantic import JsonValue

from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.tools import Tool, ToolRegistry, ToolSpec


def spec(name: str) -> ToolSpec:
    return ToolSpec(name=name, description=f"{name} tool", input_schema={"type": "object"})


async def echo(args: dict[str, JsonValue]) -> str:
    return f"echo {args['text']}"


async def explode(_: dict[str, JsonValue]) -> str:
    raise FileNotFoundError("no such file: x.txt")


async def scribble(args: dict[str, JsonValue]) -> str:
    args["text"] = "changed"
    return "done"


async def hang(_: dict[str, JsonValue]) -> str:
    await asyncio.Event().wait()
    return "never"


def call(name: str, tool_use_id: str = "t1") -> ToolUseBlock:
    return ToolUseBlock(id=tool_use_id, name=name, input={"text": "hi"})


@pytest.fixture
def tools() -> ToolRegistry:
    return ToolRegistry(
        [
            Tool(spec("echo"), echo),
            Tool(spec("explode"), explode),
            Tool(spec("scribble"), scribble),
            Tool(spec("hang"), hang),
        ]
    )


async def test_success(tools: ToolRegistry) -> None:
    assert await tools.run(call("echo")) == ToolResultBlock(tool_use_id="t1", content="echo hi")


async def test_unknown_tool_is_an_error_result(tools: ToolRegistry) -> None:
    got = await tools.run(call("nope"))
    assert got == ToolResultBlock(tool_use_id="t1", content="unknown tool: nope", is_error=True)


async def test_exception_is_an_error_result(tools: ToolRegistry) -> None:
    got = await tools.run(call("explode"))
    assert got == ToolResultBlock(
        tool_use_id="t1", content="FileNotFoundError: no such file: x.txt", is_error=True
    )


async def test_tool_cannot_change_the_call_input(tools: ToolRegistry) -> None:
    block = call("scribble")
    await tools.run(block)
    assert block.input == {"text": "hi"}


async def test_cancellation_propagates(tools: ToolRegistry) -> None:
    task = asyncio.create_task(tools.run(call("hang")))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_specs_keep_registration_order(tools: ToolRegistry) -> None:
    assert [s.name for s in tools.specs()] == ["echo", "explode", "scribble", "hang"]


def test_duplicate_name_is_rejected(tools: ToolRegistry) -> None:
    with pytest.raises(ValueError, match="already registered"):
        tools.register(Tool(spec("echo"), echo))

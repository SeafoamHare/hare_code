"""Tools the model can call.

Their specs go to the LLM with every call; the calls come back as ToolUseBlocks, and
ToolRegistry.run turns each one into a ToolResultBlock. It never raises for a bad call:
an unknown tool or a tool that throws becomes a result with is_error, so the model sees
what went wrong and can try again.

    async def read_file(args: dict[str, JsonValue]) -> str: ...

    spec = ToolSpec(name="read_file", description=..., input_schema=...)
    tools = ToolRegistry([Tool(spec, read_file)])
    result = await tools.run(tool_use_block)
"""

import copy
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hare_code.agent.messages import ToolResultBlock, ToolUseBlock

log = logging.getLogger(__name__)


class ToolSpec(BaseModel):
    """What the model is told about a tool. input_schema is a JSON Schema object."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str = Field(min_length=1)
    description: str
    input_schema: dict[str, JsonValue]


type ToolFunc = Callable[[dict[str, JsonValue]], Awaitable[str]]
"""Gets the call's input, returns the text the model will read. May raise on bad input."""


@dataclass(frozen=True, slots=True)
class Tool:
    spec: ToolSpec
    run: ToolFunc


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if tool.spec.name in self._tools:
            raise ValueError(f"tool {tool.spec.name!r} is already registered")
        self._tools[tool.spec.name] = tool

    def specs(self) -> tuple[ToolSpec, ...]:
        """In registration order, so the LLM sees the same tool list on every call."""
        return tuple(tool.spec for tool in self._tools.values())

    async def run(self, call: ToolUseBlock) -> ToolResultBlock:
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResultBlock(
                tool_use_id=call.id, content=f"unknown tool: {call.name}", is_error=True
            )
        try:
            # A copy, so a tool that edits its arguments cannot change the history.
            output = await tool.run(copy.deepcopy(call.input))
        except Exception as exc:  # CancelledError is not an Exception: it still propagates
            log.warning("tool failed", extra={"tool": call.name, "id": call.id}, exc_info=True)
            return ToolResultBlock(
                tool_use_id=call.id, content=f"{type(exc).__name__}: {exc}", is_error=True
            )
        return ToolResultBlock(tool_use_id=call.id, content=output)

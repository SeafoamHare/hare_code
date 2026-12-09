"""ToolRegistry: turns every ToolUseBlock into a ToolResultBlock and never raises for a bad call.

`run` goes through these steps; each failure becomes a result with is_error, so the model
sees what went wrong and can try again:

1. look the tool up by name            unknown tool: grep. Available: read_file
2. validate the input                  invalid input for read_file: offset: Input should be ...
3. run it under the tool's timeout     read_file timed out after 30s
4. ToolError                           its message, verbatim
5. any other exception                 internal error in read_file: TypeError. NO_RETRY_HINT
                                       (the traceback goes to the log, not to the model)
6. cap the output at max_result_chars  ...[output truncated: 1234 more characters not shown]

Step 6 is a last line of defence; tools should page their own output (read_file does).
CancelledError is not caught: cancelling a turn still cancels the tool.
"""

import asyncio
import logging
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.tools.base import Tool, ToolContext, ToolError, ToolSpec

log = logging.getLogger(__name__)

MAX_RESULT_CHARS = 50_000
NO_RETRY_HINT = "This is a bug in the tool, not in your input; retrying will not help."


class ToolRegistry:
    """The tools of one session, bound to that session's ToolContext."""

    def __init__(
        self,
        tools: Iterable[Tool[Any]],
        context: ToolContext,
        *,
        max_result_chars: int = MAX_RESULT_CHARS,
    ) -> None:
        self._tools: dict[str, Tool[Any]] = {}
        self._context = context
        self._max_result_chars = max_result_chars
        for tool in tools:
            self.register(tool)

    @property
    def context(self) -> ToolContext:
        return self._context

    def register(self, tool: Tool[Any]) -> None:
        if tool.name in self._tools:
            raise ValueError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool

    def specs(self) -> tuple[ToolSpec, ...]:
        """In registration order, so the LLM sees the same tool list on every call."""
        return tuple(tool.spec() for tool in self._tools.values())

    async def run(self, call: ToolUseBlock) -> ToolResultBlock:
        tool = self._tools.get(call.name)
        if tool is None:
            available = ", ".join(self._tools) or "none"
            return _error(call, f"unknown tool: {call.name}. Available: {available}")

        try:
            args = tool.input_model.model_validate(call.input)
        except ValidationError as exc:
            return _error(call, f"invalid input for {tool.name}: {_describe(exc)}")

        deadline = asyncio.timeout(tool.timeout_s)
        try:
            async with deadline:
                output = await tool.func(args, self._context)
        except ToolError as exc:
            return _error(call, str(exc))
        except TimeoutError as exc:
            if deadline.expired():
                return _error(call, f"{tool.name} timed out after {tool.timeout_s:g}s")
            return _crashed(call, tool, exc)  # the tool raised TimeoutError itself
        except Exception as exc:
            return _crashed(call, tool, exc)
        return ToolResultBlock(tool_use_id=call.id, content=self._cap(output))

    def _cap(self, output: str) -> str:
        limit = self._max_result_chars
        if len(output) <= limit:
            return output
        hidden = len(output) - limit
        return f"{output[:limit]}\n...[output truncated: {hidden} more characters not shown]"


def _error(call: ToolUseBlock, message: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=call.id, content=message, is_error=True)


def _crashed(call: ToolUseBlock, tool: Tool[Any], exc: Exception) -> ToolResultBlock:
    # A bug, not something the model can fix: details go to the log, not to the model.
    # The hint keeps the model from repeating the same call until the step limit.
    log.error("tool crashed", extra={"tool": tool.name, "id": call.id}, exc_info=exc)
    return _error(call, f"internal error in {tool.name}: {type(exc).__name__}. {NO_RETRY_HINT}")


def _describe(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_url=False):
        where = ".".join(str(part) for part in error["loc"]) or "input"
        parts.append(f"{where}: {error['msg']}")
    return "; ".join(parts)

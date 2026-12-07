"""One agent turn: add the user's words, then call the LLM and run tools until it stops asking.

    history: list[Message] = []
    final = await run_turn(history, "README lines?", llm=llm, tools=tools, system=SYSTEM)
    final = await run_turn(history, "And RUNBOOK?", llm=llm, tools=tools, system=SYSTEM)

The caller owns `history` and passes the same list to every turn; run_turn appends to it.
However the turn ends (a final answer, the step limit, an LLM error, cancellation), the
history is left valid to send, so the next turn can go on from it:

- Every tool_use gets a tool_result, even when cancelled midway: the tool that was running
  reads INTERRUPTED, the ones after it NOT_STARTED.
- If the previous turn stopped on a user message, the new text joins that message instead
  of starting a second user message in a row.
"""

from hare_code.agent.llm import LLM
from hare_code.agent.messages import (
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    user,
)
from hare_code.agent.tools import ToolRegistry

DEFAULT_MAX_STEPS = 20
# Kept apart: a tool stopped midway may have changed something (a half-written file).
INTERRUPTED = "cancelled while running; it may have partly completed"
NOT_STARTED = "cancelled before this tool ran"


class MaxStepsExceededError(RuntimeError):
    """The LLM kept asking for tools; the turn stopped after max_steps calls."""


async def run_turn(
    history: list[Message],
    user_text: str,
    *,
    llm: LLM,
    tools: ToolRegistry,
    system: str,
    max_steps: int = DEFAULT_MAX_STEPS,
) -> Message:
    """Run one turn and return the final assistant message (also the last entry of history)."""
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1")
    _add_user_text(history, user_text)
    for _ in range(max_steps):
        # A tuple: no LLM implementation can change or keep a live reference to our list.
        reply = await llm.complete(system=system, messages=tuple(history), tools=tools.specs())
        history.append(reply.message)
        calls = reply.message.tool_uses
        if not calls:
            return reply.message
        await _answer(history, calls, tools)
    raise MaxStepsExceededError(f"no final answer after {max_steps} LLM calls")


def _add_user_text(history: list[Message], text: str) -> None:
    block = TextBlock(text=text)
    if history and history[-1].role == "user":
        history[-1] = Message(role="user", content=(*history[-1].content, block))
    else:
        history.append(user(block))


async def _answer(
    history: list[Message], calls: tuple[ToolUseBlock, ...], tools: ToolRegistry
) -> None:
    """Run the calls in order and append one user message with every result."""
    results: list[ToolResultBlock] = []
    try:
        for call in calls:
            results.append(await tools.run(call))
    finally:
        # tools.run raises only when cancelled, so the first call without a result is the
        # one that was running; the ones after it never started.
        unanswered = calls[len(results) :]
        results += [
            ToolResultBlock(
                tool_use_id=call.id, content=INTERRUPTED if i == 0 else NOT_STARTED, is_error=True
            )
            for i, call in enumerate(unanswered)
        ]
        history.append(user(*results))

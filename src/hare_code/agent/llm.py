"""The LLM seam: the agent loop calls `LLM.complete` and never a provider SDK directly.

ScriptedLLM is the fake used before a real provider is wired in, and in tests. It plays
back assistant messages from a script, rejects a history a real API would reject, and
records every call so a test can check what the model was sent.

    llm = ScriptedLLM([
        assistant("Reading it", ToolUseBlock(id="t1", name="read_file", input={"path": "x"})),
        assistant("120 lines"),
    ])
    ...
    assert llm.calls[1].messages[-1].tool_results[0].tool_use_id == "t1"
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, NonNegativeInt

from hare_code.agent.messages import Message, validate_history
from hare_code.agent.tools import ToolSpec

type StopReason = Literal["end_turn", "tool_use", "max_tokens"]


class Usage(BaseModel):
    """Tokens one completion cost, as the provider reported them.

    input_tokens counts every input token the model read; the cache fields say how many
    of those came from, or went into, the provider's prompt cache. output_tokens likewise
    includes reasoning_tokens. None means the provider did not report that number, which
    is not the same as 0.

    OpenAI-style APIs (NVIDIA NIM) already count cached tokens inside prompt_tokens and
    report no cache writes. Anthropic reports input_tokens without the cache, so its
    adapter must add cache_read_input_tokens and cache_creation_input_tokens back in.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cache_read_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    reasoning_tokens: NonNegativeInt | None = None


@dataclass(frozen=True, slots=True)
class LLMReply:
    """One completion. Only `message` goes into the history; stop_reason and usage go to
    the events, so they are recorded but never sent back to the model."""

    message: Message
    stop_reason: StopReason
    usage: Usage | None = None  # None: the LLM does not count tokens (the fakes)

    def __post_init__(self) -> None:
        if self.message.role != "assistant":
            raise ValueError("an LLM reply must be an assistant message")


class LLM(Protocol):
    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply: ...


@dataclass(frozen=True, slots=True)
class LLMCall:
    """What one `complete` call was given: a snapshot, not the caller's live list."""

    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]


class ScriptExhaustedError(RuntimeError):
    """The loop asked for more replies than the script holds."""


class ScriptedLLM:
    def __init__(self, script: Iterable[Message]) -> None:
        self._script = tuple(script)
        for index, message in enumerate(self._script):
            if message.role != "assistant":
                raise ValueError(f"script[{index}] must be an assistant message")
        self.calls: list[LLMCall] = []

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)  # a real API rejects a broken history, so the fake does too
        index = len(self.calls)
        self.calls.append(LLMCall(system=system, messages=tuple(messages), tools=tuple(tools)))
        if index >= len(self._script):
            raise ScriptExhaustedError(
                f"the script has {len(self._script)} replies; call {index + 1} asked for another"
            )
        message = self._script[index]
        stop_reason: StopReason = "tool_use" if message.tool_uses else "end_turn"
        return LLMReply(message=message, stop_reason=stop_reason)

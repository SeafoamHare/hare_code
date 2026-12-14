"""Conversation history: the message list sent to the LLM on every step.

The history is a plain `list[Message]` that only grows. It holds exactly what the model
sees. The system prompt and tool specs are passed next to it on each call; stop reasons,
usage, timing and UI events live elsewhere.

    [0] user       text("How many lines in README?")
    [1] assistant  text("Reading it"), tool_use(id=t1, read_file, {"path": "README.md"})
    [2] user       tool_result(t1, "...")
    [3] assistant  text("120 lines")         <- no tool_use: the turn ends
    [4] user       text("And RUNBOOK?")      <- the next turn appends to the same list

Tool results travel in user messages: to the model, everything it did not write is input.
This is the Anthropic Messages API shape, so an adapter for it is close to identity.

`validate_history` checks the rules a real API enforces before every call.
"""

from collections.abc import Sequence
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class TextBlock(_Model):
    type: Literal["text"] = "text"
    text: str


# A tool call whose arguments were not a JSON object (a provider sent text, or a reply cut
# off mid-call) keeps them, as text, under this one key: the history stays valid to send
# back, and ToolRegistry tells the model what went wrong (docs/design/files.md 4).
INVALID_ARGUMENTS_KEY = "invalid_json_arguments"


class ToolUseBlock(_Model):
    """The model asks for one tool call; `id` pairs it with its ToolResultBlock."""

    type: Literal["tool_use"] = "tool_use"
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: dict[str, JsonValue]


class ToolResultBlock(_Model):
    """The outcome of one tool call. A failed call is a result with is_error, not an exception."""

    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str = Field(min_length=1)
    content: str
    is_error: bool = False


type Block = Annotated[TextBlock | ToolUseBlock | ToolResultBlock, Field(discriminator="type")]


class Message(_Model):
    """One entry of the history.

    assistant: text and tool_use blocks.
    user: tool_result blocks first, then text (the order the Anthropic API requires).
    """

    role: Literal["user", "assistant"]
    content: tuple[Block, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _blocks_fit_role(self) -> Self:
        if self.role == "assistant":
            if self.tool_results:
                raise ValueError("an assistant message cannot hold tool_result blocks")
            return self
        if self.tool_uses:
            raise ValueError("a user message cannot hold tool_use blocks")
        is_result = [isinstance(block, ToolResultBlock) for block in self.content]
        if is_result != sorted(is_result, reverse=True):
            raise ValueError("tool_result blocks must come before text in a user message")
        return self

    @property
    def tool_uses(self) -> tuple[ToolUseBlock, ...]:
        return tuple(block for block in self.content if isinstance(block, ToolUseBlock))

    @property
    def tool_results(self) -> tuple[ToolResultBlock, ...]:
        return tuple(block for block in self.content if isinstance(block, ToolResultBlock))

    @property
    def text(self) -> str:
        """All text blocks joined, for display and tests."""
        return "".join(block.text for block in self.content if isinstance(block, TextBlock))


def _blocks(parts: Sequence[Block | str]) -> tuple[Block, ...]:
    return tuple(TextBlock(text=part) if isinstance(part, str) else part for part in parts)


def user(*parts: Block | str) -> Message:
    """A user message; plain strings become text blocks."""
    return Message(role="user", content=_blocks(parts))


def assistant(*parts: Block | str) -> Message:
    """An assistant message; plain strings become text blocks."""
    return Message(role="assistant", content=_blocks(parts))


class HistoryError(ValueError):
    """The history breaks a rule the LLM API enforces; sending it would be rejected."""


def validate_history(history: Sequence[Message]) -> None:
    """Raise HistoryError unless `history` is ready to send to the LLM.

    - It starts with a user message and roles alternate.
    - It ends with a user message.
    - The message after an assistant message with tool_use blocks answers every one of
      them with a tool_result, in the same order; tool_result appears nowhere else.
    - tool_use ids are unique across the whole history.
    """
    if not history:
        raise HistoryError("history is empty")
    if history[-1].role != "user":
        raise HistoryError("the last message must be a user message")

    seen_ids: set[str] = set()
    pending: tuple[str, ...] = ()  # tool_use ids the next user message must answer, in order
    for index, message in enumerate(history):
        expected_role = "user" if index % 2 == 0 else "assistant"
        if message.role != expected_role:
            raise HistoryError(f"[{index}] expected role {expected_role!r}, got {message.role!r}")
        if message.role == "assistant":
            pending = tuple(block.id for block in message.tool_uses)
            for tool_use_id in pending:
                if tool_use_id in seen_ids:
                    raise HistoryError(f"[{index}] tool_use id {tool_use_id!r} is used twice")
                seen_ids.add(tool_use_id)
        else:
            answered = tuple(block.tool_use_id for block in message.tool_results)
            if answered != pending:
                raise HistoryError(
                    f"[{index}] tool_result ids {list(answered)} must match the previous "
                    f"message's tool_use ids {list(pending)}, in order"
                )
            pending = ()

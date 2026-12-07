"""Message shapes and the history rules validate_history enforces."""

import pytest
from pydantic import ValidationError

from hare_code.agent.messages import (
    HistoryError,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
    validate_history,
)


def use(tool_use_id: str, name: str = "read_file") -> ToolUseBlock:
    return ToolUseBlock(id=tool_use_id, name=name, input={"path": "README.md"})


def result(tool_use_id: str, content: str = "ok") -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=tool_use_id, content=content)


# ---- message shapes


def test_parses_anthropic_shaped_json() -> None:
    raw = """{
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Reading it"},
            {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "README.md"}}
        ]
    }"""
    message = Message.model_validate_json(raw)
    assert message == assistant("Reading it", use("t1"))
    assert message.tool_uses == (use("t1"),)
    assert message.text == "Reading it"


def test_json_round_trip() -> None:
    message = user(result("t1"), result("t2"), "keep going")
    assert Message.model_validate_json(message.model_dump_json()) == message


def test_strings_become_text_blocks() -> None:
    assert user("hi").content == (TextBlock(text="hi"),)


def test_empty_content_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Message(role="user", content=())


def test_assistant_cannot_hold_tool_result() -> None:
    with pytest.raises(ValidationError, match="tool_result"):
        assistant(result("t1"))


def test_user_cannot_hold_tool_use() -> None:
    with pytest.raises(ValidationError, match="tool_use"):
        user(use("t1"))


def test_tool_results_come_before_text() -> None:
    with pytest.raises(ValidationError, match="before text"):
        user("first", result("t1"))


def test_messages_are_frozen() -> None:
    message = user("hi")
    with pytest.raises(ValidationError):
        message.role = "assistant"


# ---- validate_history


def test_full_tool_round_is_valid() -> None:
    validate_history(
        [
            user("How many lines?"),
            assistant("Reading", use("t1"), use("t2")),
            user(result("t1"), result("t2")),
            assistant("120 and 80"),
            user("And WIRE_PROTOCOL?"),
        ]
    )


@pytest.mark.parametrize(
    ("history", "error"),
    [
        ([], "empty"),
        ([assistant("hi")], "last message"),
        ([user("a"), assistant("b")], "last message"),
        ([assistant("a"), user("b")], r"\[0\] expected role 'user'"),
        ([user("a"), user("b")], r"\[1\] expected role 'assistant'"),
        # a tool_use with no answer
        ([user("a"), assistant(use("t1")), user("b")], r"\[\] must match .*\['t1'\]"),
        # only some answered
        ([user("a"), assistant(use("t1"), use("t2")), user(result("t1"))], "must match"),
        # answered out of order
        (
            [user("a"), assistant(use("t1"), use("t2")), user(result("t2"), result("t1"))],
            "in order",
        ),
        # a result nobody asked for
        ([user(result("t9"))], r"\['t9'\] must match"),
        (
            [
                user("a"),
                assistant(use("t1")),
                user(result("t1")),
                assistant(use("t1")),
                user(result("t1")),
            ],
            "used twice",
        ),
    ],
)
def test_broken_histories_are_rejected(history: list[Message], error: str) -> None:
    with pytest.raises(HistoryError, match=error):
        validate_history(history)

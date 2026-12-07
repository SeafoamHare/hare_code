"""ScriptedLLM: plays back its script, snapshots what it was sent, rejects broken histories."""

import pytest

from hare_code.agent.llm import LLM, LLMReply, ScriptedLLM, ScriptExhaustedError
from hare_code.agent.messages import (
    HistoryError,
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
)
from hare_code.agent.tools import ToolSpec

READ = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md"})
SPEC = ToolSpec(name="read_file", description="Read a file", input_schema={"type": "object"})


async def test_replies_in_order_with_stop_reason() -> None:
    llm: LLM = ScriptedLLM([assistant("Reading", READ), assistant("done")])
    history = [user("go")]
    first = await llm.complete(system="s", messages=history, tools=[SPEC])
    assert first == LLMReply(message=assistant("Reading", READ), stop_reason="tool_use")

    history += [first.message, user(ToolResultBlock(tool_use_id="t1", content="..."))]
    second = await llm.complete(system="s", messages=history, tools=[SPEC])
    assert second == LLMReply(message=assistant("done"), stop_reason="end_turn")


async def test_records_a_snapshot_of_each_call() -> None:
    llm = ScriptedLLM([assistant("a"), assistant("b")])
    history = [user("one")]
    await llm.complete(system="sys", messages=history, tools=[SPEC])
    history += [assistant("a"), user("two")]  # the list keeps growing after the call

    assert llm.calls[0].messages == (user("one"),)
    assert llm.calls[0].system == "sys"
    assert llm.calls[0].tools == (SPEC,)


async def test_running_out_of_script_raises() -> None:
    llm = ScriptedLLM([])
    with pytest.raises(ScriptExhaustedError, match="0 replies; call 1"):
        await llm.complete(system="", messages=[user("hi")], tools=[])


async def test_rejects_a_history_a_real_api_would_reject() -> None:
    llm = ScriptedLLM([assistant("unreachable")])
    with pytest.raises(HistoryError):
        await llm.complete(system="", messages=[user("a"), user("b")], tools=[])
    assert llm.calls == []


def test_script_must_hold_assistant_messages() -> None:
    with pytest.raises(ValueError, match=r"script\[1\]"):
        ScriptedLLM([assistant("ok"), user("not me")])


def test_reply_must_be_an_assistant_message() -> None:
    message: Message = user("hi")
    with pytest.raises(ValueError, match="assistant"):
        LLMReply(message=message, stop_reason="end_turn")

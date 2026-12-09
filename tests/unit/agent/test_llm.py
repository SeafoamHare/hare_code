"""ScriptedLLM: plays back its script, snapshots what it was sent, rejects broken histories."""

import pytest

from hare_code.agent.llm import (
    LLM,
    LLMReply,
    ScriptedLLM,
    ScriptExhaustedError,
    Usage,
    total_usage,
)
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


# ---- token usage

FULL = Usage(
    input_tokens=100,
    output_tokens=10,
    cache_read_tokens=60,
    cache_write_tokens=5,
    reasoning_tokens=4,
)


def test_usage_adds_field_by_field() -> None:
    total = FULL + FULL
    assert total == Usage(
        input_tokens=200,
        output_tokens=20,
        cache_read_tokens=120,
        cache_write_tokens=10,
        reasoning_tokens=8,
    )


def test_an_unreported_count_stays_unreported_in_a_sum() -> None:
    partial = Usage(input_tokens=1, output_tokens=1, cache_read_tokens=0)
    total = FULL + partial
    assert (total.input_tokens, total.cache_read_tokens) == (101, 60)
    assert total.cache_write_tokens is None
    assert total.reasoning_tokens is None


def test_total_usage() -> None:
    assert total_usage([FULL, FULL, FULL]) == FULL + FULL + FULL
    assert total_usage([FULL]) == FULL
    assert total_usage([]) is None
    assert total_usage([FULL, None]) is None  # a total missing a call would be too low


async def test_scripted_llm_can_report_usage() -> None:
    llm = ScriptedLLM([assistant("a")], usage=FULL)
    reply = await llm.complete(system="", messages=[user("hi")], tools=[])
    assert reply.usage == FULL

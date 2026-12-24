"""ToolRegistry: each of its six steps, and that a bad call never raises."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hare_code.agent.messages import INVALID_ARGUMENTS_KEY, ToolResultBlock, ToolUseBlock
from hare_code.agent.tools import Effect, Tool, ToolContext, ToolError, ToolRegistry
from hare_code.agent.tools.base import RERUN_CHECK, RERUN_SAFE
from hare_code.agent.tools.registry import NO_RETRY_HINT, SHOWN_ARGUMENT_CHARS


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    times: int = Field(1, ge=1)
    tags: list[str] = Field(default_factory=list)


async def echo(args: EchoInput, _: ToolContext) -> str:
    return " ".join([args.text] * args.times)


async def refuse(args: EchoInput, _: ToolContext) -> str:
    raise ToolError(f"cannot echo {args.text!r}: try something else")


async def crash(_: EchoInput, __: ToolContext) -> str:
    raise KeyError("secret internal detail")


async def own_timeout(_: EchoInput, __: ToolContext) -> str:
    raise TimeoutError("upstream was slow")


async def slow(_: EchoInput, __: ToolContext) -> str:
    await asyncio.sleep(10)
    return "late"


async def scribble(args: EchoInput, _: ToolContext) -> str:
    args.tags.append("changed")
    return "done"


async def where(_: EchoInput, ctx: ToolContext) -> str:
    return str(ctx.workspace)


def tool(
    name: str, func: Callable[[EchoInput, ToolContext], Awaitable[str]], timeout_s: float = 30.0
) -> Tool[EchoInput]:
    return Tool(name, f"{name} tool", EchoInput, func, effect=Effect.READ, timeout_s=timeout_s)


@pytest.fixture
def registry(tmp_path: Path) -> ToolRegistry:
    return ToolRegistry(
        [
            tool("echo", echo),
            tool("refuse", refuse),
            tool("crash", crash),
            tool("own_timeout", own_timeout),
            tool("slow", slow, timeout_s=0.01),
            tool("scribble", scribble),
            tool("where", where),
        ],
        ToolContext(tmp_path),
        max_result_chars=20,
    )


def call(name: str, **tool_input: JsonValue) -> ToolUseBlock:
    return ToolUseBlock(id="t1", name=name, input={"text": "hi", **tool_input})


def error(content: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id="t1", content=content, is_error=True)


async def test_success(registry: ToolRegistry) -> None:
    got = await registry.run(call("echo", times=2))
    assert got == ToolResultBlock(tool_use_id="t1", content="hi hi")


async def test_tool_gets_the_registry_context(tmp_path: Path) -> None:
    registry = ToolRegistry([tool("where", where)], ToolContext(tmp_path))
    got = await registry.run(call("where"))
    assert got.content == str(tmp_path.resolve())


# ---- step 1: lookup


async def test_unknown_tool_lists_the_available_ones(registry: ToolRegistry) -> None:
    got = await registry.run(call("grep"))
    assert got == error(
        "unknown tool: grep. Available: echo, refuse, crash, own_timeout, slow, scribble, where"
    )


# ---- step 2: input validation


async def test_missing_field(registry: ToolRegistry) -> None:
    got = await registry.run(ToolUseBlock(id="t1", name="echo", input={}))
    assert got == error("invalid input for echo: text: Field required")


async def test_unexpected_field(registry: ToolRegistry) -> None:
    got = await registry.run(call("echo", colour="red"))
    assert got == error("invalid input for echo: colour: Extra inputs are not permitted")


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ('{"text": "hi', '{"text": "hi'),
        ("x" * (SHOWN_ARGUMENT_CHARS + 1), "x" * SHOWN_ARGUMENT_CHARS + "..."),
    ],
)
async def test_arguments_that_were_not_json_are_explained(
    registry: ToolRegistry, raw: str, shown: str
) -> None:
    got = await registry.run(ToolUseBlock(id="t1", name="echo", input={INVALID_ARGUMENTS_KEY: raw}))
    assert got == error(f"the arguments of echo are not a JSON object (cut off?): {shown}")


async def test_every_problem_is_listed(registry: ToolRegistry) -> None:
    got = await registry.run(ToolUseBlock(id="t1", name="echo", input={"times": 0}))
    assert got.is_error
    assert "text: Field required" in got.content
    assert "times: Input should be greater than or equal to 1" in got.content


async def test_lax_input_accepts_a_numeric_string(registry: ToolRegistry) -> None:
    got = await registry.run(call("echo", times="2"))
    assert got.content == "hi hi"


async def test_tool_cannot_change_the_call_input(registry: ToolRegistry) -> None:
    block = call("scribble", tags=["a"])
    await registry.run(block)
    assert block.input["tags"] == ["a"]


# ---- step 3: timeout


async def test_timeout_of_a_tool_that_is_not_idempotent_says_to_check(
    registry: ToolRegistry,
) -> None:
    assert await registry.run(call("slow")) == error(f"slow timed out after 0.01s. {RERUN_CHECK}")


async def test_timeout_of_an_idempotent_tool_says_it_is_safe_to_run_again(tmp_path: Path) -> None:
    again = Tool("again", "d", EchoInput, slow, effect=Effect.READ, idempotent=True, timeout_s=0.01)
    result = await ToolRegistry([again], ToolContext(tmp_path)).run(call("again"))
    assert result == error(f"again timed out after 0.01s. {RERUN_SAFE}")


def test_idempotent_comes_from_the_tool(tmp_path: Path) -> None:
    once = Tool("once", "d", EchoInput, echo, idempotent=True)
    tools = ToolRegistry([once, tool("echo", echo)], ToolContext(tmp_path))
    assert tools.idempotent("once")
    assert not tools.idempotent("echo")
    assert not tools.idempotent("unknown")


async def test_a_tool_raising_timeout_itself_is_a_crash(registry: ToolRegistry) -> None:
    assert await registry.run(call("own_timeout")) == error(
        f"internal error in own_timeout: TimeoutError. {NO_RETRY_HINT}"
    )


# ---- steps 4 and 5: expected failures and bugs


async def test_tool_error_message_goes_through_verbatim(registry: ToolRegistry) -> None:
    got = await registry.run(call("refuse"))
    assert got == error("cannot echo 'hi': try something else")  # no NO_RETRY_HINT: fixable


async def test_crash_hides_details_from_the_model_and_logs_them(
    registry: ToolRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="hare_code.agent.tools.registry"):
        got = await registry.run(call("crash"))

    assert got == error(f"internal error in crash: KeyError. {NO_RETRY_HINT}")
    (record,) = caplog.records
    assert record.getMessage() == "tool crashed"
    assert record.exc_info is not None
    assert "secret internal detail" in str(record.exc_info[1])


async def test_cancellation_propagates(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def hang(_: EchoInput, __: ToolContext) -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    registry = ToolRegistry([tool("hang", hang)], ToolContext(tmp_path))
    task = asyncio.create_task(registry.run(call("hang")))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---- step 6: output cap


async def test_long_output_is_truncated(registry: ToolRegistry) -> None:
    got = await registry.run(call("echo", text="abcde", times=5))  # 29 characters
    assert got.content == "abcde abcde abcde ab\n...[output truncated: 9 more characters not shown]"
    assert not got.is_error


async def test_output_at_the_limit_is_kept(registry: ToolRegistry) -> None:
    got = await registry.run(call("echo", text="x" * 20))
    assert got.content == "x" * 20


# ---- registration


def test_specs_keep_registration_order(registry: ToolRegistry) -> None:
    assert [s.name for s in registry.specs()] == [
        "echo",
        "refuse",
        "crash",
        "own_timeout",
        "slow",
        "scribble",
        "where",
    ]


def test_duplicate_name_is_rejected(registry: ToolRegistry) -> None:
    with pytest.raises(ValueError, match="already registered"):
        registry.register(tool("echo", echo))

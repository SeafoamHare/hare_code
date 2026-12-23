"""adapt: an MCP server's tools as hare's Tool (docs/design/mcp.md 5), with a fake call.

Names, descriptions, effect and idempotent, the results the model gets, the errors it
gets, and how ToolRegistry treats the tools: asked about, allowed by a rule, timed out.
"""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.events import ApprovalRequested, ApprovalResolved, RecordingSink
from hare_code.agent.mcp.adapter import (
    MAX_DESCRIPTION,
    NO_CONTENT,
    Adapted,
    CallTool,
    ToolOverride,
    adapt,
    hare_name,
    result_text,
)
from hare_code.agent.mcp.client import (
    ListedTool,
    Listing,
    McpError,
    ProtocolError,
    ServerError,
    ServerExited,
)
from hare_code.agent.messages import ToolUseBlock
from hare_code.agent.policy import Policy, parse_rules
from hare_code.agent.tools import Effect, ToolContext, ToolError, ToolRegistry
from hare_code.agent.tools.base import RERUN_CHECK, RERUN_SAFE
from hare_code.agent.tools.registry import NO_RETRY_HINT

OBJECT = {"type": "object", "properties": {"text": {"type": "string"}}}


def listed(name: str, **fields: Any) -> ListedTool:
    fields.setdefault("input_schema", OBJECT)
    return ListedTool(name=name, **fields)


class FakeServer:
    """A CallTool: records each call, and answers with `result` or raises `error`."""

    def __init__(
        self, result: Mapping[str, Any] | None = None, error: Exception | None = None
    ) -> None:
        self.result = dict(result or {"content": [{"type": "text", "text": "ok"}]})
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(arguments)))
        if self.error is not None:
            raise self.error
        return self.result


def one(tool: ListedTool, call: CallTool | None = None, **kwargs: Any) -> Adapted:
    kwargs.setdefault("timeout_s", 60.0)
    return adapt("fake", Listing((tool,)), call or FakeServer(), **kwargs)


def use(name: str, arguments: dict[str, Any] | None = None, id: str = "t1") -> ToolUseBlock:
    return ToolUseBlock(id=id, name=name, input=arguments or {})


class Answers:
    def __init__(self, *answers: Approval) -> None:
        self.answers = list(answers)
        self.asked: list[ApprovalRequest] = []

    async def __call__(self, request: ApprovalRequest) -> Approval:
        self.asked.append(request)
        return self.answers.pop(0)


# ---- names ----


def test_the_name_is_prefixed_and_made_to_fit() -> None:
    assert hare_name("github", "search_code") == "mcp__github__search_code"
    assert hare_name("github", "repos.get-file") == "mcp__github__repos_get-file"
    assert hare_name("db", "查詢") == "mcp__db____"


def test_tools_keep_the_servers_order_and_the_listings_skipped() -> None:
    listing = Listing((listed("b"), listed("a")), skipped=("?: no name",))
    adapted = adapt("fake", listing, FakeServer(), timeout_s=60)
    assert [tool.name for tool in adapted.tools] == ["mcp__fake__b", "mcp__fake__a"]
    assert adapted.skipped == ("?: no name",)


def test_a_name_too_long_is_left_out_not_cut() -> None:
    adapted = one(listed("x" * 60))
    assert adapted.tools == ()
    assert adapted.skipped == (f"{'x' * 60}: mcp__fake__{'x' * 60} is longer than 64 characters",)


def test_tools_that_would_share_a_name_are_all_left_out() -> None:
    """Keeping the first would make the name depend on the order of the list."""
    listing = Listing((listed("a.b"), listed("a_b"), listed("c")))
    adapted = adapt("fake", listing, FakeServer(), timeout_s=60)
    assert [tool.name for tool in adapted.tools] == ["mcp__fake__c"]
    assert adapted.skipped == (
        "a.b: mcp__fake__a_b would also be the name of a_b",
        "a_b: mcp__fake__a_b would also be the name of a.b",
    )


@pytest.mark.parametrize("schema", [None, [], "object", {"type": "string"}, {"properties": {}}])
def test_a_tool_whose_schema_is_not_an_object_is_left_out(schema: Any) -> None:
    adapted = one(listed("x", input_schema=schema))
    assert adapted.tools == ()
    assert adapted.skipped == ("x: its inputSchema is not an object schema",)


def test_a_tool_turned_off_in_the_config_is_left_out() -> None:
    adapted = one(listed("drop"), overrides={"drop": ToolOverride(enabled=False)})
    assert adapted.skipped == ("drop: turned off in the MCP config",)


# ---- what the model sees ----


def test_the_spec_has_the_servers_schema_as_it_is() -> None:
    schema = {"type": "object", "properties": {"q": {"$ref": "#/$defs/Q"}}, "$defs": {"Q": {}}}
    (tool,) = one(listed("search", input_schema=schema, description="Find things")).tools
    spec = tool.spec()
    assert spec.name == "mcp__fake__search"
    assert spec.description == "[MCP server fake] Find things"
    assert spec.input_schema == schema


def test_the_description_falls_back_to_the_title_then_to_nothing() -> None:
    (titled,) = one(listed("a", title="A title")).tools
    (bare,) = one(listed("b")).tools
    assert titled.description == "[MCP server fake] A title"
    assert bare.description == "[MCP server fake]"


def test_a_long_description_is_cut() -> None:
    (tool,) = one(listed("a", description="y" * (MAX_DESCRIPTION + 1))).tools
    assert tool.description == f"[MCP server fake] {'y' * MAX_DESCRIPTION} [cut]"


# ---- effect and idempotent ----


HINTS = {"readOnlyHint": True, "idempotentHint": True}


def test_by_default_a_tool_is_the_most_dangerous_kind() -> None:
    (tool,) = one(listed("a", annotations=HINTS)).tools
    assert (tool.effect, tool.idempotent, tool.needs_approval) == (Effect.SYSTEM, False, True)


def test_annotations_count_only_when_the_user_trusts_the_server() -> None:
    (tool,) = one(listed("a", annotations=HINTS), trust_annotations=True).tools
    assert (tool.effect, tool.idempotent) == (Effect.READ, True)
    (other,) = one(listed("b", annotations={"readOnlyHint": False}), trust_annotations=True).tools
    assert (other.effect, other.idempotent) == (Effect.SYSTEM, False)


def test_the_config_wins_over_annotations_field_by_field() -> None:
    override = ToolOverride(effect=Effect.SYSTEM)
    (tool,) = one(
        listed("a", annotations=HINTS), overrides={"a": override}, trust_annotations=True
    ).tools
    assert (tool.effect, tool.idempotent) == (Effect.SYSTEM, True)
    (read,) = one(listed("b"), overrides={"b": ToolOverride(effect=Effect.READ)}).tools
    assert (read.effect, read.idempotent) == (Effect.READ, False)


def test_the_timeout_is_the_servers() -> None:
    (tool,) = one(listed("a"), timeout_s=7).tools
    assert tool.timeout_s == 7


# ---- results ----


@pytest.mark.parametrize(
    ("result", "text"),
    [
        ({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}, "a\n\nb"),
        (
            {"content": [{"type": "image", "data": "aGk=", "mimeType": "image/png"}]},
            "[image/png from the tool, not shown]",
        ),
        ({"content": [{"type": "audio", "data": ""}]}, "[audio from the tool, not shown]"),
        (
            {"content": [{"type": "resource_link", "uri": "file:///a", "name": "a"}]},
            "[resource: a file:///a]",
        ),
        (
            {"content": [{"type": "resource", "resource": {"uri": "u", "text": "inside"}}]},
            "inside",
        ),
        (
            {"content": [{"type": "resource", "resource": {"uri": "u", "blob": "AA=="}}]},
            "[resource: u]",
        ),
        ({"content": [{"type": "hologram"}]}, "[hologram from the tool, not shown]"),
        ({"content": ["what"]}, "[content hare cannot read]"),
        ({"content": [], "structuredContent": {"answer": 42}}, '{"answer": 42}'),
        (  # the server already wrote it as text: not twice
            {"content": [{"type": "text", "text": "42"}], "structuredContent": {"a": 42}},
            "42",
        ),
        (
            {"content": [{"type": "image", "data": ""}], "structuredContent": [1]},
            "[image from the tool, not shown]\n\n[1]",
        ),
        ({"content": []}, NO_CONTENT),
        ({}, NO_CONTENT),
    ],
)
def test_result_text(result: dict[str, Any], text: str) -> None:
    assert result_text("fake", "t", result) == text


def test_is_error_is_a_tool_error_with_what_the_tool_said() -> None:
    failed = {"content": [{"type": "text", "text": "no such repo"}], "isError": True}
    with pytest.raises(ToolError, match=r"^no such repo$"):
        result_text("fake", "t", failed)
    with pytest.raises(ToolError, match="MCP server fake: t failed and did not say why"):
        result_text("fake", "t", {"content": [], "isError": True})


def test_asking_for_more_input_is_not_supported() -> None:
    with pytest.raises(ToolError, match="asked for more input, which hare does not support"):
        result_text("fake", "t", {"resultType": "input_required", "inputRequests": {}})


def test_content_that_is_not_a_list_breaks_the_protocol() -> None:
    with pytest.raises(ProtocolError):
        result_text("fake", "t", {"content": "text"})


# ---- running through ToolRegistry ----


def registry(tmp_path: Path, adapted: Adapted, **context: Any) -> ToolRegistry:
    return ToolRegistry(adapted.tools, ToolContext(tmp_path, **context))


def read_only(name: str = "t", idempotent: bool = False) -> dict[str, Any]:
    """adapt's keywords for a tool the user declared READ: it runs without asking."""
    return {"overrides": {name: ToolOverride(effect=Effect.READ, idempotent=idempotent)}}


async def test_the_call_goes_to_the_servers_name_with_the_arguments_as_sent(
    tmp_path: Path,
) -> None:
    server = FakeServer({"content": [{"type": "text", "text": "found 3"}]})
    adapted = one(listed("repos.search"), server, **read_only("repos.search"))
    arguments = {"q": "x", "limit": 3, "filters": {"lang": ["py"]}, "extra": None}

    result = await registry(tmp_path, adapted).run(use("mcp__fake__repos_search", arguments))

    assert (result.content, result.is_error) == ("found 3", False)
    assert server.calls == [("repos.search", arguments)]


async def test_by_default_the_person_is_asked_and_sees_server_tool_and_arguments(
    tmp_path: Path,
) -> None:
    answers = Answers(Approval("allow", by="user"))
    sink = RecordingSink()
    tools = registry(tmp_path, one(listed("echo")), approver=answers)

    result = await tools.run(use("mcp__fake__echo", {"text": "hé"}), events=sink)

    assert result.content == "ok"
    (asked,) = answers.asked
    assert (asked.tool, asked.command, asked.description) == (
        "mcp__fake__echo",
        '{"text": "hé"}',
        "MCP server fake: echo",
    )
    assert [type(event) for event in sink.events] == [ApprovalRequested, ApprovalResolved]


async def test_with_nobody_to_ask_a_call_is_refused(tmp_path: Path) -> None:
    server = FakeServer()
    result = await registry(tmp_path, one(listed("echo"), server)).run(use("mcp__fake__echo"))
    assert result.is_error
    assert result.content == (
        "mcp__fake__echo needs approval, and no one can approve it in this session"
    )
    assert server.calls == []


async def test_an_allow_rule_runs_it_without_asking(tmp_path: Path) -> None:
    answers = Answers()
    policy = Policy(parse_rules(allow=["mcp__fake__echo"]))
    tools = registry(tmp_path, one(listed("echo")), approver=answers, policy=policy)

    result = await tools.run(use("mcp__fake__echo"))

    assert (result.content, answers.asked) == ("ok", [])


async def test_a_deny_rule_refuses_it(tmp_path: Path) -> None:
    server = FakeServer()
    policy = Policy(parse_rules(deny=["mcp__fake__echo"]))
    tools = registry(tmp_path, one(listed("echo"), server), policy=policy)

    result = await tools.run(use("mcp__fake__echo"))

    assert result.is_error
    assert "denied by rule mcp__fake__echo" in result.content
    assert server.calls == []


@pytest.mark.parametrize(
    ("error", "idempotent", "content"),
    [
        (
            ServerError("fake", -32602, "Unknown tool: t"),
            False,
            "MCP server fake: Unknown tool: t",
        ),
        (
            ServerExited("MCP server fake exited (code 1)"),
            False,
            f"MCP server fake exited (code 1) during the call. {RERUN_CHECK}",
        ),
        (
            ServerExited("MCP server fake exited (code 1)"),
            True,
            f"MCP server fake exited (code 1) during the call. {RERUN_SAFE}",
        ),
        (
            McpError("MCP server fake is not running: it stopped 4 times"),
            False,
            "MCP server fake is not running: it stopped 4 times",
        ),
        (
            ProtocolError("MCP server fake: tools/call did not answer an object"),
            False,
            f"internal error in mcp__fake__t: ProtocolError. {NO_RETRY_HINT}",
        ),
    ],
)
async def test_what_the_model_is_told_when_the_call_fails(
    tmp_path: Path, error: Exception, idempotent: bool, content: str
) -> None:
    adapted = one(listed("t"), FakeServer(error=error), **read_only(idempotent=idempotent))
    result = await registry(tmp_path, adapted).run(use("mcp__fake__t"))
    assert (result.content, result.is_error) == (content, True)


async def test_is_error_reaches_the_model_as_an_error(tmp_path: Path) -> None:
    server = FakeServer({"content": [{"type": "text", "text": "rate limited"}], "isError": True})
    adapted = one(listed("t"), server, **read_only())
    result = await registry(tmp_path, adapted).run(use("mcp__fake__t"))
    assert (result.content, result.is_error) == ("rate limited", True)


async def test_the_servers_timeout_applies(tmp_path: Path) -> None:
    class Slow(FakeServer):
        async def __call__(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(5)
            return {}

    adapted = one(listed("t"), Slow(), timeout_s=0.05, **read_only())
    result = await registry(tmp_path, adapted).run(use("mcp__fake__t"))
    assert result.content == f"mcp__fake__t timed out after 0.05s. {RERUN_CHECK}"

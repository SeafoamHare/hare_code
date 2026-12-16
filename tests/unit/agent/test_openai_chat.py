"""OpenAIChatLLM against a fake HTTP server (httpx.MockTransport): what it sends, how it
reads each part of a response, and how it fails. No network.

The response bodies are trimmed copies of real NVIDIA NIM answers."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from hare_code.agent.events import LLMReplied, RecordingSink
from hare_code.agent.llm import LLMReply, Usage
from hare_code.agent.loop import CUT_OFF, run_turn
from hare_code.agent.messages import (
    INVALID_ARGUMENTS_KEY,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
)
from hare_code.agent.openai_chat import (
    ERROR_PREFIX,
    HttpEvent,
    HttpFailed,
    HttpReceived,
    HttpSent,
    LLMError,
    OpenAIChatLLM,
    parse_arguments,
    parse_response,
    to_chat_messages,
    with_unique_ids,
)
from hare_code.agent.tools import ToolContext, ToolRegistry, ToolSpec, default_tools

KEY = "nvapi-test-key-not-real"
SPEC = ToolSpec(
    name="read_file",
    description="Read a file.",
    input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
)

TOOL_CALL_RESPONSE: dict[str, Any] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "z-ai/glm-5.3-flash",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "The user wants me to read README.md.",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ],
    "usage": {
        "prompt_tokens": 4369,
        "completion_tokens": 31,
        "total_tokens": 4400,
        "prompt_tokens_details": {"cached_tokens": 3456},
        "completion_tokens_details": {"reasoning_tokens": 27},
    },
}


def copy(body: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(json.dumps(body))
    return result


def text_response(text: str, finish_reason: str = "stop") -> dict[str, Any]:
    return {
        "choices": [
            {"message": {"role": "assistant", "content": text}, "finish_reason": finish_reason}
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }


class FakeServer:
    """Answers each request with the next response; keeps every request it got."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def body(self, index: int = -1) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(self.requests[index].content)
        return result


def make_llm(server: FakeServer) -> OpenAIChatLLM:
    return OpenAIChatLLM(
        api_key=KEY,
        model="z-ai/glm-5.3-flash",
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(server),
    )


def ok(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=body)


# ---- the request


async def test_sends_model_messages_tools_and_the_key() -> None:
    server = FakeServer(ok(text_response("hi")))
    await make_llm(server).complete(system="Be brief.", messages=[user("hello")], tools=[SPEC])

    request = server.requests[0]
    assert request.url == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    body = server.body()
    assert body["model"] == "z-ai/glm-5.3-flash"
    assert body["stream"] is False
    assert body["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "hello"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file.",
                "parameters": SPEC.input_schema,
            },
        }
    ]


async def test_no_tools_key_when_there_are_no_tools() -> None:
    server = FakeServer(ok(text_response("hi")))
    await make_llm(server).complete(system="", messages=[user("hello")], tools=[])
    assert "tools" not in server.body()
    assert server.body()["messages"] == [{"role": "user", "content": "hello"}]


def test_tool_rounds_become_assistant_tool_calls_and_tool_messages() -> None:
    history = [
        user("read both"),
        assistant(
            "Reading.",
            ToolUseBlock(id="a", name="read_file", input={"path": "x.md"}),
            ToolUseBlock(id="b", name="read_file", input={"path": "missing"}),
        ),
        Message(
            role="user",
            content=(
                ToolResultBlock(tool_use_id="a", content="1\tx"),
                ToolResultBlock(tool_use_id="b", content="file not found", is_error=True),
                TextBlock(text="and then?"),
            ),
        ),
    ]
    assert to_chat_messages("", history) == [
        {"role": "user", "content": "read both"},
        {
            "role": "assistant",
            "content": "Reading.",
            "tool_calls": [
                {
                    "id": "a",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "x.md"}'},
                },
                {
                    "id": "b",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "missing"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "1\tx"},
        {"role": "tool", "tool_call_id": "b", "content": "Error: file not found"},
        {"role": "user", "content": "and then?"},
    ]


def test_an_assistant_message_with_only_tool_calls_has_null_content() -> None:
    history = [user("go"), assistant(ToolUseBlock(id="a", name="read_file", input={}))]
    assert to_chat_messages("", history)[1]["content"] is None


async def test_a_broken_history_is_refused_before_any_request() -> None:
    server = FakeServer()
    with pytest.raises(ValueError):
        await make_llm(server).complete(system="", messages=[assistant("hi")], tools=[])
    assert server.requests == []


# ---- the response: tool_use blocks, stop_reason, usage


def test_tool_calls_become_tool_use_blocks() -> None:
    reply = parse_response(TOOL_CALL_RESPONSE)
    assert reply.message == assistant(
        ToolUseBlock(id="call-1", name="read_file", input={"path": "README.md"})
    )
    assert reply.stop_reason == "tool_use"


def test_usage_keeps_input_output_cache_and_reasoning_tokens() -> None:
    assert parse_response(TOOL_CALL_RESPONSE).usage == Usage(
        input_tokens=4369,
        output_tokens=31,
        cache_read_tokens=3456,
        cache_write_tokens=None,  # Chat Completions never says
        reasoning_tokens=27,
    )


def test_usage_without_details_reports_them_as_unknown() -> None:
    usage = parse_response(text_response("hi")).usage
    assert usage == Usage(input_tokens=10, output_tokens=2)


def test_no_usage_at_all_is_none() -> None:
    body = text_response("hi")
    del body["usage"]
    assert parse_response(body).usage is None


@pytest.mark.parametrize("bad", [None, -1, "10", 1.5, True])
def test_an_unusable_main_count_makes_usage_unknown_but_keeps_the_reply(bad: object) -> None:
    body = text_response("hi")
    body["usage"]["prompt_tokens"] = bad
    reply = parse_response(body)
    assert reply.usage is None
    assert reply.message == assistant("hi")


def test_an_unusable_detail_count_is_unknown() -> None:
    body = copy(TOOL_CALL_RESPONSE)
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": None}
    body["usage"]["completion_tokens_details"] = "n/a"
    usage = parse_response(body).usage
    assert usage == Usage(input_tokens=4369, output_tokens=31)


def test_reasoning_content_is_not_kept() -> None:
    assert "reasoning" not in parse_response(TOOL_CALL_RESPONSE).message.model_dump_json()


def test_text_and_tool_calls_together() -> None:
    body = copy(TOOL_CALL_RESPONSE)
    body["choices"][0]["message"]["content"] = "Let me look."
    reply = parse_response(body)
    assert reply.message.text == "Let me look."
    assert [call.id for call in reply.message.tool_uses] == ["call-1"]


@pytest.mark.parametrize(
    ("finish_reason", "with_tool_call", "stop_reason"),
    [
        ("stop", False, "end_turn"),
        ("tool_calls", True, "tool_use"),
        ("stop", True, "tool_use"),  # some models say stop while calling tools
        ("length", False, "max_tokens"),
        ("length", True, "max_tokens"),
        ("content_filter", False, "end_turn"),
        (None, False, "end_turn"),
    ],
)
def test_stop_reason(finish_reason: str | None, with_tool_call: bool, stop_reason: str) -> None:
    body = copy(TOOL_CALL_RESPONSE)
    choice = body["choices"][0]
    choice["finish_reason"] = finish_reason
    choice["message"]["content"] = "text"
    if not with_tool_call:
        del choice["message"]["tool_calls"]
    assert parse_response(body).stop_reason == stop_reason


def test_a_missing_tool_call_id_gets_one() -> None:
    body = copy(TOOL_CALL_RESPONSE)
    del body["choices"][0]["message"]["tool_calls"][0]["id"]
    assert parse_response(body).message.tool_uses[0].id.startswith("call_")


def test_ids_already_in_the_history_are_replaced() -> None:
    history = [user("hi"), assistant(ToolUseBlock(id="call-1", name="read_file", input={}))]
    reply = with_unique_ids(parse_response(TOOL_CALL_RESPONSE), history)
    new_id = reply.message.tool_uses[0].id
    assert new_id != "call-1"
    assert new_id.startswith("call_")
    assert reply.message.tool_uses[0].input == {"path": "README.md"}


def test_ids_repeated_within_one_reply_are_replaced() -> None:
    body = copy(TOOL_CALL_RESPONSE)
    calls = body["choices"][0]["message"]["tool_calls"]
    calls.append(copy(calls[0]))
    reply = with_unique_ids(parse_response(body), [user("hi")])
    first, second = reply.message.tool_uses
    assert first.id == "call-1"
    assert second.id != "call-1"


def test_unique_ids_leave_the_reply_untouched() -> None:
    reply = parse_response(TOOL_CALL_RESPONSE)
    assert with_unique_ids(reply, [user("hi")]) is reply


def test_a_text_only_reply_is_untouched() -> None:
    reply = LLMReply(message=assistant("hi"), stop_reason="end_turn")
    assert with_unique_ids(reply, [user("hi")]) is reply


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ('{"path": "a"}', {"path": "a"}),
        ({"path": "a"}, {"path": "a"}),
        ("", {}),
        (None, {}),
        ('{"path": ', {INVALID_ARGUMENTS_KEY: '{"path": '}),
        ('["a"]', {INVALID_ARGUMENTS_KEY: '["a"]'}),
    ],
)
def test_arguments(raw: object, parsed: dict[str, Any]) -> None:
    assert parse_arguments(raw) == parsed


def test_a_reply_with_nothing_in_it_is_an_error() -> None:
    body = text_response("", finish_reason="length")
    with pytest.raises(LLMError, match=r"no text and no tool calls \(finish_reason=length\)"):
        parse_response(body)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": [{}]},
        {"choices": [{"message": {"tool_calls": [{}]}}]},
        # a tool name of the wrong kind fails the model's validation, not a KeyError
        {"choices": [{"message": {"tool_calls": [{"function": {"name": None}}]}}]},
        {"choices": [{"message": {"tool_calls": [{"function": {"name": ""}}]}}]},
    ],
)
def test_an_unexpected_shape_is_an_error(body: dict[str, Any]) -> None:
    with pytest.raises(LLMError, match="unexpected response shape"):
        parse_response(body)


# ---- HTTP failures


async def test_overloaded_is_retried() -> None:
    overloaded = httpx.Response(503, json={"message": "queue limit reached", "code": 503})
    server = FakeServer(overloaded, overloaded, ok(text_response("hi")))
    reply = await make_llm(server).complete(system="", messages=[user("x")], tools=[])
    assert reply.message.text == "hi"
    assert len(server.requests) == 3


async def test_a_network_error_is_retried() -> None:
    server = FakeServer(httpx.ConnectError("refused"), ok(text_response("hi")))
    reply = await make_llm(server).complete(system="", messages=[user("x")], tools=[])
    assert reply.message.text == "hi"


async def test_retries_run_out() -> None:
    overloaded = httpx.Response(503, json={"message": "queue limit reached"})
    server = FakeServer(overloaded, overloaded, overloaded)
    with pytest.raises(LLMError, match=r"HTTP 503 from integrate\.api\.nvidia\.com: queue limit"):
        await make_llm(server).complete(system="", messages=[user("x")], tools=[])
    assert len(server.requests) == 3


async def test_a_network_error_after_the_last_retry() -> None:
    server = FakeServer(*(httpx.ConnectError("refused") for _ in range(3)))
    with pytest.raises(LLMError, match="cannot reach"):
        await make_llm(server).complete(system="", messages=[user("x")], tools=[])


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(401, json={"error": {"message": "bad key"}}), "HTTP 401 .*: bad key"),
        (httpx.Response(404, json={"detail": "no such model"}), "HTTP 404 .*: no such model"),
        (httpx.Response(400, text="plain text"), "HTTP 400 .*: plain text"),
    ],
)
async def test_client_errors_are_not_retried(response: httpx.Response, message: str) -> None:
    server = FakeServer(response)
    with pytest.raises(LLMError, match=message) as error:
        await make_llm(server).complete(system="", messages=[user("x")], tools=[])
    assert len(server.requests) == 1
    assert KEY not in str(error.value)


async def test_a_body_that_is_not_json() -> None:
    server = FakeServer(httpx.Response(200, text="<html>"))
    with pytest.raises(LLMError, match="not JSON"):
        await make_llm(server).complete(system="", messages=[user("x")], tools=[])


def test_the_key_stays_out_of_repr() -> None:
    llm = make_llm(FakeServer())
    assert KEY not in repr(llm)
    assert "glm" in repr(llm)


def test_an_empty_key_is_refused() -> None:
    with pytest.raises(ValueError, match="api_key"):
        OpenAIChatLLM(api_key="", model="m")


# ---- inside the loop


async def test_a_whole_turn_records_tool_use_stop_reason_and_usage(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("a\nb\n")
    server = FakeServer(ok(TOOL_CALL_RESPONSE), ok(text_response("2 lines.")))
    sink = RecordingSink()
    history: list[Message] = []

    final = await run_turn(
        history,
        "How long is README.md?",
        llm=make_llm(server),
        tools=ToolRegistry(default_tools(), ToolContext(tmp_path)),
        system="sys",
        events=sink,
        turn=1,
    )

    assert final.text == "2 lines."
    replies = [event for event in sink.events if isinstance(event, LLMReplied)]
    assert [(r.stop_reason, r.usage) for r in replies] == [
        ("tool_use", parse_response(TOOL_CALL_RESPONSE).usage),
        ("end_turn", Usage(input_tokens=10, output_tokens=2)),
    ]
    # The second request carried the tool call and its result back to the model.
    second = server.body(1)["messages"]
    assert second[-2]["tool_calls"][0]["id"] == "call-1"
    assert second[-1] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": "     1\ta\n     2\tb",
    }


async def test_a_provider_that_reuses_a_call_id_does_not_break_the_session(
    tmp_path: Path,
) -> None:
    # Some providers number calls per reply, so every first call is "call-1".
    (tmp_path / "README.md").write_text("a\nb\n")
    server = FakeServer(
        ok(TOOL_CALL_RESPONSE), ok(TOOL_CALL_RESPONSE), ok(text_response("2 lines."))
    )
    history: list[Message] = []

    final = await run_turn(
        history,
        "How long is README.md?",
        llm=make_llm(server),
        tools=ToolRegistry(default_tools(), ToolContext(tmp_path)),
        system="sys",
        turn=1,
    )

    assert final.text == "2 lines."
    ids = [call.id for message in history for call in message.tool_uses]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    # The third request paired the renamed call with its own result.
    third = server.body(2)["messages"]
    assert third[-1]["tool_call_id"] == third[-2]["tool_calls"][0]["id"] == ids[1]


# ---- observe: every HTTP attempt, as it happens


def observed_llm(server: FakeServer, heard: list[HttpEvent]) -> OpenAIChatLLM:
    return OpenAIChatLLM(
        api_key=KEY,
        model="z-ai/glm-5.3-flash",
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(server),
        observe=heard.append,
    )


async def test_observe_hears_every_attempt_and_what_it_sent() -> None:
    heard: list[HttpEvent] = []
    overloaded = httpx.Response(503, json={"message": "Overloaded"})
    server = FakeServer(overloaded, httpx.ConnectError("refused"), ok(text_response("hi")))

    await observed_llm(server, heard).complete(system="", messages=[user("x")], tools=[])

    assert [(type(e).__name__, e.attempt) for e in heard] == [
        ("HttpSent", 1),
        ("HttpReceived", 1),
        ("HttpSent", 2),
        ("HttpFailed", 2),
        ("HttpSent", 3),
        ("HttpReceived", 3),
    ]
    sent = [e for e in heard if isinstance(e, HttpSent)]
    # The bytes the server got, every time; the key travels only in a header.
    assert {e.body for e in sent} == {request.content for request in server.requests}
    assert sent[0].url == "https://integrate.api.nvidia.com/v1/chat/completions"
    received = [e for e in heard if isinstance(e, HttpReceived)]
    assert [e.status for e in received] == [503, 200]
    assert json.loads(received[-1].body) == text_response("hi")
    assert all(KEY.encode() not in body for body in [e.body for e in sent + received])
    failed = [e for e in heard if isinstance(e, HttpFailed)]
    assert "refused" in failed[0].error


async def test_observe_keeps_what_parsing_drops() -> None:
    heard: list[HttpEvent] = []
    server = FakeServer(ok(copy(TOOL_CALL_RESPONSE)))

    await observed_llm(server, heard).complete(system="", messages=[user("x")], tools=[SPEC])

    received = [e for e in heard if isinstance(e, HttpReceived)]
    assert b"reasoning_content" in received[0].body


async def test_an_observer_that_raises_does_not_break_the_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(event: HttpEvent) -> None:
        raise RuntimeError("observer bug")

    llm = OpenAIChatLLM(
        api_key=KEY,
        model="m",
        transport=httpx.MockTransport(FakeServer(ok(text_response("hi")))),
        observe=broken,
    )

    reply = await llm.complete(system="", messages=[user("x")], tools=[])

    assert reply.message.text == "hi"
    assert "http observer failed" in caplog.text


# ---- a tool call cut off mid-arguments (docs/design/files.md 4)


def cut_off_call(arguments: str, finish_reason: str) -> dict[str, Any]:
    body = copy(TOOL_CALL_RESPONSE)
    choice = body["choices"][0]
    choice["message"]["tool_calls"][0]["function"]["arguments"] = arguments
    choice["finish_reason"] = finish_reason
    return body


async def test_a_call_cut_off_by_max_tokens_is_not_run_and_the_history_stays_sendable(
    tmp_path: Path,
) -> None:
    (tmp_path / "README.md").write_text("never read\n")
    server = FakeServer(ok(cut_off_call('{"path": "READ', "length")), ok(text_response("ok")))
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path))
    history: list[Message] = []

    await run_turn(history, "read it", llm=make_llm(server), tools=tools, system="s", turn=1)

    assistant_message, tool_message = server.body(1)["messages"][-2:]
    (call,) = assistant_message["tool_calls"]
    # Sent back as a JSON object, which the API accepts, keeping what the model wrote.
    assert json.loads(call["function"]["arguments"]) == {INVALID_ARGUMENTS_KEY: '{"path": "READ'}
    assert tool_message["tool_call_id"] == call["id"] == "call-1"
    assert tool_message["content"] == ERROR_PREFIX + CUT_OFF
    assert history[-1] == assistant("ok")


async def test_arguments_that_are_not_json_without_a_cut_off_are_explained(
    tmp_path: Path,
) -> None:
    server = FakeServer(ok(cut_off_call('{"path": "READ', "tool_calls")), ok(text_response("ok")))
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path))

    await run_turn([], "read it", llm=make_llm(server), tools=tools, system="s", turn=1)

    tool_message = server.body(1)["messages"][-1]
    assert tool_message["content"] == (
        f"{ERROR_PREFIX}the arguments of read_file are not a JSON object (cut off?): "
        '{"path": "READ'
    )


async def test_max_tokens_goes_in_every_request() -> None:
    server = FakeServer(ok(text_response("hi")))
    llm = OpenAIChatLLM(
        api_key=KEY, model="m", max_tokens=16384, transport=httpx.MockTransport(server)
    )
    await llm.complete(system="s", messages=[user("hello")], tools=[])
    assert server.body()["max_tokens"] == 16384

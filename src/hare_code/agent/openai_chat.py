"""OpenAIChatLLM: a real LLM behind an OpenAI-compatible Chat Completions API.

Written against NVIDIA NIM (https://integrate.api.nvidia.com/v1), which speaks this format
for every chat model it hosts. The history is Anthropic-shaped (messages.py), so each call
translates both ways:

    ours                                   Chat Completions
    system prompt                          {"role": "system"}
    user: tool_result(t1, "...")           {"role": "tool", "tool_call_id": "t1"}
    user: text                             {"role": "user"}
    assistant: text + tool_use(t1, ...)    {"role": "assistant", "content", "tool_calls"}
    ToolSpec                               {"type": "function", "function": {...}}

and back from the response:

    choices[0].message.content             TextBlock
    choices[0].message.tool_calls[i]       ToolUseBlock (arguments: a JSON string -> dict)
    choices[0].finish_reason               stop_reason: stop / tool_calls / length
    usage                                  Usage (see llm.Usage for what each count means)

reasoning_content, which reasoning models add, is not kept: the model never needs its old
reasoning back, and it would cost input tokens on every later call. The whole response,
reasoning included, is logged at DEBUG.

`observe`, if given, hears every HTTP attempt as it happens: the body actually sent, and
the status and body that came back or the error. Retries are separate attempts. Headers
never reach it, so neither does the API key. hare-core's trace listens here
(docs/design/trace.md); this module knows nothing of it.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import JsonValue, ValidationError

from hare_code.agent.llm import LLMReply, StopReason, Usage
from hare_code.agent.messages import (
    Block,
    Message,
    TextBlock,
    ToolUseBlock,
    validate_history,
)
from hare_code.agent.tools import ToolSpec

log = logging.getLogger(__name__)

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_MAX_TOKENS = 4096
# Retried after these many seconds; a busy NIM model answers 503 "Overloaded".
DEFAULT_RETRY_DELAYS = (1.0, 2.0)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# A tool call whose arguments are not a JSON object reaches the registry as this one key.
# The tool's input model forbids extra keys, so the model is told its input was invalid
# and can try again, instead of the whole turn failing.
INVALID_ARGUMENTS_KEY = "invalid_json_arguments"
ERROR_PREFIX = "Error: "  # Chat Completions has no is_error flag; the text has to say it

_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "length": "max_tokens",
}


class LLMError(RuntimeError):
    """The API refused the call or answered something unusable. The message never holds
    the API key."""


@dataclass(frozen=True, slots=True)
class HttpSent:
    """About to send attempt `attempt` (from 1) of one completion."""

    attempt: int
    url: str
    body: bytes


@dataclass(frozen=True, slots=True)
class HttpReceived:
    """The API answered attempt `attempt`, with any status."""

    attempt: int
    status: int
    body: bytes


@dataclass(frozen=True, slots=True)
class HttpFailed:
    """Attempt `attempt` got no answer: the connection failed or timed out."""

    attempt: int
    error: str


type HttpEvent = HttpSent | HttpReceived | HttpFailed
type HttpObserver = Callable[[HttpEvent], None]
"""Called inside the request, so it must be quick. One that raises is logged and skipped."""


class OpenAIChatLLM:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = NIM_BASE_URL,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout_s: float = 120.0,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
        transport: httpx.AsyncBaseTransport | None = None,
        observe: HttpObserver | None = None,
    ) -> None:
        """transport is for tests (httpx.MockTransport); leave it None for the network."""
        if not api_key:
            raise ValueError("api_key is empty")
        self.model = model
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._max_tokens = max_tokens
        self._timeout = httpx.Timeout(timeout_s, connect=10.0)
        self._retry_delays = tuple(retry_delays)
        self._transport = transport
        self._observe = observe

    def __repr__(self) -> str:
        return f"OpenAIChatLLM(model={self.model!r}, url={self._url!r})"  # no api_key

    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "stream": False,
            "messages": to_chat_messages(system, messages),
        }
        if tools:
            request["tools"] = [to_chat_tool(spec) for spec in tools]
        body = await self._post(request)
        log.debug("llm response", extra={"model": self.model, "response": body})
        return with_unique_ids(parse_response(body), messages)

    async def _post(self, request: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        # One client per call: `hare chat` runs each turn in its own event loop, and a
        # client must not outlive the loop it was used in.
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            # Built once, so every attempt sends the same bytes, and observe sees exactly them.
            http_request = client.build_request("POST", self._url, json=request, headers=headers)
            for attempt in range(len(self._retry_delays) + 1):
                last = attempt == len(self._retry_delays)
                self._notify(HttpSent(attempt + 1, str(http_request.url), http_request.content))
                try:
                    response = await client.send(http_request)
                except httpx.TransportError as exc:
                    self._notify(HttpFailed(attempt + 1, repr(exc)))
                    if last:
                        raise LLMError(f"cannot reach {self._url}: {exc!r}") from exc
                    log.warning("llm request failed, retrying", extra={"error": repr(exc)})
                else:
                    self._notify(HttpReceived(attempt + 1, response.status_code, response.content))
                    if response.status_code == 200:
                        return _json_object(response)
                    if last or response.status_code not in RETRY_STATUS:
                        raise LLMError(_describe_failure(response))
                    log.warning(
                        "llm request failed, retrying",
                        extra={"status": response.status_code, "error": _error_text(response)},
                    )
                await asyncio.sleep(self._retry_delays[attempt])
        raise AssertionError("unreachable")  # the last attempt returns or raises

    def _notify(self, event: HttpEvent) -> None:
        if self._observe is None:
            return
        try:
            self._observe(event)
        except Exception:
            # Watching a call must never break it.
            log.exception("http observer failed", extra={"attempt": event.attempt})


def to_chat_messages(system: str, messages: Sequence[Message]) -> list[dict[str, Any]]:
    """Our history as Chat Completions messages, system prompt first."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    for message in messages:
        if message.role == "user":
            # tool_result blocks come first in a user message (messages.py), and each
            # becomes its own "tool" message right after the assistant's tool_calls.
            for result in message.tool_results:
                content = ERROR_PREFIX + result.content if result.is_error else result.content
                out.append({"role": "tool", "tool_call_id": result.tool_use_id, "content": content})
            texts = [block.text for block in message.content if isinstance(block, TextBlock)]
            if texts:
                out.append({"role": "user", "content": "\n\n".join(texts)})
        else:
            entry: dict[str, Any] = {"role": "assistant", "content": message.text or None}
            if message.tool_uses:
                entry["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.input, ensure_ascii=False),
                        },
                    }
                    for call in message.tool_uses
                ]
            out.append(entry)
    return out


def to_chat_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.input_schema,
        },
    }


def parse_response(body: dict[str, Any]) -> LLMReply:
    """The first choice of a Chat Completions response as an LLMReply."""
    try:
        choice = body["choices"][0]
        reply = choice["message"]
        blocks: list[Block] = []
        if reply.get("content"):
            blocks.append(TextBlock(text=reply["content"]))
        for call in reply.get("tool_calls") or ():
            blocks.append(
                ToolUseBlock(
                    # Ids are only echoed back to the API, so any unique string will do.
                    id=call.get("id") or _new_call_id(),
                    name=call["function"]["name"],
                    input=parse_arguments(call["function"].get("arguments")),
                )
            )
        finish_reason = choice.get("finish_reason")
        usage = parse_usage(body.get("usage"))
    # ValidationError: a value of the wrong kind, e.g. a tool call whose name is null or "".
    except (KeyError, IndexError, TypeError, ValidationError) as exc:
        raise LLMError(f"unexpected response shape ({exc!r}): {_clip(json.dumps(body))}") from exc

    if not blocks:
        # Typically a reasoning model that spent max_tokens thinking and never answered.
        raise LLMError(
            f"the model returned no text and no tool calls (finish_reason={finish_reason})"
        )
    message = Message(role="assistant", content=tuple(blocks))
    return LLMReply(message=message, stop_reason=_stop_reason(finish_reason, message), usage=usage)


def with_unique_ids(reply: LLMReply, history: Sequence[Message]) -> LLMReply:
    """`reply` with a fresh id for every tool call whose id the history already holds, or
    that appears twice in the reply.

    Some OpenAI-compatible servers number tool calls per response (call_0, call_1, ...), so
    a later step can reuse an earlier id. The history needs each id once (validate_history),
    and an id only matters for pairing a call with its result, so a reused one is replaced.
    """
    used = {call.id for message in history for call in message.tool_uses}
    blocks: list[Block] = []
    for block in reply.message.content:
        if isinstance(block, ToolUseBlock):
            if block.id in used:
                log.warning("tool call id reused; replacing it", extra={"id": block.id})
                block = block.model_copy(update={"id": _new_call_id()})
            used.add(block.id)
        blocks.append(block)
    if tuple(blocks) == reply.message.content:
        return reply
    message = Message(role="assistant", content=tuple(blocks))
    return LLMReply(message=message, stop_reason=reply.stop_reason, usage=reply.usage)


def _new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def parse_arguments(raw: object) -> dict[str, JsonValue]:
    """A tool call's arguments: a JSON object in a string. Anything else is kept, as text,
    under INVALID_ARGUMENTS_KEY, so the tool's validation reports it to the model."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):  # some servers send the object itself
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(value, dict):
                return value
    return {INVALID_ARGUMENTS_KEY: str(raw)}


def parse_usage(raw: object) -> Usage | None:
    """The token counts, or None if the main two are missing or not counts.

    Token counts are bookkeeping: a reply with a broken usage block is still a good reply,
    so a count that is not a non-negative integer becomes "not reported" (None), never an
    error. A detail count goes on its own; without input and output the whole usage does.
    """
    if not isinstance(raw, dict):
        return None
    input_tokens = _count(raw.get("prompt_tokens"))  # cached tokens included
    output_tokens = _count(raw.get("completion_tokens"))  # reasoning tokens included
    if input_tokens is None or output_tokens is None:
        log.warning("usage without token counts; ignoring it", extra={"usage": raw})
        return None
    prompt_details = _dict(raw.get("prompt_tokens_details"))
    completion_details = _dict(raw.get("completion_tokens_details"))
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=_count(prompt_details.get("cached_tokens")),
        cache_write_tokens=None,  # Chat Completions never reports cache writes
        reasoning_tokens=_count(completion_details.get("reasoning_tokens")),
    )


def _count(value: object) -> int | None:
    # bool is an int subclass, but true/false is not a token count.
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stop_reason(finish_reason: object, message: Message) -> StopReason:
    if finish_reason == "length":
        return "max_tokens"
    # Some models answer finish_reason "stop" with tool_calls; the calls are what count.
    if message.tool_uses:
        return "tool_use"
    if finish_reason not in _FINISH_REASONS:
        log.warning("unknown finish_reason", extra={"finish_reason": finish_reason})
    return "end_turn"


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise LLMError(f"the response is not JSON: {_clip(response.text)}") from exc
    if not isinstance(body, dict):
        raise LLMError(f"the response is not a JSON object: {_clip(response.text)}")
    return body


def _describe_failure(response: httpx.Response) -> str:
    return f"HTTP {response.status_code} from {response.url.host}: {_error_text(response)}"


def _error_text(response: httpx.Response) -> str:
    """The error's message: OpenAI nests it in "error", NIM puts it at the top level."""
    try:
        body = response.json()
    except ValueError:
        return _clip(response.text) or response.reason_phrase
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        for key in ("message", "detail", "error"):
            if body.get(key):
                return str(body[key])
    return _clip(response.text)


def _clip(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[:limit] + "..."

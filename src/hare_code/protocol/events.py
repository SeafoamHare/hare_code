"""Events hare-core pushes to clients without being asked, and how they travel.

Every event goes out as a JSON-RPC notification (no `id`, so nothing answers it):

    {"jsonrpc":"2.0","method":"event","params":{"session_id":"s-1","seq":7,"at":"...","event":{...}}}

`Event` is discriminated by `type`. The types and their order mirror the agent's own
events (hare_code.agent.events) one to one; core translates each into its wire form
here. The wire form leaves out what a display does not need and could not carry: a
reply is flattened to text and tool calls, and a tool result is cut to a preview, its
full content staying in the session file. docs/design/s2-protocol.md explains why.

A client reads every line with parse_server_line and gets a response (matched to its
call by `id`) or an event:

    match parse_server_line(line):
        case EventNotification(params=params): show(params.event)
        case response: deliver(response)

Nothing sends these yet: hare-core starts to in S2, once sessions run there.
"""

from typing import Annotated, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PositiveInt,
    TypeAdapter,
    model_validator,
)

from hare_code.protocol.commands import SessionId
from hare_code.protocol.envelope import JsonRpcError, JsonRpcSuccess

EVENT_METHOD: Final = "event"

# The most of a tool's result that tool.finished carries. A read_file result alone can
# reach 2000 lines of 2000 characters, far past any sensible line on the wire.
PREVIEW_MAX_CHARS: Final = 4096

# Copies of hare_code.agent.llm types: protocol depends on nothing else in hare_code.
# A unit test fails when they drift apart.
type StopReason = Literal["end_turn", "tool_use", "max_tokens"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class TokenUsage(_Model):
    """Tokens a completion cost, as the provider reported them. null: not reported, not 0."""

    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cache_read_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    reasoning_tokens: NonNegativeInt | None = None


class ToolCall(_Model):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: dict[str, JsonValue]


class _TurnEvent(_Model):
    turn: PositiveInt = Field(description="1 for the first turn of a session")


class TurnStartedEvent(_TurnEvent):
    """The user's text is in the history."""

    type: Literal["turn.started"] = "turn.started"
    text: str


class LLMRequestedEvent(_TurnEvent):
    """About to call the LLM; `step` counts calls within the turn, from 1."""

    type: Literal["llm.requested"] = "llm.requested"
    step: PositiveInt


class LLMRepliedEvent(_TurnEvent):
    """The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls."""

    type: Literal["llm.replied"] = "llm.replied"
    step: PositiveInt
    stop_reason: StopReason
    text: str
    tool_uses: tuple[ToolCall, ...] = ()
    usage: TokenUsage | None = None


class ToolStartedEvent(_TurnEvent):
    type: Literal["tool.started"] = "tool.started"
    call: ToolCall


class ToolFinishedEvent(_TurnEvent):
    """Pairs with the tool.started whose call.id is tool_use_id.

    `preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;
    `truncated` says whether that is all of it.
    """

    type: Literal["tool.finished"] = "tool.finished"
    tool_use_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    is_error: bool
    preview: str = Field(max_length=PREVIEW_MAX_CHARS)
    content_chars: NonNegativeInt = Field(description="Length of the whole result")
    truncated: bool
    duration_ms: NonNegativeInt

    @model_validator(mode="after")
    def _preview_fits_content(self) -> Self:
        if len(self.preview) > self.content_chars:
            raise ValueError("preview is longer than the content")
        if self.truncated != (len(self.preview) < self.content_chars):
            raise ValueError("truncated must be true exactly when the preview is shorter")
        return self


class TurnFinishedEvent(_TurnEvent):
    """The LLM gave its final answer after `steps` calls. usage sums the turn's replies."""

    type: Literal["turn.finished"] = "turn.finished"
    steps: PositiveInt
    usage: TokenUsage | None = None


class TurnFailedEvent(_TurnEvent):
    """The step limit or an error ended the turn."""

    type: Literal["turn.failed"] = "turn.failed"
    error: str
    usage: TokenUsage | None = None


class TurnCancelledEvent(_TurnEvent):
    type: Literal["turn.cancelled"] = "turn.cancelled"
    usage: TokenUsage | None = None


type Event = Annotated[
    TurnStartedEvent
    | LLMRequestedEvent
    | LLMRepliedEvent
    | ToolStartedEvent
    | ToolFinishedEvent
    | TurnFinishedEvent
    | TurnFailedEvent
    | TurnCancelledEvent,
    Field(discriminator="type"),
]

event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


def parse_event(raw: str | bytes) -> Event:
    return event_adapter.validate_json(raw)


class EventParams(_Model):
    """`params` of an event notification."""

    session_id: SessionId
    seq: PositiveInt = Field(
        description="The session's event counter, as in its session file; a gap means loss"
    )
    at: AwareDatetime
    event: Event


class EventNotification(_Model):
    """One event on the wire: a JSON-RPC notification from hare-core to a client."""

    jsonrpc: Literal["2.0"]
    method: Literal["event"] = EVENT_METHOD
    params: EventParams


type ServerLine = JsonRpcSuccess | JsonRpcError | EventNotification

_server_line_adapter: TypeAdapter[ServerLine] = TypeAdapter(ServerLine)


def parse_server_line(raw: str | bytes) -> ServerLine:
    """Whatever hare-core may send on a line: a response to a call, or an event."""
    return _server_line_adapter.validate_json(raw)

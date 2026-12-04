"""Events the agent pushes to clients without being asked.

Nothing sends these yet: S2 adds streaming. The union exists now so the wire format
is documented and reviewed before the first sender is written.

`Event` is discriminated by `type`; adding an event means adding a model with its own
`type` literal and appending it to the union.

    event = parse_event(line)   # client side; dispatches on "type"
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, TypeAdapter


class _Event(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class CoreStartedEvent(_Event):
    """The agent is listening and ready for requests."""

    type: Literal["core.started"] = "core.started"
    server_version: str
    host: str
    port: NonNegativeInt = Field(le=65535)


type Event = Annotated[CoreStartedEvent, Field(discriminator="type")]

event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


def parse_event(raw: str | bytes) -> Event:
    return event_adapter.validate_json(raw)

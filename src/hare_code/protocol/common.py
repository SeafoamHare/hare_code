"""Types that both method results (commands.py) and events (events.py) carry.

They live apart so that neither module has to import the other.
"""

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator

type SessionId = Annotated[str, Field(min_length=1)]

# A subagent's path ("1", "1.2"): a copy of hare_code.agent.events.AGENT_PATH, kept equal
# by a unit test. An event's `agent` and tool.approve's carry it.
AGENT_PATH: Final = r"^[1-9][0-9]*(\.[1-9][0-9]*)*$"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class TokenUsage(_Model):
    """Tokens a completion cost, as the provider reported them. null: not reported, not 0.

    A copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.
    A unit test fails when the two drift apart.
    """

    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cache_read_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    reasoning_tokens: NonNegativeInt | None = None


type SessionState = Literal["idle", "running", "waiting"]
type TurnOutcome = Literal["finished", "failed", "cancelled"]
# A copy of hare_code.agent.approval.Decision; a unit test fails when they drift apart.
type Decision = Literal["allow", "allow_session", "deny"]
# Whether a session has a tool that changes things, and who decides each call: bash
# (docs/design/bash.md 4.1) and write_file (docs/design/files.md 5.1; edit_file goes by it)
# each have one.
type ToolMode = Literal["ask", "allow", "off"]


class SessionSummary(_Model):
    """One session as the overview shows it: its state, never the content of its turns.

    Every field is required, null included, so a snapshot never leaves a reader guessing.
    A running session has started at least one turn, and last_outcome is null exactly
    when no turn has ended yet.
    """

    session_id: SessionId
    workspace: str = Field(description="As in session.create's result")
    llm_name: str = Field(description="As in session.create's result")
    state: SessionState = Field(
        description="running: a turn is in progress; waiting: it is, and waits for someone "
        "to approve a command (tool.approve)"
    )
    turns: NonNegativeInt = Field(description="Turns started so far, the running one included")
    last_outcome: TurnOutcome | None = Field(
        description="How the latest ended turn ended; null until one has"
    )
    usage: TokenUsage | None = Field(
        description="Summed over the session's turns; null when the LLM reports none"
    )

    @model_validator(mode="after")
    def _state_is_possible(self) -> Self:
        in_turn = self.state != "idle"
        if in_turn and self.turns == 0:
            raise ValueError("a running session has started a turn")
        ended = self.turns - (1 if in_turn else 0)
        if (self.last_outcome is None) != (ended == 0):
            raise ValueError("last_outcome is null exactly when no turn has ended")
        return self

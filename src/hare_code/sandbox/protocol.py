"""What hare-core and a sandbox's runner say to each other (docs/design/cloud-native-phase5.md 3.2).

JSON-RPC 2.0 over WebSocket, as clients speak to hare-core, but a protocol of its own: both
ends are the same image, so it needs no compatibility and is not in WIRE_PROTOCOL.md.

A connection carries one request and its reply, one step of one tool call:

    tool.subject    where the path the call names really is
    tool.describe   what the person approving sees
    tool.run        the call itself
    skill.read      a project skill's SKILL.md

hare-core closing the connection early is a cancel. The token is in the handshake's
Authorization header, as in docs/adr/0008-websocket-and-token-auth.md.

An expected failure (ToolError) is the error TOOL_FAILED, whose message goes to the model.
The replies come from where the model's commands run, so hare-core trusts none of them:
these models bound what it accepts, and say only what it has to be told.
"""

from typing import ClassVar, Final, Literal

from pydantic import Base64Bytes, BaseModel, ConfigDict, Field, JsonValue

from hare_code.protocol.transport import MAX_LINE_BYTES

DEFAULT_SANDBOX_PORT: Final = 7439

TOOL_FAILED: Final = 2001
"""The tool raised ToolError (or the skill SkillError); hare-core's own codes are 1001 on."""

CANNOT_START: Final = 2002
"""The runner can start no process, nor will it again: the sandbox has to be replaced."""

MAX_REPLY_BYTES: Final = MAX_LINE_BYTES - 64 * 1024
"""The longest reply hare-core reads. Shorter than a line, because a diff goes on to the
clients inside an event, which must still fit on theirs."""

MAX_PATH_CHARS: Final = 10_000


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ToolStep(_Message):
    """tool: a tool's name. input: its arguments, which hare-core has validated already."""

    tool: str
    input: dict[str, JsonValue]


class SubjectStep(ToolStep):
    METHOD: ClassVar[str] = "tool.subject"


class DescribeStep(ToolStep):
    METHOD: ClassVar[str] = "tool.describe"


class Approved(_Message):
    """That a person, or a rule, approved the call, and what it was described from
    (Shown.base). The rest of what they saw is not the sandbox's business."""

    base: str | None


class RunStep(ToolStep):
    METHOD: ClassVar[str] = "tool.run"

    call_id: str
    approved: Approved | None  # None: the call needed no approval


class SkillStep(_Message):
    METHOD: ClassVar[str] = "skill.read"

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")


type Step = SubjectStep | DescribeStep | RunStep | SkillStep


class SubjectReply(_Message):
    """Only ever a path: any other kind of subject is hare-core's to say (Tool.input_only)."""

    text: str = Field(max_length=MAX_PATH_CHARS)
    kind: Literal["path"] = "path"


class DescribeReply(_Message):
    """approval.Shown."""

    command: str = Field(max_length=MAX_PATH_CHARS)
    description: str = Field(max_length=1000)
    warnings: tuple[str, ...] = Field((), max_length=10)
    diff: str | None = None
    base: str | None = Field(None, max_length=200)


class RunReply(_Message):
    output: str


class SkillReply(_Message):
    """skills.SkillFile."""

    target: str = Field(max_length=MAX_PATH_CHARS)
    head: Base64Bytes
    size: int = Field(ge=0)


type Reply = SubjectReply | DescribeReply | RunReply | SkillReply

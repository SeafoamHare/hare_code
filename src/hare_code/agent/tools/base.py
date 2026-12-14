"""What a tool is: its input model, the function that runs it, and the context it runs in.

A tool only writes its own logic. ToolRegistry does the shared work around it: looks it
up, validates the input against `input_model`, applies the timeout, turns failures into
error results and caps the output.

    class ReadFileInput(BaseModel):
        path: str = Field(description="File path, relative to the workspace root")

    async def read_file(args: ReadFileInput, ctx: ToolContext) -> str:
        path = ctx.resolve(args.path)   # ToolError if it leaves the workspace
        ...

    READ_FILE = Tool("read_file", "Read a text file", ReadFileInput, read_file, read_only=True)
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hare_code.agent.tasks import TaskStore

# The tool-name rule of the Anthropic API.
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")


class ToolSpec(BaseModel):
    """What the model is told about a tool. input_schema is a JSON Schema object."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str = Field(min_length=1)
    description: str
    input_schema: dict[str, JsonValue]


class ToolError(Exception):
    """An expected failure (missing file, path outside the workspace).

    The message goes to the model verbatim, so say what went wrong and, where possible,
    what to do instead. Any other exception is treated as a bug in the tool.
    """


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Where a session's tools run. S2 gives each session its own.

    `workspace` is resolved on construction; every path a tool touches goes through
    `resolve`, which keeps it inside.

    `tasks` is the session's task list (agent/tasks), or None when the session has none;
    the task tools are only offered when it is set.
    """

    workspace: Path
    tasks: TaskStore | None = None

    def __post_init__(self) -> None:
        resolved = self.workspace.resolve()
        if not resolved.is_dir():
            raise ValueError(f"workspace is not a directory: {self.workspace}")
        object.__setattr__(self, "workspace", resolved)

    def resolve(self, path: str) -> Path:
        """Join a relative path to the workspace; absolute paths are taken as they are.

        Symlinks are followed, so a link that points outside the workspace is refused too.
        """
        full = (self.workspace / path).resolve()
        if not full.is_relative_to(self.workspace):
            raise ToolError(f"path is outside the workspace: {path}")
        return full


@dataclass(frozen=True, slots=True)
class Tool[I: BaseModel]:
    """A tool the model can call.

    `input_model` is both the schema the model sees and the validator for what it sends.
    Leave it non-strict: models sometimes send "10" for 10, and accepting that saves a
    wasted round. Set extra="forbid" so the schema says additionalProperties: false.

    `read_only` is not used yet; permission prompts and parallel runs will rely on it.
    """

    name: str
    description: str
    input_model: type[I]
    func: Callable[[I, ToolContext], Awaitable[str]]
    read_only: bool = False
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError(f"tool name must match {_NAME.pattern}: {self.name!r}")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.input_model.model_json_schema(),
        )

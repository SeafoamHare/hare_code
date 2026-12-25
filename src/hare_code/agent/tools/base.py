"""What a tool is: its params model, the function that runs it, and the context it runs in.

A tool only writes its own logic. ToolRegistry does the shared work around it: looks it
up, validates the input against `params_model`, has an Executor run it under its timeout,
turns failures into error results and caps the output.

Every tool also says what it is (docs/design/tool-safety.md): what its parameters look
like (`params_model`), what it can change (`effect`) and whether running it twice is safe
(`idempotent`). A tool that does not say is taken as the most dangerous kind:
Effect.SYSTEM, not idempotent. It also says where it runs when the session has a sandbox
(`runs_in`, docs/adr/0013-run-commands-in-a-sandbox-pod.md); one that does not is not run
there at all.

    class ReadFileInput(BaseModel):
        path: str = Field(description="File path, relative to the workspace root")

    async def read_file(args: ReadFileInput, ctx: ToolContext) -> str:
        path = ctx.resolve(args.path)   # ToolError if it leaves the workspace
        ...

    READ_FILE = Tool(
        "read_file", "Read a text file", ReadFileInput, read_file,
        effect=Effect.READ, idempotent=True, runs_in="sandbox",
    )
"""

import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hare_code.agent.approval import Approver, Shown
from hare_code.agent.policy import Policy, Subject
from hare_code.agent.tasks import TaskStore
from hare_code.agent.tools.shell import Shell

if TYPE_CHECKING:  # agent.memory reaches agent.llm, which imports this package
    from hare_code.agent.memory import Memory
    from hare_code.agent.skills import SkillSet
    from hare_code.agent.subagents.spawner import Spawner  # it imports this package
    from hare_code.agent.tools.executor import Executor  # it imports this module

# The tool-name rule of the Anthropic API.
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")

CURRENT_CALL_ID: ContextVar[str] = ContextVar("current_call_id", default="-")
"""The id of the tool call running in this task, set by LocalExecutor (bash puts it in
HARE_BASH_RUN)."""

CURRENT_TURN: ContextVar[int] = ContextVar("current_turn", default=1)
"""The turn of the tool call running in this task, set by LocalExecutor with
CURRENT_CALL_ID (the agent tool names it in subagent.started)."""

CURRENT_SHOWN: ContextVar[Shown | None] = ContextVar("current_shown", default=None)
"""What the person approved for the call running in this task (None: it needed no
approval), set by LocalExecutor; write_file and edit_file check its `base` before
writing."""


class Effect(IntEnum):
    """What a tool can change, from least to most dangerous; compare them with < and >=.

    READ       changes nothing
    SESSION    only this session's own state (its task list)
    WORKSPACE  files in the workspace
    SYSTEM     anything at all: files outside the workspace, processes, the network.
               Also what a tool that does not declare its effect is taken to do.
    """

    READ = 1
    SESSION = 2
    WORKSPACE = 3
    SYSTEM = 4


type Place = Literal["core", "sandbox"]
"""Where a tool runs when its session has a sandbox: in hare-core's own process, or in the
sandbox. Without a sandbox every tool runs in this process."""


ASK_FROM = Effect.WORKSPACE
"""The least effect a person approves first (docs/design/tool-safety.md 6): files the
user would find changed, or more. READ and SESSION run without asking."""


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


class CannotStart(ToolError):
    """The process that runs the tools can start no more processes. In a sandbox it never
    will again (a fork bomb): only a new sandbox helps."""


# After a call that stopped midway, whether running it again is safe: the tool's
# `idempotent` (docs/design/tool-safety.md 7).
RERUN_SAFE = "It is idempotent: running it again is safe."
RERUN_CHECK = "It may have partly completed: check what it did before you run it again."


def rerun_note(idempotent: bool) -> str:
    return RERUN_SAFE if idempotent else RERUN_CHECK


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Where a session's tools run; hare-core gives each session its own.

    `workspace` is resolved on construction; every path a tool touches goes through
    `resolve`, which keeps it inside.

    `tasks` is the session's task list (agent/tasks), or None when the session has none;
    the task tools are only offered when it is set. `shell` is the same for bash.

    `memory` is what the session started with (agent/memory.py); the memory tools are
    offered only when its root is set.

    `skills` is what the session found (agent/skills.py); the skill tool is offered only
    when it has a skill to load.

    `policy` decides whether each call runs, is refused, or waits for a person
    (agent/policy.py); by default only DEFAULT_RULES, and every tool that needs approval
    asks. `approver` is that person (agent/approval.py). None: nobody can answer, so the
    calls that would wait for one are refused.

    `subagents` starts this agent's subagents (agent/subagents/spawner.py); the agent tool
    needs it. None: this agent cannot start any.

    `executor` is where the tools' own code runs (agent/tools/executor.py). None: in this
    process.

    `sandboxed`: the workspace belongs to the session's sandbox (sandbox.client.sandboxed
    sets it, with the executor). This process then never touches it: `resolve` raises, and
    ToolRegistry keeps no working copy of what runs in the sandbox.
    """

    workspace: Path
    tasks: TaskStore | None = None
    shell: Shell | None = None
    approver: Approver | None = None
    policy: Policy = field(default_factory=Policy)
    memory: "Memory | None" = None
    subagents: "Spawner | None" = None
    skills: "SkillSet | None" = None
    executor: "Executor | None" = None
    sandboxed: bool = False

    def __post_init__(self) -> None:
        if self.sandboxed:  # resolved before the sandbox was there; not looked at again
            if self.executor is None:
                raise ValueError("a sandboxed context needs an executor")
            return
        resolved = self.workspace.resolve()
        if not resolved.is_dir():
            raise ValueError(f"workspace is not a directory: {self.workspace}")
        object.__setattr__(self, "workspace", resolved)

    def resolve(self, path: str) -> Path:
        """Join a relative path to the workspace; absolute paths are taken as they are.

        Symlinks are followed, so a link that points outside the workspace is refused too.
        """
        if self.sandboxed:
            raise RuntimeError("only the session's sandbox may touch its workspace")
        full = (self.workspace / path).resolve()
        if not full.is_relative_to(self.workspace):
            raise ToolError(f"path is outside the workspace: {path}")
        return full

    def path_subject(self, path: str) -> Subject:
        """The subject of a call on `path` (Tool.subject): where it really is, relative to
        the workspace, so ./.env, src/../.env and a link to .env are all .env."""
        return Subject(self.resolve(path).relative_to(self.workspace).as_posix(), "path")


@dataclass(frozen=True, slots=True)
class Tool[I: BaseModel]:
    """A tool the model can call.

    `params_model` is both the schema the model sees and the validator for what it sends.
    Leave it non-strict: models sometimes send "10" for 10, and accepting that saves a
    wasted round. Set extra="forbid" so the schema says additionalProperties: false.

    `effect`: the most the tool can change, over every input it accepts (Effect).
    `idempotent`: running the same call twice leaves the same state as running it once;
    what it answers may differ. Like `effect`, it holds for every input: write_file is not
    idempotent, because mode=append is not. Both default to the most dangerous value, so
    a tool that does not declare them is treated like bash.

    `read_only` and `needs_approval` follow from `effect`. A tool cannot ask for approval,
    or skip it, any other way: to be asked about, declare a larger effect. With
    `needs_approval`, ToolRegistry asks the context's approver before every run;
    parallel runs will rely on `read_only`.

    `subject` says what a call acts on (agent/policy.py's Subject): the path a file tool
    reads or writes, the command bash runs. Rules match it, and allow_session remembers
    it. Without one, only a rule naming the whole tool matches the tool's calls. It may
    raise ToolError, as for a path outside the workspace.

    `describe` turns the validated input into what the person approving sees; without
    it they see the input as JSON. It may read what the call would change (write_file
    reads the file to show a diff), and may raise ToolError for a call that cannot
    succeed: the model gets that error and nobody is asked.

    `input_schema`: the schema the model sees, sent as it is, in place of the one
    `params_model` makes. For a tool whose schema comes from elsewhere, as an MCP
    server's does (docs/design/mcp.md 5.2); its `params_model` then accepts any object,
    and whoever runs the call checks the arguments.

    `runs_in`: where the tool runs when the session has a sandbox (Place). None, not
    declared: nowhere, the call is refused. `input_only`: its subject and describe look at
    the input alone, never at the workspace, so they stay in hare-core even when the tool
    runs in the sandbox: a sandbox that was tampered with must not get to say which command
    it was asked to run.

    `judged_as`: another tool whose rules, mode and "for this session" hold for this one
    too, for a second way to do the same thing (edit_file: write_file). So a user who
    denied, or allowed, the first has said so for both. A rule may still name this tool
    alone.
    """

    name: str
    description: str
    params_model: type[I]
    func: Callable[[I, ToolContext], Awaitable[str]]
    effect: Effect = Effect.SYSTEM
    idempotent: bool = False
    timeout_s: float = 30.0
    describe: Callable[[I, "ToolContext"], Awaitable[Shown]] | None = None
    subject: Callable[[I, "ToolContext"], Awaitable[Subject]] | None = None
    input_schema: dict[str, JsonValue] | None = field(default=None, hash=False)
    runs_in: Place | None = None
    input_only: bool = False
    judged_as: str | None = None

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError(f"tool name must match {_NAME.pattern}: {self.name!r}")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    @property
    def read_only(self) -> bool:
        return self.effect is Effect.READ

    @property
    def needs_approval(self) -> bool:
        return self.effect >= ASK_FROM

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=(
                self.input_schema
                if self.input_schema is not None
                else self.params_model.model_json_schema()
            ),
        )

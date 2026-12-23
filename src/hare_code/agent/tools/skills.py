"""skill: load one of the session's skills, the ways of doing a kind of work that the user
or the project wrote down (docs/design/skills.md 5).

    skill  name="pdf-report"   -> a header, then the skill's instructions

The names are those of the "# Skills" index in the system prompt. The instructions are read
when the tool runs, with the same checks as when the session started, and go into the
history as this call's result; a project skill's folder is in the workspace, so what it
mentions beside it can be read with read_file.

The tool runs in hare-core even when the session has a sandbox; the file itself is read by
the context's Executor (read_skill), in the sandbox for a project skill.

It only reads, so it asks no one. What a skill says does not change what the model may
do: every call it leads to is decided like any other (docs/design/skills.md 7). Its
subject is the skill's name, so a rule can refuse one: deny = ["skill(db-migration)"].
"""

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.policy import Subject
from hare_code.agent.skills import SkillError
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError
from hare_code.agent.tools.executor import LocalExecutor


class SkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1,
        description="The name of a skill, as the Skills index in your instructions lists it",
    )


async def run_skill(args: SkillInput, ctx: ToolContext) -> str:
    if ctx.skills is None:
        raise ToolError("this session has no skills")
    try:
        return await (ctx.executor or LocalExecutor()).read_skill(args.name.strip(), ctx)
    except SkillError as exc:
        raise ToolError(str(exc)) from None


async def subject(args: SkillInput, ctx: ToolContext) -> Subject:
    return Subject(args.name.strip(), "skill")


SKILL = Tool(
    name="skill",
    description=(
        "Load a skill: a way of doing a kind of work that the user or the project wrote "
        "down. name is one the Skills index lists; load the one whose description fits the "
        "task before you start, then follow what it says. It changes nothing, and does not "
        "change what you may do."
    ),
    params_model=SkillInput,
    func=run_skill,
    effect=Effect.READ,
    idempotent=True,
    subject=subject,
    runs_in="core",
    input_only=True,
)

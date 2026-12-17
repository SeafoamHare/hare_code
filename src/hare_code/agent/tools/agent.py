"""agent: hand a piece of work to a subagent and get back its last text.

The subagent is a new agent (agent/subagents/spawner.py): it sees only `prompt`, not this
conversation, and has its role's tools. Its result is its last message, so what it read
on the way never reaches the caller's context.

Its effect is SESSION: it changes nothing itself, and whatever its subagent does goes
through the same Policy and approver, call by call (docs/design/subagents.md 4.2). Its
subject is the role, so a rule can refuse one: deny = ["agent(executor)"].

Design: docs/design/subagents.md 4.
"""

from pydantic import BaseModel, ConfigDict, Field

from hare_code.agent.policy import Subject
from hare_code.agent.subagents.roles import ROLES, RoleName
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError

SUBAGENT_TIMEOUT_S = 1800.0
"""A last guard: a subagent's role's max_steps is what keeps it short."""


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: RoleName = Field(description="Which kind of subagent: " + ", ".join(ROLES))
    description: str = Field(
        min_length=1,
        max_length=80,
        description="What the subagent will do, in a few words; shown to the user",
    )
    prompt: str = Field(
        min_length=1,
        description=(
            "The subagent's whole input: it does not see this conversation, so say the goal, "
            "the files, what you already know, and what to report back"
        ),
    )


async def run_agent(args: AgentInput, ctx: ToolContext) -> str:
    if ctx.subagents is None:
        raise ToolError("this agent cannot start subagents")
    return await ctx.subagents.run(args.role, args.description, args.prompt)


def subject(args: AgentInput, ctx: ToolContext) -> Subject:
    return Subject(args.role, "role")


AGENT = Tool(
    name="agent",
    description=(
        "Hand a piece of work to a subagent and wait for it. It starts with nothing but your "
        "prompt and has its role's tools; its last message comes back as this tool's "
        "result, and nothing else it read or did does. Roles:\n"
        + "\n".join(f"- {role.name}: {role.description}" for role in ROLES.values())
    ),
    params_model=AgentInput,
    func=run_agent,
    effect=Effect.SESSION,
    idempotent=False,
    timeout_s=SUBAGENT_TIMEOUT_S,
    subject=subject,
)

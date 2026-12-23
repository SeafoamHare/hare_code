"""agent: hand a piece of work to a subagent and get back its last text; agent_result: get
the answer of one that runs in the background.

The subagent is a new agent (agent/subagents/spawner.py): it sees only `prompt`, not this
conversation, and has its role's tools. Its result is its last message, so what it read
on the way never reaches the caller's context.

With background=true, agent returns the subagent's id at once and the caller goes on;
agent_result(id) answers what agent would have, or that it still runs. Only roles that
change nothing may run in the background (roles.Role.background).

agent's effect is SESSION: it changes nothing itself, and whatever its subagent does goes
through the same Policy and approver, call by call (docs/design/subagents.md 4.2). Its
subject is the role, so a rule can refuse one: deny = ["agent(executor)"]. agent_result
only reads what a subagent already said, so it is READ and idempotent: the same answer
every time.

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
    background: bool = Field(
        default=False,
        description=(
            "Return at once with the subagent's id, and get its answer later with "
            "agent_result; only for "
            + " and ".join(role.name for role in ROLES.values() if role.background)
        ),
    )


class AgentResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, description="As agent returned it, e.g. 1 or 1.2")
    wait: bool = Field(
        default=False, description="Wait until it ends; false answers at once if it still runs"
    )


async def run_agent(args: AgentInput, ctx: ToolContext) -> str:
    if ctx.subagents is None:
        raise ToolError("this agent cannot start subagents")
    if not args.background:
        return await ctx.subagents.run(args.role, args.description, args.prompt)
    path = ctx.subagents.start(args.role, args.description, args.prompt)
    return f'started agent {path} ({args.role}). Get its answer with agent_result(id="{path}").'


async def agent_result(args: AgentResultInput, ctx: ToolContext) -> str:
    if ctx.subagents is None:
        raise ToolError("this agent cannot start subagents, so it has no answers to get")
    return await ctx.subagents.result(args.id, wait=args.wait)


async def subject(args: AgentInput, ctx: ToolContext) -> Subject:
    return Subject(args.role, "role")


AGENT = Tool(
    name="agent",
    description=(
        "Hand a piece of work to a subagent and wait for it. It starts with nothing but your "
        "prompt and has its role's tools; its last message comes back as this tool's "
        "result, and nothing else it read or did does. With background=true you get its id "
        "at once and go on; get its answer with agent_result. Roles:\n"
        + "\n".join(f"- {role.name}: {role.description}" for role in ROLES.values())
    ),
    params_model=AgentInput,
    func=run_agent,
    effect=Effect.SESSION,
    idempotent=False,
    timeout_s=SUBAGENT_TIMEOUT_S,
    subject=subject,
    runs_in="core",
)


AGENT_RESULT = Tool(
    name="agent_result",
    description=(
        "Get the answer of a subagent you started with agent(background=true): its last "
        "message, why it failed, or that it still runs. wait=true waits until it ends."
    ),
    params_model=AgentResultInput,
    func=agent_result,
    effect=Effect.READ,
    idempotent=True,
    timeout_s=SUBAGENT_TIMEOUT_S,
    runs_in="core",
)

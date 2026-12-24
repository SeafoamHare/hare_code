"""task_create, task_get, task_update, task_list: the model's own task list.

    task_create  subject="Draft the section" blocked_by=[1, 2]
                 Created task #3: Draft the section (blocked by #1, #2)
    task_update  id=3 status="in_progress"
                 #3 cannot be started: it is blocked by #1 (pending), #2 (pending)
    task_list
                 #1 [completed]   Read README
                 #2 [in_progress] Read RUNBOOK
                 #3 [pending]     Draft the section (blocked by #2)

The rules live in agent/tasks; a refused change comes back as a ToolError with one line per
broken rule, so the model can fix it and try again. Design: docs/design/tasks.md.
"""

from collections.abc import Iterable, Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints

from hare_code.agent.tasks import (
    MAX_DESCRIPTION_CHARS,
    MAX_SUBJECT_CHARS,
    Task,
    TaskChange,
    TaskError,
    TaskStore,
    blocks,
)
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError

# A plain alias, not `type`: the enum is inlined in the schema instead of a $ref.
Status = Literal["pending", "in_progress", "completed"]


def _plain_id(value: object) -> object:
    """Models write 3, "3" and "#3" for the same task; all three mean "3"."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return value.strip().removeprefix("#")
    return value  # left for validation to refuse


TaskIdInput = Annotated[
    str,
    BeforeValidator(_plain_id),
    StringConstraints(pattern=r"^[1-9][0-9]*$"),
    Field(description="Task id, e.g. 3"),
]
Subject = Annotated[str, Field(min_length=1, max_length=MAX_SUBJECT_CHARS)]


class TaskCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: Subject = Field(description="What to do, in the imperative: 'Add the parser'")
    description: str = Field(
        "", max_length=MAX_DESCRIPTION_CHARS, description="Details, and how to tell it is done"
    )
    active_form: Subject | None = Field(
        None, description="Shown while it is in progress: 'Adding the parser'. Default: subject"
    )
    blocked_by: list[TaskIdInput] = Field(
        default_factory=list, description="Tasks that must be completed before this one starts"
    )


class TaskGetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: TaskIdInput


class TaskUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: TaskIdInput
    status: Status | None = None
    subject: Subject | None = None
    description: str | None = Field(None, max_length=MAX_DESCRIPTION_CHARS)
    active_form: Subject | None = None
    add_blocked_by: list[TaskIdInput] = Field(default_factory=list)
    remove_blocked_by: list[TaskIdInput] = Field(default_factory=list)


class TaskListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Status | None = Field(None, description="Only tasks with this status")


async def task_create(args: TaskCreateInput, ctx: ToolContext) -> str:
    try:
        task = await _store(ctx).create(
            subject=args.subject,
            description=args.description,
            active_form=args.active_form,
            blocked_by=args.blocked_by,
        )
    except TaskError as exc:
        raise ToolError(str(exc)) from None
    blocked = f" (blocked by {_ids(task.blocked_by)})" if task.blocked_by else ""
    return f"Created task #{task.id}: {task.subject}{blocked}"


async def task_get(args: TaskGetInput, ctx: ToolContext) -> str:
    try:
        tasks = await _store(ctx).snapshot()
    except TaskError as exc:
        raise ToolError(str(exc)) from None
    task = tasks.get(args.id)
    if task is None:
        raise ToolError(f"task #{args.id} does not exist")
    lines = [
        f"#{task.id} {task.subject}",
        f"status: {task.status}",
        f"blocked by: {_with_status(tasks[b] for b in task.blocked_by)}",
        f"blocks: {_with_status(blocks(tasks, task.id))}",
    ]
    if task.description:
        lines += ["", task.description]
    return "\n".join(lines)


async def task_update(args: TaskUpdateInput, ctx: ToolContext) -> str:
    change = TaskChange(
        status=args.status,
        subject=args.subject,
        description=args.description,
        active_form=args.active_form,
        add_blocked_by=tuple(args.add_blocked_by),
        remove_blocked_by=tuple(args.remove_blocked_by),
    )
    try:
        result = await _store(ctx).update(args.id, change)
    except TaskError as exc:
        raise ToolError(str(exc)) from None
    task = result.task
    lines = [f"Updated task #{task.id}: [{task.status}] {task.subject}"]
    lines += [f"Removed blocker #{t.id} ({t.status}) from #{task.id}" for t in result.removed]
    lines += [f"Now unblocked: #{t.id} {t.subject}" for t in result.unblocked]
    return "\n".join(lines)


async def task_list(args: TaskListInput, ctx: ToolContext) -> str:
    try:
        tasks = await _store(ctx).snapshot()
    except TaskError as exc:
        raise ToolError(str(exc)) from None
    shown = [
        tasks[task_id]
        for task_id in sorted(tasks, key=int)
        if args.status is None or tasks[task_id].status == args.status
    ]
    if not shown:
        return f"(no {args.status} tasks)" if args.status else "(no tasks)"
    return "\n".join(_line(task, tasks) for task in shown)


def _store(ctx: ToolContext) -> TaskStore:
    if ctx.tasks is None:
        raise ToolError("the task list is not available in this session")
    return ctx.tasks


def _line(task: Task, tasks: Mapping[str, Task]) -> str:
    status = f"[{task.status}]".ljust(len("[in_progress]"))
    waiting = [b for b in task.blocked_by if tasks[b].status != "completed"]
    blocked = f" (blocked by {_ids(waiting)})" if waiting else ""
    return f"#{task.id} {status} {task.subject}{blocked}"


def _ids(ids: Iterable[str]) -> str:
    return ", ".join(f"#{task_id}" for task_id in ids)


def _with_status(tasks: Iterable[Task]) -> str:
    return ", ".join(f"#{t.id} ({t.status})" for t in tasks) or "none"


TASK_CREATE = Tool(
    name="task_create",
    description=(
        "Add a task to your task list for this session. For work with three or more steps, "
        "create a task per step before you start, and use blocked_by for steps that must "
        "wait for others. New tasks are pending."
    ),
    params_model=TaskCreateInput,
    func=task_create,
    effect=Effect.SESSION,
    runs_in="core",
)

TASK_GET = Tool(
    name="task_get",
    description="Show one task: its status, description, what blocks it and what it blocks.",
    params_model=TaskGetInput,
    func=task_get,
    effect=Effect.READ,
    idempotent=True,
    runs_in="core",
)

TASK_UPDATE = Tool(
    name="task_update",
    description=(
        "Change a task. Set status in_progress just before you start it and completed as "
        "soon as it is done; do not save updates for later. A task cannot start or be "
        "completed until every task in its blocked_by is completed. Work on one task at a "
        "time. add_blocked_by and remove_blocked_by change its blockers."
    ),
    params_model=TaskUpdateInput,
    func=task_update,
    effect=Effect.SESSION,
    idempotent=True,
    runs_in="core",
)

TASK_LIST = Tool(
    name="task_list",
    description=(
        "List your tasks with their status and open blockers. Call it before you say the "
        "work is done, to check nothing is left."
    ),
    params_model=TaskListInput,
    func=task_list,
    effect=Effect.READ,
    idempotent=True,
    runs_in="core",
)

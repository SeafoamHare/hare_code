"""A task as it is stored, one JSON file per task, and the change an update makes to it.

    {"version": 1, "id": "3", "subject": "Add TaskStore", "description": "...",
     "active_form": "Adding TaskStore", "status": "pending", "blocked_by": ["1", "2"],
     "created_at": "2026-12-14T10:00:00+08:00", "updated_at": "2026-12-14T10:00:00+08:00"}

Only `blocked_by` is stored; which tasks a task blocks is worked out when reading, so a
change never has to write two files (docs/design/tasks.md section 2).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

type TaskStatus = Literal["pending", "in_progress", "completed"]

# A task that is in one of these has started: its blockers must all be completed (I3).
STARTED: frozenset[TaskStatus] = frozenset({"in_progress", "completed"})

MAX_SUBJECT_CHARS = 200
MAX_DESCRIPTION_CHARS = 10_000

TaskId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$")]


class TaskError(Exception):
    """A task operation that was refused. The message is written for the model to read."""


class Task(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Literal[1] = 1
    id: TaskId
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT_CHARS)
    description: str = Field(max_length=MAX_DESCRIPTION_CHARS)
    active_form: str = Field(min_length=1, max_length=MAX_SUBJECT_CHARS)
    status: TaskStatus
    blocked_by: tuple[TaskId, ...]
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def _blocked_by_is_sorted(self) -> Self:
        if self.blocked_by != sort_ids(self.blocked_by):
            raise ValueError("blocked_by must be sorted by number, without repeats")
        return self


@dataclass(frozen=True, slots=True)
class TaskChange:
    """What one task_update asks for. None and () leave that part as it is."""

    status: TaskStatus | None = None
    subject: str | None = None
    description: str | None = None
    active_form: str | None = None
    add_blocked_by: tuple[str, ...] = ()
    remove_blocked_by: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return self == TaskChange()


def sort_ids(ids: Iterable[str]) -> tuple[str, ...]:
    """Unique and in numeric order, so #10 comes after #9."""
    return tuple(sorted(set(ids), key=int))


def apply_change(task: Task, change: TaskChange, now: datetime) -> Task:
    """The task with `change` applied. The rules are not checked here: see rules.check.

    Adding a blocker that is already there, or removing one that is not, changes nothing,
    so a retried update is harmless.
    """
    if change.is_empty():
        raise TaskError(
            "nothing to update: give status, subject, description, active_form, "
            "add_blocked_by or remove_blocked_by"
        )
    both = sort_ids(set(change.add_blocked_by) & set(change.remove_blocked_by))
    if both:
        raise TaskError(f"{_ids(both)} is in both add_blocked_by and remove_blocked_by")
    blocked_by = (set(task.blocked_by) | set(change.add_blocked_by)) - set(change.remove_blocked_by)
    fields = task.model_dump()
    fields.update(
        {
            key: value
            for key, value in (
                ("status", change.status),
                ("subject", change.subject),
                ("description", change.description),
                ("active_form", change.active_form),
            )
            if value is not None
        }
    )
    fields["updated_at"] = now
    try:
        fields["blocked_by"] = sort_ids(blocked_by)
        return Task.model_validate(fields)
    except ValueError as exc:  # int() of a bad id, or the model refusing a field
        raise TaskError(f"invalid task: {describe(exc)}") from None


def describe(exc: ValueError) -> str:
    """One line for the model: which field, and what is wrong with it."""
    if not isinstance(exc, ValidationError):
        return str(exc)
    parts = []
    for error in exc.errors(include_url=False):
        where = ".".join(str(part) for part in error["loc"]) or "task"
        parts.append(f"{where}: {error['msg']}")
    return "; ".join(parts)


def _ids(ids: Iterable[str]) -> str:
    return ", ".join(f"#{task_id}" for task_id in ids)

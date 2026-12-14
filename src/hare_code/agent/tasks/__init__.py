"""The model's own task list: one JSON file per task, with dependency rules.

    model.py   Task, TaskChange, apply_change
    rules.py   the invariants I1-I3, checked before anything is written
    store.py   TaskStore: the files, written so a refused change leaves them as they were (I4)

Design: docs/design/tasks.md.
"""

from hare_code.agent.tasks.model import (
    MAX_DESCRIPTION_CHARS,
    MAX_SUBJECT_CHARS,
    STARTED,
    Task,
    TaskChange,
    TaskError,
    TaskStatus,
    apply_change,
    sort_ids,
)
from hare_code.agent.tasks.rules import (
    Violation,
    blocks,
    check,
    newly_unblocked,
    next_steps,
    validate_all,
    waiting_on,
)
from hare_code.agent.tasks.store import MAX_TASKS, TaskFileError, TaskStore, UpdateResult

__all__ = [
    "MAX_DESCRIPTION_CHARS",
    "MAX_SUBJECT_CHARS",
    "MAX_TASKS",
    "STARTED",
    "Task",
    "TaskChange",
    "TaskError",
    "TaskFileError",
    "TaskStatus",
    "TaskStore",
    "UpdateResult",
    "Violation",
    "apply_change",
    "blocks",
    "check",
    "newly_unblocked",
    "next_steps",
    "sort_ids",
    "validate_all",
    "waiting_on",
]

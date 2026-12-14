"""TaskStore: one session's task list, one JSON file per task.

    <directory>/1.json, 2.json, ...

Every operation reads the whole directory again: the files are the only truth, so a file
someone edited by hand is seen, and checked, at once. Nothing is cached.

A change is checked against the rules before anything is written, and then written to a
hidden temporary file that replaces (or, for a new task, links to) the real one, so a
refused or failed change leaves every file as it was (I4).

Files are read and written in a thread: hare-core runs every session on one event loop.
"""

import asyncio
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from hare_code.agent.tasks.model import (
    STARTED,
    Task,
    TaskChange,
    TaskError,
    apply_change,
    describe,
    sort_ids,
)
from hare_code.agent.tasks.rules import (
    Violation,
    check,
    newly_unblocked,
    next_steps,
    validate_all,
    waiting_on,
)

log = logging.getLogger(__name__)

MAX_TASKS = 200

_FILE_NAME = re.compile(r"([1-9][0-9]*)\.json")


class TaskFileError(TaskError):
    """A task file that cannot be read or written; the message names the file."""


@dataclass(frozen=True, slots=True)
class UpdateResult:
    task: Task
    unblocked: tuple[Task, ...]  # pending tasks this change left with no open blocker
    # Blockers this change took away, as they were: removing one is allowed, so it is
    # made visible instead (docs/design/tasks.md 4.4, point 3).
    removed: tuple[Task, ...] = ()


def _now() -> datetime:
    return datetime.now().astimezone()


class TaskStore:
    def __init__(
        self,
        directory: Path,
        *,
        clock: Callable[[], datetime] = _now,
        max_tasks: int = MAX_TASKS,
    ) -> None:
        self._directory = directory
        self._clock = clock
        self._max_tasks = max_tasks
        # Tools run one at a time today; this keeps writes in order once read-only ones
        # run in parallel, so two creates never pick the same id.
        self._lock = asyncio.Lock()

    @property
    def directory(self) -> Path:
        return self._directory

    async def create(
        self,
        *,
        subject: str,
        description: str = "",
        active_form: str | None = None,
        blocked_by: Iterable[str] = (),
    ) -> Task:
        async with self._lock:
            return await asyncio.to_thread(
                self._create, subject, description, active_form, tuple(blocked_by)
            )

    async def get(self, task_id: str) -> Task:
        return _find(await self.snapshot(), task_id)

    async def update(self, task_id: str, change: TaskChange) -> UpdateResult:
        async with self._lock:
            return await asyncio.to_thread(self._update, task_id, change)

    async def list_tasks(self) -> tuple[Task, ...]:
        """Every task, by id."""
        tasks = await self.snapshot()
        return tuple(tasks[task_id] for task_id in sort_ids(tasks))

    async def snapshot(self) -> dict[str, Task]:
        """Every task by id, as one consistent read (what task_get needs to show `blocks`)."""
        async with self._lock:
            return await asyncio.to_thread(self._load)

    # ---- in a thread, under the lock ----

    def _create(
        self, subject: str, description: str, active_form: str | None, blocked_by: tuple[str, ...]
    ) -> Task:
        tasks = self._load()
        if len(tasks) >= self._max_tasks:
            raise TaskError(f"the task list is full: it holds at most {self._max_tasks} tasks")
        task_id = str(max((int(i) for i in tasks), default=0) + 1)
        now = self._clock()
        try:
            task = Task(
                id=task_id,
                subject=subject,
                description=description,
                active_form=active_form if active_form is not None else subject,
                status="pending",
                blocked_by=sort_ids(blocked_by),
                created_at=now,
                updated_at=now,
            )
        except ValueError as exc:
            raise TaskError(f"invalid task: {describe(exc)}") from None
        _refuse(check(tasks, task))
        self._write(task, new=True)
        return task

    def _update(self, task_id: str, change: TaskChange) -> UpdateResult:
        tasks = self._load()
        task = apply_change(_find(tasks, task_id), change, self._clock())
        # A start refused for an open blocker also says what can be done instead.
        blocked = task.status in STARTED and waiting_on(tasks, task)
        _refuse(check(tasks, task), next_steps(tasks) if blocked else [])
        self._write(task, new=False)
        old = tasks[task_id]
        removed = tuple(tasks[b] for b in old.blocked_by if b not in task.blocked_by)
        for blocker in removed:
            log.info(
                "task blocker removed",
                extra={"task": task.id, "blocker": blocker.id, "blocker_status": blocker.status},
            )
        return UpdateResult(task, newly_unblocked(tasks, task), removed)

    def _load(self) -> dict[str, Task]:
        try:
            entries = sorted(self._directory.iterdir()) if self._directory.exists() else []
        except OSError as exc:
            raise TaskFileError(f"cannot read {self._directory}: {exc.strerror or exc}") from None
        tasks: dict[str, Task] = {}
        for path in entries:
            if path.name.startswith("."):
                continue  # our temporary files, and the likes of .DS_Store
            match = _FILE_NAME.fullmatch(path.name)
            if match is None or not path.is_file():
                raise TaskFileError(f"unexpected file in the task list: {path}")
            try:
                task = Task.model_validate_json(path.read_bytes())
            except OSError as exc:
                raise TaskFileError(f"cannot read {path}: {exc.strerror or exc}") from None
            except ValidationError as exc:
                raise TaskFileError(f"cannot read {path}: {describe(exc)}") from None
            if task.id != match[1]:
                raise TaskFileError(f"{path} holds task #{task.id}, not #{match[1]}")
            tasks[task.id] = task
        violations = validate_all(tasks)
        if violations:
            details = "; ".join(v.message for v in violations)
            raise TaskFileError(f"the task files in {self._directory} break the rules: {details}")
        return tasks

    def _write(self, task: Task, *, new: bool) -> None:
        path = self._directory / f"{task.id}.json"
        temporary = self._directory / f".{task.id}.json.tmp"
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            temporary.write_text(task.model_dump_json(indent=2) + "\n", encoding="utf-8")
            if new:
                os.link(temporary, path)  # fails if the file exists: never overwrite a task
            else:
                os.replace(temporary, path)
        except OSError as exc:
            raise TaskFileError(f"cannot write {path}: {exc.strerror or exc}") from None
        finally:
            temporary.unlink(missing_ok=True)


def _find(tasks: dict[str, Task], task_id: str) -> Task:
    try:
        return tasks[task_id]
    except KeyError:
        raise TaskError(f"task #{task_id} does not exist") from None


def _refuse(violations: list[Violation], hints: list[str] | None = None) -> None:
    """One line per broken rule, so the model can fix them all in one go, then the hints."""
    if violations:
        raise TaskError("\n".join([*(v.message for v in violations), *(hints or [])]))

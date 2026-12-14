"""The dependency rules: four invariants, and every decision follows from them.

    I1  every id in blocked_by is a task that exists, and not the task itself
    I2  the blockers never form a cycle
    I3  a task that is in_progress or completed has only completed blockers
    I4  a refused change leaves every file as it was (TaskStore's job)

`check` is pure: it sees the tasks before a change and the one task after it, nothing on
disk and no clock. A change touches one task, so checking that task, and the tasks that
depend on it, is enough to keep I1-I3 when they held before (docs/design/tasks.md 3.3).
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from hare_code.agent.tasks.model import STARTED, Task, sort_ids

type Rule = Literal["I1", "I2", "I3"]

NEXT_STEPS_SHOWN = 5  # tasks named per line of next_steps; a list holds up to 200


@dataclass(frozen=True, slots=True)
class Violation:
    rule: Rule
    message: str


def check(before: Mapping[str, Task], after: Task) -> list[Violation]:
    """Every rule `after` would break if it replaced (or joined) `before`; [] if none."""
    violations: list[Violation] = []
    me = after.id

    for blocker in after.blocked_by:
        if blocker == me:
            violations.append(Violation("I1", f"task #{me} cannot be blocked by itself"))
        elif blocker not in before:
            violations.append(Violation("I1", f"task #{blocker} does not exist"))

    graph = {task_id: task.blocked_by for task_id, task in before.items()}
    graph[me] = tuple(b for b in after.blocked_by if b != me and b in before)
    cycle = _find_cycle(graph, [me])
    if cycle is not None:
        path = " → ".join(f"#{task_id}" for task_id in cycle)
        message = f"#{me} cannot be blocked by #{cycle[1]}: that would make a cycle {path}"
        violations.append(Violation("I2", message))

    if after.status in STARTED:
        unfinished = waiting_on(before, after)
        if unfinished:
            old = before.get(me)
            if old is not None and old.status in STARTED:
                message = f"#{me} has started, so its new blockers must be completed first: "
            else:
                verb = "started" if after.status == "in_progress" else "completed"
                message = f"#{me} cannot be {verb}: it is blocked by "
            violations.append(Violation("I3", message + _listed(unfinished)))

    if after.status != "completed":
        started = [
            task
            for task in _in_order(before.values())
            if task.id != me and me in task.blocked_by and task.status in STARTED
        ]
        if started:
            violations.append(
                Violation("I3", f"#{me} cannot be reopened: {_listed(started)} depend on it")
            )

    return violations


def waiting_on(before: Mapping[str, Task], after: Task) -> list[Task]:
    """The blockers of `after` that exist, are not itself, and are not completed yet."""
    return [
        before[b] for b in after.blocked_by if b != after.id and b in before and _open(before[b])
    ]


def next_steps(tasks: Mapping[str, Task]) -> list[str]:
    """What the model can do instead of a start the rules refused (docs/design/tasks.md 4.4).

    The blockers form no cycle, so while any task is unfinished, some unfinished task has
    no open blocker: it is ready to start, or already in progress. So this names at least
    one thing to do whenever a start was refused for waiting on a blocker.
    """
    ordered = _in_order(tasks.values())
    ready = [t for t in ordered if t.status == "pending" and _ready(t, tasks)]
    running = [t for t in ordered if t.status == "in_progress"]
    lines = []
    if ready:
        lines.append(f"Ready to start: {_named(ready)}")
    if running:
        lines.append(f"In progress: {_named(running)}")
    return lines


def validate_all(tasks: Mapping[str, Task]) -> list[Violation]:
    """Every rule a whole list breaks; for files someone may have edited by hand."""
    violations: list[Violation] = []
    for task in _in_order(tasks.values()):
        for blocker in task.blocked_by:
            if blocker == task.id:
                violations.append(Violation("I1", f"task #{task.id} is blocked by itself"))
            elif blocker not in tasks:
                message = f"task #{task.id} is blocked by #{blocker}, which does not exist"
                violations.append(Violation("I1", message))
        if task.status in STARTED:
            unfinished = [
                tasks[b] for b in task.blocked_by if b in tasks and b != task.id and _open(tasks[b])
            ]
            if unfinished:
                violations.append(
                    Violation(
                        "I3",
                        f"task #{task.id} is {task.status} but blocked by {_listed(unfinished)}",
                    )
                )
    graph = {
        task_id: tuple(b for b in task.blocked_by if b in tasks and b != task_id)
        for task_id, task in tasks.items()
    }
    cycle = _find_cycle(graph, sort_ids(tasks))
    if cycle is not None:
        path = " → ".join(f"#{task_id}" for task_id in cycle)
        violations.append(Violation("I2", f"the blockers form a cycle: {path}"))
    return violations


def newly_unblocked(before: Mapping[str, Task], after: Task) -> tuple[Task, ...]:
    """Pending tasks whose blockers are all completed once `after` replaces its old self,
    and were not before: what the model can start next."""
    now = {**before, after.id: after}
    return tuple(
        task
        for task in _in_order(now.values())
        if task.status == "pending"
        and _ready(task, now)
        and not _ready(before.get(task.id, task), before)
    )


def blocks(tasks: Mapping[str, Task], task_id: str) -> tuple[Task, ...]:
    """The tasks that `task_id` blocks, worked out from their blocked_by."""
    return tuple(task for task in _in_order(tasks.values()) if task_id in task.blocked_by)


def _ready(task: Task, tasks: Mapping[str, Task]) -> bool:
    return all(b in tasks and not _open(tasks[b]) for b in task.blocked_by)


def _open(task: Task) -> bool:
    return task.status != "completed"


def _find_cycle(graph: Mapping[str, Sequence[str]], starts: Iterable[str]) -> list[str] | None:
    """The first cycle reachable from `starts`, as a path that ends where it begins.

    Depth first, smallest id first, so the same graph always gives the same message.
    Iterative: a list of 200 tasks in a chain would come close to Python's recursion limit.
    """
    done: set[str] = set()  # fully explored: no cycle through them
    for start in starts:
        if start in done:
            continue
        path = [start]
        children: list[Iterator[str]] = [iter(graph.get(start, ()))]
        while path:
            child = next(children[-1], None)
            if child is None:
                done.add(path.pop())
                children.pop()
            elif child in path:  # at most 200 tasks: a list is fine
                return [*path[path.index(child) :], child]
            elif child not in done:
                path.append(child)
                children.append(iter(graph.get(child, ())))
    return None


def _in_order(tasks: Iterable[Task]) -> list[Task]:
    return sorted(tasks, key=_by_id)


def _by_id(task: Task) -> int:
    return int(task.id)


def _named(tasks: Sequence[Task]) -> str:
    shown = ", ".join(f"#{t.id} {t.subject}" for t in tasks[:NEXT_STEPS_SHOWN])
    hidden = len(tasks) - NEXT_STEPS_SHOWN
    return f"{shown}, and {hidden} more" if hidden > 0 else shown


def _listed(tasks: Iterable[Task]) -> str:
    return ", ".join(f"#{task.id} ({task.status})" for task in tasks)

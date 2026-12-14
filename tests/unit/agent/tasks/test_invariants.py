"""Random operations against the rules: check() refuses exactly the changes that break I1-I3.

The rules are checked against an oracle written separately here, the plain definition of
each invariant over the whole list, with no shortcuts. For every random change:

    check(before, after) == []   <=>   oracle says the list with `after` in it is valid

so check is neither too loose (a broken list gets through) nor too strict (a valid change
is refused). Seeds are fixed, so a failure names the seed and step that reproduce it.
"""

import random
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hare_code.agent.tasks import (
    STARTED,
    Task,
    TaskChange,
    TaskError,
    TaskStatus,
    TaskStore,
    apply_change,
    check,
    next_steps,
    sort_ids,
    waiting_on,
)

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
STATUSES: tuple[TaskStatus, ...] = ("pending", "in_progress", "completed")
SEEDS = range(5)
STEPS = 2000
MAX_TASKS = 40  # small enough that tasks keep meeting each other


def oracle(tasks: Mapping[str, Task]) -> set[str]:
    """Which of I1-I3 the whole list breaks, from their definitions."""
    broken = set()
    for task in tasks.values():
        if any(b == task.id or b not in tasks for b in task.blocked_by):
            broken.add("I1")
        if task.status in STARTED and any(
            b in tasks and b != task.id and tasks[b].status != "completed" for b in task.blocked_by
        ):
            broken.add("I3")
    # Kahn: the list is acyclic iff every task can be taken out once its blockers are.
    # Blocking itself is I1, not a cycle, so that edge is left out.
    remaining = {
        t.id: {b for b in t.blocked_by if b in tasks and b != t.id} for t in tasks.values()
    }
    while True:
        free = [task_id for task_id, blockers in remaining.items() if not blockers]
        if not free:
            break
        for task_id in free:
            del remaining[task_id]
        for blockers in remaining.values():
            blockers.difference_update(free)
    if remaining:
        broken.add("I2")
    return broken


def some_ids(rng: random.Random, tasks: Mapping[str, Task], extra: int) -> tuple[str, ...]:
    """A few ids, mostly of tasks that exist, sometimes one that does not."""
    pool = [*tasks, *(str(len(tasks) + n) for n in range(1, extra + 1))]
    return tuple(rng.sample(pool, k=min(len(pool), rng.randint(0, 3))))


def random_change(rng: random.Random, tasks: Mapping[str, Task]) -> TaskChange:
    return TaskChange(
        status=rng.choice([None, *STATUSES]),
        subject=rng.choice([None, "renamed"]),
        add_blocked_by=some_ids(rng, tasks, extra=1) if rng.random() < 0.5 else (),
        remove_blocked_by=some_ids(rng, tasks, extra=1) if rng.random() < 0.3 else (),
    )


def new_task(task_id: str, blocked_by: tuple[str, ...]) -> Task:
    return Task(
        id=task_id,
        subject=f"Task {task_id}",
        description="",
        active_form=f"Doing task {task_id}",
        status="pending",
        blocked_by=sort_ids(blocked_by),
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.parametrize("seed", SEEDS)
def test_check_refuses_exactly_what_breaks_an_invariant(seed: int) -> None:
    rng = random.Random(seed)
    tasks: dict[str, Task] = {}
    refused: set[str] = set()
    accepted = 0
    for step in range(STEPS):
        if len(tasks) < MAX_TASKS and (not tasks or rng.random() < 0.25):
            after = new_task(str(len(tasks) + 1), some_ids(rng, tasks, extra=1))
        else:
            old = tasks[rng.choice(list(tasks))]
            try:
                after = apply_change(old, random_change(rng, tasks), NOW)
            except TaskError:
                continue  # add and remove named the same id, or nothing to change
        violations = check(tasks, after)
        broken = oracle({**tasks, after.id: after})
        where = f"seed {seed}, step {step}: {after!r}"
        assert {v.rule for v in violations} == broken, where
        if violations:
            refused.update(broken)
            if after.status in STARTED and waiting_on(tasks, after):
                # 4.4: a start refused for an open blocker always has a next step.
                assert next_steps(tasks), where
            continue
        tasks[after.id] = after
        accepted += 1
        assert oracle(tasks) == set(), where

    # The walk must have exercised every rule, or it proves little.
    assert refused == {"I1", "I2", "I3"}
    assert accepted > STEPS // 4
    assert {t.status for t in tasks.values()} == set(STATUSES)


# ---- I4, on disk: a refused change leaves every file as it was -------------------------------


def snapshot(directory: Path) -> dict[str, bytes]:
    if not directory.exists():
        return {}
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


@pytest.mark.parametrize("seed", range(2))
async def test_store_keeps_files_valid_and_untouched_when_refusing(
    seed: int, tmp_path: Path
) -> None:
    rng = random.Random(seed)
    store = TaskStore(tmp_path / "tasks", clock=lambda: NOW, max_tasks=MAX_TASKS)
    refused = accepted = 0
    for step in range(200):
        tasks = await store.snapshot()
        before = snapshot(store.directory)
        try:
            if len(tasks) < MAX_TASKS and (not tasks or rng.random() < 0.25):
                await store.create(subject="t", blocked_by=some_ids(rng, tasks, extra=1))
            else:
                await store.update(rng.choice(list(tasks)), random_change(rng, tasks))
        except TaskError:
            refused += 1
            assert snapshot(store.directory) == before, f"seed {seed}, step {step}"
        else:
            accepted += 1
        assert oracle(await store.snapshot()) == set(), f"seed {seed}, step {step}"
        assert not [p for p in store.directory.glob(".*")], "temporary file left behind"
    assert refused > 30
    assert accepted > 30

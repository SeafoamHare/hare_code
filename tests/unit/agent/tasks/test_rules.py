"""The dependency rules of docs/design/tasks.md section 3: one case per decision, messages word for word."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import pytest

from hare_code.agent.tasks import (
    Task,
    TaskChange,
    TaskError,
    TaskStatus,
    Violation,
    apply_change,
    check,
    newly_unblocked,
    next_steps,
    validate_all,
)

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=1)


def task(task_id: str, status: TaskStatus = "pending", blocked_by: Iterable[str] = ()) -> Task:
    return Task(
        id=task_id,
        subject=f"Task {task_id}",
        description="",
        active_form=f"Doing task {task_id}",
        status=status,
        blocked_by=tuple(sorted(blocked_by, key=int)),
        created_at=T0,
        updated_at=T0,
    )


def tasks(*items: Task) -> dict[str, Task]:
    return {item.id: item for item in items}


def messages(violations: list[Violation]) -> list[str]:
    return [violation.message for violation in violations]


# ---- the model itself ---------------------------------------------------------------------


@pytest.mark.parametrize("blocked_by", [("2", "1"), ("1", "1")])
def test_blocked_by_must_be_sorted_and_unique(blocked_by: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="sorted"):
        Task(
            id="3",
            subject="s",
            description="",
            active_form="s",
            status="pending",
            blocked_by=blocked_by,
            created_at=T0,
            updated_at=T0,
        )


@pytest.mark.parametrize("bad_id", ["0", "01", "a", "", "-1"])
def test_ids_are_positive_integers_without_leading_zeros(bad_id: str) -> None:
    with pytest.raises(ValueError):
        task(bad_id)


# ---- I1: references --------------------------------------------------------------------------


def test_blocker_that_does_not_exist_is_refused() -> None:
    got = check(tasks(task("1")), task("2", blocked_by=["9"]))
    assert got == [Violation("I1", "task #9 does not exist")]


def test_every_missing_blocker_is_named() -> None:
    got = check(tasks(task("1")), task("2", blocked_by=["8", "9"]))
    assert messages(got) == ["task #8 does not exist", "task #9 does not exist"]


def test_task_cannot_block_itself() -> None:
    got = check(tasks(task("3")), task("3", blocked_by=["3"]))
    assert got == [Violation("I1", "task #3 cannot be blocked by itself")]


# ---- I2: no cycles ---------------------------------------------------------------------------


def test_direct_cycle_is_refused() -> None:
    before = tasks(task("1", blocked_by=["2"]), task("2"))
    got = check(before, task("2", blocked_by=["1"]))
    assert got == [
        Violation("I2", "#2 cannot be blocked by #1: that would make a cycle #2 → #1 → #2")
    ]


def test_long_cycle_names_every_task_on_it() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]), task("3", blocked_by=["2"]))
    got = check(before, task("1", blocked_by=["3"]))
    assert messages(got) == [
        "#1 cannot be blocked by #3: that would make a cycle #1 → #3 → #2 → #1"
    ]


def test_cycle_message_follows_the_smallest_ids() -> None:
    # #4 reaches #1 through #2 and through #3; the message takes #2.
    before = tasks(
        task("1"),
        task("2", blocked_by=["1"]),
        task("3", blocked_by=["1"]),
        task("4", blocked_by=["2", "3"]),
    )
    got = check(before, task("1", blocked_by=["4"]))
    assert messages(got) == [
        "#1 cannot be blocked by #4: that would make a cycle #1 → #4 → #2 → #1"
    ]


def test_only_the_first_cycle_is_reported() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]), task("3", blocked_by=["1"]))
    got = check(before, task("1", blocked_by=["2", "3"]))
    assert [v.rule for v in got] == ["I2"]


def test_diamond_is_not_a_cycle() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]), task("3", blocked_by=["1"]))
    assert check(before, task("4", blocked_by=["2", "3"])) == []


# ---- I3: blockers come first -----------------------------------------------------------------


def test_cannot_start_while_blocked() -> None:
    before = tasks(task("1"), task("2", "in_progress"), task("3", blocked_by=["1", "2"]))
    got = check(before, task("3", "in_progress", blocked_by=["1", "2"]))
    assert got == [
        Violation("I3", "#3 cannot be started: it is blocked by #1 (pending), #2 (in_progress)")
    ]


def test_cannot_complete_while_blocked() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]))
    got = check(before, task("2", "completed", blocked_by=["1"]))
    assert messages(got) == ["#2 cannot be completed: it is blocked by #1 (pending)"]


def test_completed_blockers_are_not_listed() -> None:
    before = tasks(task("1", "completed"), task("2"), task("3", blocked_by=["1", "2"]))
    got = check(before, task("3", "in_progress", blocked_by=["1", "2"]))
    assert messages(got) == ["#3 cannot be started: it is blocked by #2 (pending)"]


def test_started_task_cannot_get_an_unfinished_blocker() -> None:
    before = tasks(task("3", "in_progress"), task("5"))
    got = check(before, task("3", "in_progress", blocked_by=["5"]))
    assert got == [
        Violation("I3", "#3 has started, so its new blockers must be completed first: #5 (pending)")
    ]


def test_cannot_reopen_while_dependents_have_started() -> None:
    before = tasks(
        task("2", "completed"),
        task("4", "in_progress", blocked_by=["2"]),
        task("5", "completed", blocked_by=["2"]),
        task("6", blocked_by=["2"]),
    )
    got = check(before, task("2", "pending"))
    assert got == [
        Violation("I3", "#2 cannot be reopened: #4 (in_progress), #5 (completed) depend on it")
    ]


def test_can_reopen_when_dependents_have_not_started() -> None:
    before = tasks(task("2", "completed"), task("6", blocked_by=["2"]))
    assert check(before, task("2", "in_progress")) == []


def test_can_depend_on_a_completed_task() -> None:
    before = tasks(task("1", "completed"), task("2", "in_progress"))
    assert check(before, task("2", "in_progress", blocked_by=["1"])) == []


def test_removing_a_blocker_is_always_allowed() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]))
    assert check(before, task("2")) == []


def test_new_task_is_checked_against_the_rest() -> None:
    assert check(tasks(task("1")), task("2", blocked_by=["1"])) == []


def test_all_violations_are_reported_together() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]), task("3"))
    got = check(before, task("1", "in_progress", blocked_by=["1", "2", "3", "9"]))
    assert messages(got) == [
        "task #1 cannot be blocked by itself",
        "task #9 does not exist",
        "#1 cannot be blocked by #2: that would make a cycle #1 → #2 → #1",
        "#1 cannot be started: it is blocked by #2 (pending), #3 (pending)",
    ]


# ---- section 3.4: every status change, with and without the rules in the way ----------------

ALLOWED = [
    ("pending", "in_progress"),
    ("pending", "completed"),
    ("in_progress", "pending"),
    ("in_progress", "completed"),
    ("completed", "pending"),
    ("completed", "in_progress"),
]


@pytest.mark.parametrize(("old", "new"), ALLOWED)
def test_status_change_is_free_when_nothing_is_in_the_way(old: TaskStatus, new: TaskStatus) -> None:
    before = tasks(task("1", "completed"), task("2", old, blocked_by=["1"]), task("3"))
    assert check(before, task("2", new, blocked_by=["1"])) == []


@pytest.mark.parametrize("new", ["in_progress", "completed"])
def test_pending_cannot_move_on_while_blocked(new: TaskStatus) -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]))
    assert [v.rule for v in check(before, task("2", new, blocked_by=["1"]))] == ["I3"]


@pytest.mark.parametrize("new", ["pending", "in_progress"])
def test_completed_cannot_go_back_under_a_started_dependent(new: TaskStatus) -> None:
    before = tasks(task("1", "completed"), task("2", "in_progress", blocked_by=["1"]))
    assert [v.rule for v in check(before, task("1", new))] == ["I3"]


def test_in_progress_can_go_back_to_pending_even_with_dependents() -> None:
    # Its dependents cannot have started: it was never completed.
    before = tasks(task("1", "in_progress"), task("2", blocked_by=["1"]))
    assert check(before, task("1", "pending")) == []


def test_text_change_on_a_valid_task_passes() -> None:
    before = tasks(task("1", "completed"), task("2", "in_progress", blocked_by=["1"]))
    after = task("2", "in_progress", blocked_by=["1"]).model_copy(update={"subject": "New"})
    assert check(before, after) == []


# ---- validate_all: a whole list read from disk -----------------------------------------------


def test_valid_list_passes() -> None:
    assert validate_all(tasks(task("1", "completed"), task("2", "in_progress", ["1"]))) == []


def test_hand_made_cycle_is_found() -> None:
    got = validate_all(tasks(task("1", blocked_by=["2"]), task("2", blocked_by=["1"])))
    assert got == [Violation("I2", "the blockers form a cycle: #1 → #2 → #1")]


def test_hand_made_bad_references_and_order_are_found() -> None:
    got = validate_all(
        tasks(task("1"), task("2", "completed", blocked_by=["1", "7"]), task("3", blocked_by=["3"]))
    )
    assert messages(got) == [
        "task #2 is blocked by #7, which does not exist",
        "task #2 is completed but blocked by #1 (pending)",
        "task #3 is blocked by itself",
    ]


# ---- apply_change ---------------------------------------------------------------------------


def test_change_sets_fields_and_updated_at() -> None:
    got = apply_change(
        task("2", blocked_by=["1"]),
        TaskChange(status="in_progress", subject="New", add_blocked_by=("3",)),
        T1,
    )
    assert (got.status, got.subject, got.blocked_by) == ("in_progress", "New", ("1", "3"))
    assert (got.created_at, got.updated_at) == (T0, T1)


def test_blocker_ids_stay_sorted_by_number() -> None:
    got = apply_change(task("20"), TaskChange(add_blocked_by=("10", "9", "2")), T1)
    assert got.blocked_by == ("2", "9", "10")


def test_adding_a_present_or_removing_an_absent_blocker_changes_nothing() -> None:
    got = apply_change(
        task("3", blocked_by=["1"]), TaskChange(add_blocked_by=("1",), remove_blocked_by=("2",)), T1
    )
    assert got.blocked_by == ("1",)


def test_removes_a_blocker() -> None:
    got = apply_change(task("3", blocked_by=["1", "2"]), TaskChange(remove_blocked_by=("1",)), T1)
    assert got.blocked_by == ("2",)


def test_same_id_added_and_removed_is_refused() -> None:
    with pytest.raises(TaskError, match=r"^#4 is in both add_blocked_by and remove_blocked_by$"):
        apply_change(task("3"), TaskChange(add_blocked_by=("4",), remove_blocked_by=("4",)), T1)


def test_empty_change_is_refused() -> None:
    with pytest.raises(TaskError, match=r"^nothing to update: give status"):
        apply_change(task("3"), TaskChange(), T1)


def test_invalid_result_becomes_a_task_error() -> None:
    with pytest.raises(TaskError, match=r"^invalid task: subject: "):
        apply_change(task("3"), TaskChange(subject="x" * 201), T1)


# ---- newly_unblocked ------------------------------------------------------------------------


def test_completing_the_last_blocker_unblocks_pending_dependents() -> None:
    before = tasks(
        task("1", "in_progress"),
        task("2", "completed"),
        task("3", blocked_by=["1", "2"]),
        task("4", blocked_by=["1", "5"]),
        task("5"),
    )
    got = newly_unblocked(before, task("1", "completed"))
    assert [t.id for t in got] == ["3"]


def test_nothing_is_unblocked_by_a_text_change() -> None:
    before = tasks(task("1", "completed"), task("2", blocked_by=["1"]))
    assert newly_unblocked(before, task("1", "completed")) == ()


def test_removing_its_last_blocker_unblocks_the_task_itself() -> None:
    before = tasks(task("1"), task("2", blocked_by=["1"]))
    assert [t.id for t in newly_unblocked(before, task("2"))] == ["2"]


# ---- next_steps: what a refused start can do instead ----------------------------------------


def test_next_steps_name_ready_and_running_tasks() -> None:
    got = next_steps(
        tasks(
            task("1", "completed"),
            task("2", "in_progress", blocked_by=["1"]),
            task("3", blocked_by=["1"]),
            task("4", blocked_by=["2"]),
            task("5"),
        )
    )
    assert got == ["Ready to start: #3 Task 3, #5 Task 5", "In progress: #2 Task 2"]


def test_next_steps_without_ready_tasks() -> None:
    got = next_steps(tasks(task("1", "in_progress"), task("2", blocked_by=["1"])))
    assert got == ["In progress: #1 Task 1"]


def test_next_steps_are_capped() -> None:
    got = next_steps(tasks(*(task(str(n)) for n in range(1, 9))))
    assert got == [
        "Ready to start: #1 Task 1, #2 Task 2, #3 Task 3, #4 Task 4, #5 Task 5, and 3 more"
    ]


def test_nothing_left_means_no_next_steps() -> None:
    assert next_steps(tasks(task("1", "completed"))) == []

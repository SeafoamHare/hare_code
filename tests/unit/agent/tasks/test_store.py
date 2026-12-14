"""TaskStore: the files on disk, ids, atomic writes, and files it will not read silently."""

import asyncio
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hare_code.agent.tasks import TaskChange, TaskError, TaskFileError, TaskStore

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def ticking_clock() -> Callable[[], datetime]:
    """Each call is a minute after the last, so created_at and updated_at differ."""
    ticks = iter(range(10_000))
    return lambda: T0 + timedelta(minutes=next(ticks))


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "20261214-100000-s-1"


@pytest.fixture
def store(directory: Path) -> TaskStore:
    return TaskStore(directory, clock=ticking_clock())


def files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


# ---- create, get, list -----------------------------------------------------------------------


async def test_directory_appears_with_the_first_task(store: TaskStore, directory: Path) -> None:
    assert await store.list_tasks() == ()
    assert not directory.exists()
    await store.create(subject="First")
    assert [p.name for p in directory.iterdir()] == ["1.json"]


async def test_file_holds_the_task_as_json(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    task = await store.create(
        subject="Second", description="Details", active_form="Doing second", blocked_by=("1",)
    )
    assert json.loads((directory / "2.json").read_text()) == {
        "version": 1,
        "id": "2",
        "subject": "Second",
        "description": "Details",
        "active_form": "Doing second",
        "status": "pending",
        "blocked_by": ["1"],
        "created_at": "2026-12-14T10:01:00Z",
        "updated_at": "2026-12-14T10:01:00Z",
    }
    assert await store.get("2") == task


async def test_active_form_defaults_to_the_subject(store: TaskStore) -> None:
    task = await store.create(subject="Read README")
    assert task.active_form == "Read README"


async def test_ids_count_up_and_list_in_numeric_order(store: TaskStore) -> None:
    for n in range(11):
        await store.create(subject=f"Task {n + 1}")
    assert [t.id for t in await store.list_tasks()] == [str(n) for n in range(1, 12)]


async def test_concurrent_creates_get_different_ids(store: TaskStore) -> None:
    created = await asyncio.gather(*(store.create(subject=f"T{n}") for n in range(20)))
    assert sorted(int(t.id) for t in created) == list(range(1, 21))


async def test_a_new_task_obeys_the_rules(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    before = files(directory)
    with pytest.raises(TaskError, match=r"^task #9 does not exist$"):
        await store.create(subject="Second", blocked_by=("1", "9"))
    assert files(directory) == before


async def test_invalid_fields_are_a_task_error(store: TaskStore) -> None:
    with pytest.raises(TaskError, match=r"^invalid task: subject: "):
        await store.create(subject="")


async def test_unknown_task(store: TaskStore) -> None:
    with pytest.raises(TaskError, match=r"^task #9 does not exist$"):
        await store.get("9")
    with pytest.raises(TaskError, match=r"^task #9 does not exist$"):
        await store.update("9", TaskChange(status="completed"))


async def test_the_list_has_a_limit(directory: Path) -> None:
    store = TaskStore(directory, clock=ticking_clock(), max_tasks=2)
    await store.create(subject="One")
    await store.create(subject="Two")
    with pytest.raises(TaskError, match=r"^the task list is full: it holds at most 2 tasks$"):
        await store.create(subject="Three")


# ---- update ----------------------------------------------------------------------------------


async def test_update_writes_the_change(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    result = await store.update("1", TaskChange(status="in_progress"))
    assert result.task.status == "in_progress"
    assert result.task.updated_at == T0 + timedelta(minutes=1)
    assert json.loads((directory / "1.json").read_text())["status"] == "in_progress"


async def test_update_names_the_tasks_it_unblocks(store: TaskStore) -> None:
    await store.create(subject="First")
    await store.create(subject="Second", blocked_by=("1",))
    result = await store.update("1", TaskChange(status="completed"))
    assert [t.id for t in result.unblocked] == ["2"]


async def test_removed_blockers_are_reported_and_logged(
    store: TaskStore, caplog: pytest.LogCaptureFixture
) -> None:
    await store.create(subject="First")
    await store.create(subject="Second")
    await store.create(subject="Third", blocked_by=("1", "2"))
    await store.update("2", TaskChange(status="completed"))
    caplog.set_level(logging.INFO, logger="hare_code.agent.tasks.store")

    result = await store.update(
        "3", TaskChange(status="in_progress", remove_blocked_by=("1", "2", "9"))
    )

    assert [(t.id, t.status) for t in result.removed] == [("1", "pending"), ("2", "completed")]
    logged = [r for r in caplog.records if r.getMessage() == "task blocker removed"]
    assert [(r.task, r.blocker, r.blocker_status) for r in logged] == [  # type: ignore[attr-defined]
        ("3", "1", "pending"),
        ("3", "2", "completed"),
    ]


async def test_nothing_removed_nothing_reported(store: TaskStore) -> None:
    await store.create(subject="First")
    result = await store.update("1", TaskChange(subject="Renamed", remove_blocked_by=("5",)))
    assert result.removed == ()


async def test_refused_update_leaves_every_file_as_it_was(
    store: TaskStore, directory: Path
) -> None:
    await store.create(subject="First")
    await store.create(subject="Second", blocked_by=("1",))
    before = files(directory)
    with pytest.raises(TaskError) as refused:
        await store.update("2", TaskChange(status="in_progress", subject="Renamed"))
    assert str(refused.value).splitlines() == [
        "#2 cannot be started: it is blocked by #1 (pending)",
        "Ready to start: #1 First",
    ]
    assert files(directory) == before


async def test_every_violation_is_one_line(store: TaskStore) -> None:
    await store.create(subject="First")
    await store.create(subject="Second", blocked_by=("1",))
    with pytest.raises(TaskError) as refused:
        await store.update("1", TaskChange(status="in_progress", add_blocked_by=("2", "9")))
    assert str(refused.value).splitlines() == [
        "task #9 does not exist",
        "#1 cannot be blocked by #2: that would make a cycle #1 → #2 → #1",
        "#1 cannot be started: it is blocked by #2 (pending)",
        "Ready to start: #1 First",
    ]


async def test_next_steps_follow_only_a_blocked_start(store: TaskStore) -> None:
    await store.create(subject="First")
    await store.update("1", TaskChange(status="completed"))
    await store.create(subject="Second", blocked_by=("1",))
    await store.update("2", TaskChange(status="in_progress"))
    with pytest.raises(TaskError) as refused:
        await store.update("1", TaskChange(status="pending"))
    assert str(refused.value) == "#1 cannot be reopened: #2 (in_progress) depend on it"


async def test_failed_write_keeps_the_old_file(
    store: TaskStore, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.create(subject="First")
    before = files(directory)

    def broken_replace(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(TaskFileError, match=r"^cannot write .*1\.json: disk full$"):
        await store.update("1", TaskChange(status="completed"))
    assert files(directory) == before  # and no temporary file left behind


# ---- files it will not read silently --------------------------------------------------------


async def test_unreadable_file_is_named(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    (directory / "1.json").write_text("{not json")
    with pytest.raises(TaskFileError, match=r"^cannot read .*/1\.json: "):
        await store.list_tasks()


async def test_file_must_hold_the_task_it_is_named_for(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    (directory / "1.json").rename(directory / "5.json")
    with pytest.raises(TaskFileError, match=r"5\.json holds task #1, not #5$"):
        await store.list_tasks()


async def test_unexpected_file_is_refused(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    (directory / "notes.txt").write_text("hi")
    with pytest.raises(TaskFileError, match=r"^unexpected file in the task list: .*notes\.txt$"):
        await store.list_tasks()


async def test_hidden_files_are_skipped(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    (directory / ".2.json.tmp").write_text("half a task")
    (directory / ".DS_Store").write_bytes(b"\x00")
    assert [t.id for t in await store.list_tasks()] == ["1"]
    assert (await store.create(subject="Second")).id == "2"


async def test_files_edited_into_a_cycle_are_refused(store: TaskStore, directory: Path) -> None:
    await store.create(subject="First")
    await store.create(subject="Second", blocked_by=("1",))
    first = json.loads((directory / "1.json").read_text())
    (directory / "1.json").write_text(json.dumps({**first, "blocked_by": ["2"]}))
    with pytest.raises(TaskFileError, match=r"break the rules: the blockers form a cycle"):
        await store.list_tasks()

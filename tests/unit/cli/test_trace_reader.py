"""cli.trace_reader: every `n` of a run is read, or reported missing, never skipped quietly."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hare_code.cli.trace_reader import (
    CaughtUp,
    Entry,
    Item,
    Missing,
    RunEnded,
    RunStarted,
    Unreadable,
    follow_runs,
    latest_run,
    pid_alive,
    read_run,
    runs,
)

PID = 4242
RUN = "20261213-100000-4242"


def line(n: int, record: dict[str, Any]) -> str:
    entry = {"n": n, "t_ms": float(n), "ts": "2026-12-13T10:00:00+08:00", "record": record}
    return json.dumps(entry) + "\n"


def started(pid: int = PID) -> dict[str, Any]:
    return {"kind": "trace.started", "pid": pid, "version": "0.0.1", "format": 1}


def conn(name: str) -> dict[str, Any]:
    return {"kind": "conn.opened", "conn": name, "peer": "127.0.0.1:1"}


def closed(last_n: int) -> dict[str, Any]:
    return {"kind": "trace.closed", "last_n": last_n}


def make_run(parent: Path, text: str, name: str = RUN) -> Path:
    directory = parent / name
    directory.mkdir(parents=True)
    path = directory / "trace.jsonl"
    path.write_text(text)
    return path


def append(path: Path, text: str) -> None:
    with path.open("a") as file:
        file.write(text)


class Script:
    """A sleep that does the next scripted thing instead of waiting."""

    def __init__(self, *steps: Callable[[], object]) -> None:
        self.steps = list(steps)

    def __call__(self, seconds: float) -> None:
        assert self.steps, "slept with nothing more to happen: the reader would wait forever"
        self.steps.pop(0)()


def alive(pid: int) -> bool:
    return True


def dead(pid: int) -> bool:
    return False


def read(path: Path, *, follow: bool = False, **kwargs: Any) -> list[Item]:
    return list(read_run(path, follow=follow, **kwargs))


def shape(items: list[Item]) -> list[object]:
    """Entries by n; everything else as it is."""
    return [item.n if isinstance(item, Entry) else item for item in items]


# ---- a run read whole ----


def test_a_closed_run_is_read_to_its_end(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + line(2, conn("c1")) + line(3, closed(2)))

    items = read(path, is_alive=alive)

    assert shape(items) == [1, 2, 3, RunEnded("closed", 3, started=True, pid=PID)]
    entry = items[1]
    assert isinstance(entry, Entry)
    assert (entry.kind, entry.record["conn"]) == ("conn.opened", "c1")
    assert entry.raw == line(2, conn("c1")).rstrip("\n").encode()


def test_a_gap_is_reported_where_it_is(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + line(5, conn("c1")) + line(6, closed(5)))

    assert shape(read(path)) == [1, Missing(2, 4), 5, 6, RunEnded("closed", 6, True, PID)]


def test_a_run_that_does_not_start_at_one_is_missing_its_start(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(3, conn("c1")) + line(4, closed(3)))

    items = read(path)

    assert shape(items) == [Missing(1, 2), 3, 4, RunEnded("closed", 4, started=False, pid=PID)]


def test_a_line_that_is_not_json_is_reported_and_its_n_is_missing(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + '{"n": 2, "t_ms"\n' + line(3, closed(2)))

    assert shape(read(path)) == [
        1,
        Unreadable(2, "not JSON", '{"n": 2, "t_ms"'),
        Missing(2, 2),
        3,
        RunEnded("closed", 3, True, PID),
    ]


@pytest.mark.parametrize(
    ("text", "why", "n"),
    [
        pytest.param('["a list"]', "no n", None, id="not-an-object"),
        pytest.param('{"n": 0, "record": {}}', "no n", None, id="n-zero"),
        pytest.param('{"n": "2", "record": {}}', "no n", None, id="n-text"),
        pytest.param('{"n": 2, "record": {"conn": "c1"}}', "no record kind", 2, id="no-kind"),
        pytest.param(
            json.dumps({"n": 2, "t_ms": 1, "ts": "x", "record": {"kind": "conn.opened"}}),
            "not a valid conn.opened record",
            2,
            id="bad-known-kind",
        ),
    ],
)
def test_lines_that_are_not_records(tmp_path: Path, text: str, why: str, n: int | None) -> None:
    path = make_run(tmp_path, line(1, started()) + text + "\n" + line(3, closed(2)))

    items = read(path)

    assert Unreadable(2, why, text[:80], n) in items
    # A line without an n leaves its n missing; one with an n has already reported it.
    assert (Missing(2, 2) in items) == (n is None)
    assert items[-1] == RunEnded("closed", 3, True, PID)


def test_an_n_seen_before_is_reported(tmp_path: Path) -> None:
    again = line(2, conn("c2"))
    path = make_run(tmp_path, line(1, started()) + line(2, conn("c1")) + again + line(3, closed(2)))

    assert shape(read(path)) == [
        1,
        2,
        Unreadable(3, "n=2 again, after n=2", again.rstrip("\n")[:80], 2),
        3,
        RunEnded("closed", 3, True, PID),
    ]


def test_a_kind_this_reader_does_not_know_is_kept(tmp_path: Path) -> None:
    """Written by a newer hare-core: shown, not dropped."""
    future = {"kind": "something.new", "whatever": [1, 2]}
    path = make_run(tmp_path, line(1, started()) + line(2, future) + line(3, closed(2)))

    items = read(path)

    entry = items[1]
    assert isinstance(entry, Entry)
    assert entry.kind == "something.new"


def test_a_trace_closed_that_disagrees_with_its_n(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + line(2, closed(7)))

    items = read(path)

    assert isinstance(items[2], Unreadable)
    assert items[2].why == "trace.closed says last_n=7"
    assert items[-1] == RunEnded("closed", 2, True, PID)


def test_blank_lines_are_not_records(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + "\n" + line(2, closed(1)))

    assert shape(read(path)) == [1, 2, RunEnded("closed", 2, True, PID)]


# ---- a run without trace.closed ----


def test_hare_core_gone_without_closing(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + line(2, conn("c1")))

    assert shape(read(path, is_alive=dead)) == [1, 2, CaughtUp(), RunEnded("died", 2, True, PID)]


def test_a_half_line_left_by_hare_core_that_died(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + '{"n": 2, "t_ms": 3')

    assert shape(read(path, is_alive=dead)) == [
        1,
        CaughtUp(),
        Unreadable(2, "the last line was never finished", '{"n": 2, "t_ms": 3'),
        RunEnded("died", 1, True, PID),
    ]


def test_a_run_still_going_is_read_to_where_it_is(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + '{"n": 2, "t_ms"')

    assert shape(read(path, is_alive=alive)) == [
        1,
        CaughtUp(),
        RunEnded("running", 1, True, PID, unfinished=True),
    ]


def test_the_pid_comes_from_trace_started_over_the_directory_name(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started(pid=777)))
    asked: list[int] = []

    def is_alive(pid: int) -> bool:
        asked.append(pid)
        return True

    read(path, is_alive=is_alive)

    assert asked == [777]


# ---- following one run ----


def test_following_takes_a_line_written_in_pieces_whole(tmp_path: Path) -> None:
    whole = line(2, conn("c1"))
    path = make_run(tmp_path, line(1, started()) + whole[:20])
    script = Script(
        lambda: append(path, whole[20:30]),
        lambda: append(path, whole[30:]),
        lambda: append(path, line(3, closed(2))),
    )

    items = read(path, follow=True, sleep=script, is_alive=alive)

    assert shape(items) == [1, CaughtUp(), 2, 3, RunEnded("closed", 3, True, PID)]
    entry = items[2]
    assert isinstance(entry, Entry)
    assert entry.raw == whole.rstrip("\n").encode()


def test_following_stops_when_hare_core_dies(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()))
    lives = iter([True, False])

    items = read(
        path,
        follow=True,
        sleep=Script(lambda: append(path, line(2, conn("c1")))),
        is_alive=lambda pid: next(lives),
    )

    assert shape(items) == [1, CaughtUp(), 2, RunEnded("died", 2, True, PID)]


def test_the_last_lines_before_hare_core_died_are_read(tmp_path: Path) -> None:
    """Written between reaching the end of the file and finding hare-core gone."""
    path = make_run(tmp_path, line(1, started()))

    def is_alive(pid: int) -> bool:
        append(path, line(2, conn("c1")))
        return False

    assert shape(read(path, is_alive=is_alive)) == [
        1,
        CaughtUp(),
        2,
        RunEnded("died", 2, True, PID),
    ]


def test_a_file_cut_short_stops_the_reading(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()) + line(2, conn("c1")))

    items = read(path, follow=True, sleep=Script(lambda: path.write_text("")), is_alive=alive)

    assert items[-1] == RunEnded("shrunk", 2, True, PID)


def test_a_file_replaced_stops_the_reading(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()))

    def replace() -> None:
        path.unlink()
        path.write_text(line(1, started()))

    items = read(path, follow=True, sleep=Script(replace), is_alive=alive)

    assert items[-1] == RunEnded("replaced", 1, True, PID)


# ---- runs ----


def test_runs_are_ordered_by_their_start(tmp_path: Path) -> None:
    for name in ["20261213-100000-99", "20261212-235959-5", "20261213-100000-100", "notes"]:
        (tmp_path / name).mkdir()
    (tmp_path / "20261214-000000-1").write_text("a file, not a run")

    assert [path.name for path in runs(tmp_path)] == [
        "20261212-235959-5",
        "20261213-100000-99",
        "20261213-100000-100",
    ]
    assert latest_run(tmp_path) == tmp_path / "20261213-100000-100"
    assert latest_run(tmp_path / "nowhere") is None


def take_until(items: Iterator[Item], count: int) -> list[Item]:
    """The items up to the count-th RunEnded: follow_runs never ends on its own."""
    taken: list[Item] = []
    for item in items:
        taken.append(item)
        if isinstance(item, RunEnded):
            count -= 1
            if count == 0:
                break
    return taken


def test_following_goes_on_to_the_next_run(tmp_path: Path) -> None:
    first = make_run(tmp_path, line(1, started(1)) + line(2, closed(1)), name="20261213-100000-1")
    second = tmp_path / "20261213-110000-2"
    script = Script(
        lambda: make_run(tmp_path, line(1, started(2)) + line(2, closed(1)), second.name)
    )

    items = take_until(follow_runs(tmp_path, sleep=script, is_alive=alive), 2)

    assert shape(items) == [
        RunStarted(first.parent),
        1,
        2,
        RunEnded("closed", 2, True, 1),
        RunStarted(second),
        1,
        2,
        RunEnded("closed", 2, True, 2),
    ]


def test_following_waits_for_a_first_run(tmp_path: Path) -> None:
    script = Script(
        lambda: None,
        lambda: make_run(tmp_path, line(1, started()) + line(2, closed(1))),
    )

    items = take_until(follow_runs(tmp_path, sleep=script, is_alive=alive), 1)

    assert items[0] == RunStarted(tmp_path / RUN)
    assert items[-1] == RunEnded("closed", 2, True, PID)


def test_following_stops_at_a_replaced_file(tmp_path: Path) -> None:
    path = make_run(tmp_path, line(1, started()))

    items = list(follow_runs(tmp_path, sleep=Script(path.unlink), is_alive=alive))

    assert items[-1] == RunEnded("replaced", 1, True, PID)


# ---- pids ----


def test_pid_alive() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()

    assert pid_alive(os.getpid())
    assert not pid_alive(child.pid)

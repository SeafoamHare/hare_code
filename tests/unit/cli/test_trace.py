"""`hare trace`: what each filter selects, both outputs, the reports, and the exit codes.

The traces here are written by hare-core's own Tracer and JsonlTraceWriter, so they are
in the real format; only the clock is fixed, one millisecond per record.
"""

import itertools
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hare_code.cli.commands import trace
from hare_code.cli.main import main
from hare_code.cli.trace_reader import CaughtUp, Entry, Item, Missing, RunEnded, RunStarted
from hare_code.core.trace import JsonlTraceWriter, Tracer
from hare_code.protocol.trace import (
    ConnClosed,
    ConnOpened,
    EventRecord,
    LLMHttpRequest,
    LLMHttpResponse,
    Push,
    RpcRequest,
    RpcResponse,
    TraceRecord,
)

AT = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
RUN = "20261213-100000-4242"
SID = "s-1a2b3c4d"
OTHER = "s-99999999"

# n=1 is trace.started; n=14 trace.closed.
RECORDS: list[TraceRecord] = [
    ConnOpened(conn="c1", peer="127.0.0.1:50001"),  # 2
    ConnOpened(conn="c2", peer="127.0.0.1:50002"),  # 3
    RpcRequest(conn="c1", id=1, method="session.create", params={"workspace": "/w"}),  # 4
    RpcResponse(conn="c1", id=1, result={"session_id": SID}),  # 5
    RpcRequest(conn="c1", id=2, method="turn.start", params={"session_id": SID, "text": "hi"}),  # 6
    EventRecord(
        session_id=SID, seq=1, type="turn.started", turn=1, step=None, detail={"text_chars": 2}
    ),  # 7
    Push(conn="c1", stream="session", session_id=SID, seq=1, type="turn.started"),  # 8
    Push(conn="c2", stream="overview", session_id=SID, seq=2, type="session.updated"),  # 9
    LLMHttpRequest(
        session_id=SID, turn=1, step=1, attempt=1, url="https://x.invalid", body=b'{"model":"m"}'
    ),  # 10
    LLMHttpResponse(session_id=SID, turn=1, step=1, attempt=1, status=503, body=b"busy"),  # 11
    RpcResponse(conn="c1", id=2, result={"turn": 1}),  # 12
    ConnClosed(conn="c1"),  # 13
]


def write_run(
    trace_dir: Path,
    records: list[TraceRecord] = RECORDS,
    *,
    name: str = RUN,
    close: bool = True,
    pid: int = 4242,
) -> Path:
    """A run as hare-core writes it: record k at k ms."""
    writer = JsonlTraceWriter(trace_dir / name)
    ticks = itertools.count(0.0, 0.001)
    tracer = Tracer(writer, clock=lambda: next(ticks), wall=lambda: AT, pid=pid, version="0.0.1")
    for record in records:
        tracer.emit(record)
    if close:
        tracer.close()
    else:
        writer.close()
    return writer.directory


def drop_line(run: Path, n: int) -> None:
    path = run / "trace.jsonl"
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(line for line in lines if json.loads(line)["n"] != n))


def hare_trace(capsys: pytest.CaptureFixture[str], run: Path, *args: str) -> tuple[int, str, str]:
    code = main(["trace", "--run", str(run), *args])
    out, err = capsys.readouterr()
    return code, out, err


def numbers(out: str) -> list[int]:
    return [int(line.split()[1]) for line in out.splitlines()]


def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


@pytest.fixture
def run(tmp_path: Path, clean_env: Path) -> Path:
    return write_run(tmp_path / "traces")


# ---- everything ----


def test_a_whole_run(capsys: pytest.CaptureFixture[str], run: Path) -> None:
    code, out, err = hare_trace(capsys, run)

    assert code == 0
    assert err == f"── {RUN} ──\n"
    assert numbers(out) == list(range(1, 15))
    lines = out.splitlines()
    assert lines[0].split() == ["1.0", "1", "trace.started", "pid=4242", "version=0.0.1"]
    assert lines[5].split() == [
        "6.0",
        "6",
        "ipc",
        "in",
        "c1",
        "rpc.request",
        "turn.start",
        "c1:2",
        '{"session_id":',
        f'"{SID}",',
        '"text":',
        '"hi"}',
    ]
    assert lines[9].split()[2:] == [
        "llm",
        "out",
        SID,
        "t1",
        "s1",
        "a1",
        "13B",
        "llm/000010-request.json",
    ]
    # A response says how long it took since its request.
    assert lines[10].split()[2:] == [
        "llm",
        "in",
        SID,
        "t1",
        "s1",
        "a1",
        "503",
        "+1.0ms",
        "llm/000011-response.txt",
    ]
    assert lines[11].split()[-1] == "+6.0ms"
    assert lines[8].split()[2:] == ["push", "out", "c2", "overview#2", "session.updated", SID]


def test_raw_prints_the_lines_as_written(capsys: pytest.CaptureFixture[str], run: Path) -> None:
    code, out, _ = hare_trace(capsys, run, "--raw", "-l", "llm")

    written = (run / "trace.jsonl").read_text().splitlines()
    assert code == 0
    assert out.splitlines() == written[9:11]


# ---- filters ----


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param(["-s", SID], [5, 6, 7, 8, 9, 10, 11, 12], id="session"),
        pytest.param(["-s", OTHER], [], id="another-session"),
        pytest.param(["-s", SID, "-s", OTHER], [5, 6, 7, 8, 9, 10, 11, 12], id="session-or"),
        pytest.param(["-c", "c1"], [2, 4, 5, 6, 8, 12, 13], id="conn"),
        pytest.param(["-c", "c1", "-c", "c2"], [2, 3, 4, 5, 6, 8, 9, 12, 13], id="conn-or"),
        pytest.param(["-s", SID, "-c", "c2"], [9], id="session-and-conn"),
        pytest.param(["-r", "c1:2"], [6, 12], id="request"),
        pytest.param(["-r", "c2:2"], [], id="request-on-another-conn"),
        pytest.param(["-l", "llm,push"], [8, 9, 10, 11], id="layers-comma"),
        pytest.param(["-l", "llm", "-l", "push"], [8, 9, 10, 11], id="layers-repeated"),
        pytest.param(["-l", "event"], [7], id="event"),
        pytest.param(["-d", "in"], [4, 6, 11], id="in"),
        pytest.param(["-d", "out"], [5, 8, 9, 10, 12], id="out"),
        pytest.param(["-s", SID, "-l", "ipc", "-d", "out"], [5, 12], id="all-three"),
    ],
)
def test_filters(
    capsys: pytest.CaptureFixture[str], run: Path, options: list[str], expected: list[int]
) -> None:
    code, out, _ = hare_trace(capsys, run, *options)

    assert code == 0
    assert numbers(out) == expected


def test_a_response_knows_its_request_when_the_request_is_left_out(
    capsys: pytest.CaptureFixture[str], run: Path
) -> None:
    _, out, _ = hare_trace(capsys, run, "-d", "out", "-l", "ipc")

    assert out.splitlines()[-1].split()[-1] == "+6.0ms"


# ---- what is missing ----


def test_a_gap_is_reported_even_when_filtered_out(
    capsys: pytest.CaptureFixture[str], run: Path
) -> None:
    drop_line(run, 7)  # an event; -l llm would not have shown it anyway

    code, out, err = hare_trace(capsys, run, "-l", "llm")

    assert code == 1
    assert numbers(out) == [10, 11]
    assert "hare trace: n=7 is not in the trace (hare-core could not write them" in err


def test_from_prints_from_there_and_still_checks_before(
    capsys: pytest.CaptureFixture[str], run: Path
) -> None:
    drop_line(run, 3)

    code, out, err = hare_trace(capsys, run, "--from", "10")

    assert code == 1
    assert numbers(out) == [10, 11, 12, 13, 14]
    assert "n=3 is not in the trace" in err


def test_a_line_that_is_not_a_record(capsys: pytest.CaptureFixture[str], run: Path) -> None:
    path = run / "trace.jsonl"
    lines = path.read_text().splitlines(keepends=True)
    lines.insert(2, "{oops\n")
    path.write_text("".join(lines))

    code, _, err = hare_trace(capsys, run)

    assert code == 1
    assert "hare trace: line 3: not JSON: '{oops'" in err


def test_a_websocket_connection_shows_its_principal(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, clean_env: Path
) -> None:
    opened = ConnOpened(conn="c1", peer="10.0.0.7:40000", transport="ws", principal="3b1f09ac")
    run = write_run(tmp_path, [opened])

    _, out, _ = hare_trace(capsys, run)

    assert out.splitlines()[1].split()[-4:] == [
        "conn.opened",
        "10.0.0.7:40000",
        "ws",
        "principal=3b1f09ac",
    ]


def test_a_kind_from_a_newer_hare_core_is_shown(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, clean_env: Path
) -> None:
    run = write_run(tmp_path, [], close=False, pid=dead_pid())
    with (run / "trace.jsonl").open("a") as file:
        record = {"kind": "something.new", "conn": "c1"}
        file.write(json.dumps({"n": 2, "t_ms": 2.0, "ts": "x", "record": record}) + "\n")

    _, out, _ = hare_trace(capsys, run)

    assert out.splitlines()[1].split() == ["2.0", "2", "c1", "?", "something.new"]


def test_hare_core_that_died_without_closing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, clean_env: Path
) -> None:
    pid = dead_pid()
    run = write_run(tmp_path, RECORDS[:3], close=False, pid=pid)

    code, out, err = hare_trace(capsys, run)

    assert code == 1
    assert numbers(out) == [1, 2, 3, 4]
    assert (
        f"hare-core (pid {pid}) ended without closing the trace; records after n=4 may be lost"
        in err
    )


def test_a_run_still_going(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, clean_env: Path
) -> None:
    run = write_run(tmp_path, RECORDS[:3], close=False, pid=os.getpid())

    code, _, err = hare_trace(capsys, run)

    assert code == 0
    assert "the run is still going; read up to n=4" in err


# ---- which run ----


def test_the_newest_run_in_hare_trace_dir(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_run(tmp_path, RECORDS[:1], name="20261212-090000-1")
    write_run(tmp_path, RECORDS[:2], name="20261213-090000-2")
    monkeypatch.setenv("HARE_TRACE_DIR", str(tmp_path))

    code = main(["trace"])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == "── 20261213-090000-2 ──\n"
    assert numbers(out) == [1, 2, 3, 4]


def test_a_trace_file_given_directly(capsys: pytest.CaptureFixture[str], run: Path) -> None:
    code, out, _ = hare_trace(capsys, run / "trace.jsonl", "-l", "event")

    assert (code, numbers(out)) == (0, [7])


# ---- bad options ----


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["-s", "1a2b"], "--session: '1a2b' is not a session id (like s-1a2b3c4d)"),
        (["-c", "x3"], "--conn: 'x3' is not a connection id (like c3)"),
        (["-r", "c3"], "--request: 'c3' is not CONN:ID (like c3:7)"),
        (["-l", "ipc,http"], "--layer: http: choose from ipc, event, push, llm"),
        (["--from", "0"], "--from: '0' is not a record number (1, 2, ...) or now"),
        (["--from", "now"], "--from now needs -f"),
    ],
)
def test_bad_options(
    capsys: pytest.CaptureFixture[str], run: Path, options: list[str], message: str
) -> None:
    code, out, err = hare_trace(capsys, run, *options)

    assert (code, out, err) == (2, "", f"hare trace: {message}\n")


def test_trace_off(capsys: pytest.CaptureFixture[str], clean_env: Path) -> None:
    assert main(["trace"]) == 2
    assert (
        capsys.readouterr().err == "hare trace: trace is off: set HARE_TRACE_DIR, or give --run\n"
    )


def test_no_run_yet(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARE_TRACE_DIR", str(tmp_path / "traces"))

    assert main(["trace"]) == 2
    assert capsys.readouterr().err == f"hare trace: no trace in {tmp_path / 'traces'}\n"


def test_no_such_run(capsys: pytest.CaptureFixture[str], tmp_path: Path, clean_env: Path) -> None:
    code, _, err = hare_trace(capsys, tmp_path / "nowhere")

    assert (code, err) == (2, f"hare trace: no trace at {tmp_path / 'nowhere'}\n")


# ---- following ----


def entry(n: int, kind: str = "conn.closed") -> Entry:
    data = {"n": n, "t_ms": float(n), "ts": "x", "record": {"kind": kind, "conn": "c1"}}
    return Entry(n, json.dumps(data).encode(), data)


def fake_follow(monkeypatch: pytest.MonkeyPatch, items: list[Item]) -> None:
    def follow_runs(trace_dir: Path) -> Iterator[Item]:
        yield from items

    monkeypatch.setattr(trace, "follow_runs", follow_runs)


def test_from_now_prints_what_is_written_after_catching_up(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARE_TRACE_DIR", str(tmp_path))
    fake_follow(
        monkeypatch,
        [
            RunStarted(tmp_path / "20261213-100000-1"),
            entry(1),
            CaughtUp(),
            entry(2),
            RunEnded("closed", 2, True, 1),
            RunStarted(tmp_path / "20261213-110000-2"),
            entry(1),
            RunEnded("closed", 1, True, 2),
        ],
    )

    assert main(["trace", "-f", "--from", "now"]) == 0
    out, err = capsys.readouterr()

    assert numbers(out) == [2, 1]
    assert err == "── 20261213-100000-1 ──\n── 20261213-110000-2 ──\n"


def test_ctrl_c_sums_up_what_was_missing(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARE_TRACE_DIR", str(tmp_path))

    def follow_runs(trace_dir: Path) -> Iterator[Item]:
        yield RunStarted(tmp_path / RUN)
        yield entry(1)
        yield Missing(2, 4)
        yield entry(5)
        raise KeyboardInterrupt

    monkeypatch.setattr(trace, "follow_runs", follow_runs)

    code = main(["trace", "-f"])
    out, err = capsys.readouterr()

    assert code == 130
    assert numbers(out) == [1, 5]
    assert err.endswith("hare trace: read up to n=5; missing n=2-4\n")

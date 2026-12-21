"""`hare trace`: read hare-core's trace, filtered, and as it is written (docs/design/trace-cli.md).

    $ hare trace -s s-1a2b3c4d -l llm
    ── 20261213-101502-51200 ──
         13.6     17  llm   out       s-1a2b3c4d t1 s1 a1 902B llm/000017-request.json
        140.2     18  llm   in        s-1a2b3c4d t1 s1 a1 503 +126.6ms llm/000018-response.txt

Filters: the same option given twice means either; different options mean both.
--raw prints each matching line exactly as written, for jq. Reports go to stderr, so
stdout holds records only.

No `n` goes unaccounted for: each is printed, left out by the filters, or reported
missing on stderr, filters or not (cli/trace_reader.py does the accounting).

Exit codes: 0 when every `n` read is accounted for; 1 when some are missing, a line is
not a record, or the run did not end properly; 2 for bad options, or no trace to read;
130 on Ctrl+C.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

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
    read_run,
)
from hare_code.config import Config
from hare_code.protocol.trace import TRACE_FILE_NAME

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

SESSION_ID = re.compile(r"^s-[0-9a-f]{8}$")
CONN_ID = re.compile(r"^c[0-9]+$")
REQUEST_ID = re.compile(r"^(c[0-9]+):(.+)$")
LAYERS = ("ipc", "event", "push", "llm")
SUMMARY_CHARS = 60

_LAYER = {
    "conn.opened": "ipc",
    "conn.closed": "ipc",
    "rpc.request": "ipc",
    "rpc.notification": "ipc",
    "rpc.response": "ipc",
    "line.unparsed": "ipc",
    "event": "event",
    "push": "push",
    "llm.http.request": "llm",
    "llm.http.response": "llm",
    "llm.http.error": "llm",
}
_DIRECTION = {
    "rpc.request": "in",
    "rpc.notification": "in",
    "rpc.response": "out",
    "push": "out",
    "llm.http.request": "out",
    "llm.http.response": "in",
    "llm.http.error": "in",
}


class UsageError(Exception):
    pass


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-s",
        "--session",
        action="append",
        default=[],
        metavar="SESSION",
        help="only this session (s-1a2b3c4d): its events, pushes and LLM calls, and the "
        "requests that name it with their responses",
    )
    parser.add_argument(
        "-c",
        "--conn",
        action="append",
        default=[],
        metavar="CONN",
        help="only this connection (c3)",
    )
    parser.add_argument(
        "-r",
        "--request",
        action="append",
        default=[],
        metavar="CONN:ID",
        help="only this request and its response (c3:7)",
    )
    parser.add_argument(
        "-l",
        "--layer",
        action="append",
        default=[],
        metavar="LAYER",
        help="only these layers: ipc, event, push, llm (comma-separated, or repeated)",
    )
    parser.add_argument(
        "-d",
        "--direction",
        choices=("in", "out"),
        help="only what came into hare-core, or what it sent; leaves out conn.* and event, "
        "which have no direction",
    )
    parser.add_argument(
        "--raw", action="store_true", help="print each matching line as written, for jq"
    )
    parser.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="keep reading as hare-core writes, and on into its next run",
    )
    parser.add_argument(
        "--from",
        dest="start",
        metavar="N|now",
        help="print from record N on, or with -f, only what is written from now on; "
        "everything before is still checked",
    )
    parser.add_argument(
        "--run",
        type=Path,
        metavar="PATH",
        help="a run directory or its trace.jsonl (default: the newest run in HARE_TRACE_DIR)",
    )
    parser.epilog = (
        "The same option twice means either; different options mean both: "
        "-s s-1a2b3c4d -c c2 -l push is what session s-1a2b3c4d pushed to c2."
    )


# ---- filters ----


def _id_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


@dataclass(frozen=True)
class Seen:
    session: str | None = None  # the session a request named, or its response's request
    elapsed_ms: float | None = None  # a response: since its request


@dataclass
class Pairs:
    """Requests waiting for their responses, so a response knows its request even when the
    request was filtered out. Every entry goes through `see`, whatever the filters."""

    rpc: dict[tuple[Any, str], tuple[float, str | None]] = field(default_factory=dict)
    llm: dict[tuple[Any, ...], float] = field(default_factory=dict)

    def see(self, entry: Entry) -> Seen:
        record, kind = entry.record, entry.kind
        t_ms = entry.data.get("t_ms")
        t_ms = float(t_ms) if isinstance(t_ms, int | float) else 0.0
        if kind == "rpc.request":
            session = _session_in(record.get("params"))
            self.rpc[(record.get("conn"), _id_text(record.get("id")))] = (t_ms, session)
            return Seen(session=session)
        if kind == "rpc.response":
            key = (record.get("conn"), _id_text(record.get("id")))
            if key in self.rpc:
                started, session = self.rpc.pop(key)
                return Seen(session=session, elapsed_ms=t_ms - started)
            return Seen()
        if kind.startswith("llm.http."):
            call = tuple(record.get(name) for name in ("session_id", "turn", "step", "attempt"))
            if kind == "llm.http.request":
                self.llm[call] = t_ms
            elif call in self.llm:
                return Seen(elapsed_ms=t_ms - self.llm.pop(call))
        return Seen()


def _session_in(params: Any) -> str | None:
    if isinstance(params, dict) and isinstance(params.get("session_id"), str):
        session: str = params["session_id"]
        return session
    return None


@dataclass(frozen=True)
class Filter:
    sessions: frozenset[str] = frozenset()
    conns: frozenset[str] = frozenset()
    requests: frozenset[tuple[str, str]] = frozenset()
    layers: frozenset[str] = frozenset()
    direction: str | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "Filter":
        """Raises UsageError naming the option whose value is wrong."""
        for value in args.session:
            if not SESSION_ID.match(value):
                raise UsageError(f"--session: {value!r} is not a session id (like s-1a2b3c4d)")
        for value in args.conn:
            if not CONN_ID.match(value):
                raise UsageError(f"--conn: {value!r} is not a connection id (like c3)")
        requests = set()
        for value in args.request:
            match = REQUEST_ID.match(value)
            if not match:
                raise UsageError(f"--request: {value!r} is not CONN:ID (like c3:7)")
            requests.add((match.group(1), match.group(2)))
        layers = {name.strip() for value in args.layer for name in value.split(",")}
        if unknown := layers - set(LAYERS):
            raise UsageError(
                f"--layer: {', '.join(sorted(unknown))}: choose from {', '.join(LAYERS)}"
            )
        return cls(
            frozenset(args.session),
            frozenset(args.conn),
            frozenset(requests),
            frozenset(layers),
            args.direction,
        )

    def matches(self, entry: Entry, seen: Seen) -> bool:
        record, kind = entry.record, entry.kind
        if self.sessions and not self._session_matches(record, kind, seen):
            return False
        if self.conns and record.get("conn") not in self.conns:
            return False
        if self.requests and not (
            kind in ("rpc.request", "rpc.response")
            and (record.get("conn"), _id_text(record.get("id"))) in self.requests
        ):
            return False
        if self.layers and _LAYER.get(kind) not in self.layers:
            return False
        return self.direction is None or direction_of(record, kind) == self.direction

    def _session_matches(self, record: dict[str, Any], kind: str, seen: Seen) -> bool:
        if record.get("session_id") in self.sessions or seen.session in self.sessions:
            return True
        result = record.get("result") if kind == "rpc.response" else None
        return isinstance(result, dict) and result.get("session_id") in self.sessions


def direction_of(record: dict[str, Any], kind: str) -> str | None:
    if kind == "line.unparsed":
        direction = record.get("direction")
        return direction if isinstance(direction, str) else None
    return _DIRECTION.get(kind)


# ---- output ----


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= SUMMARY_CHARS else text[: SUMMARY_CHARS - 1] + "…"


def _llm_call(record: dict[str, Any]) -> str:
    return (
        f"{record.get('session_id')} t{record.get('turn')} s{record.get('step')} "
        f"a{record.get('attempt')}"
    )


def _summary(record: dict[str, Any], kind: str, seen: Seen) -> str:
    took = f" +{seen.elapsed_ms:.1f}ms" if seen.elapsed_ms is not None else ""
    request = f"{record.get('conn')}:{_id_text(record.get('id'))}"
    match kind:
        case "trace.started":
            return f"trace.started pid={record.get('pid')} version={record.get('version')}"
        case "trace.closed":
            return f"trace.closed last_n={record.get('last_n')}"
        case "conn.opened":
            text = f"conn.opened {record.get('peer')}"
            if record.get("transport") == "ws":
                text += " ws"
            if record.get("principal") is not None:
                text += f" principal={record.get('principal')}"
            return text
        case "conn.closed":
            return "conn.closed"
        case "rpc.request":
            return f"rpc.request {record.get('method')} {request} {_short(record.get('params'))}"
        case "rpc.notification":
            return f"rpc.notification {record.get('method')} {_short(record.get('params'))}"
        case "rpc.response":
            error = record.get("error")
            body = f"error {_short(error)}" if error is not None else _short(record.get("result"))
            return f"rpc.response {request} {body}{took}"
        case "push":
            if record.get("stream") == "overview":
                return (
                    f"overview#{record.get('seq')} {record.get('type')} {record.get('session_id')}"
                )
            return f"{record.get('session_id')}#{record.get('seq')} {record.get('type')}"
        case "line.unparsed":
            return f"line.unparsed {record.get('size')}B {_short(record.get('head'))}"
        case "event":
            step = f" s{record['step']}" if record.get("step") is not None else ""
            detail = f" {_short(record['detail'])}" if record.get("detail") else ""
            return (
                f"{record.get('session_id')}#{record.get('seq')} {record.get('type')} "
                f"t{record.get('turn')}{step}{detail}"
            )
        case "llm.http.request":
            return f"{_llm_call(record)} {record.get('body_bytes')}B {record.get('body_file')}"
        case "llm.http.response":
            return f"{_llm_call(record)} {record.get('status')}{took} {record.get('body_file')}"
        case "llm.http.error":
            return f"{_llm_call(record)} error {_short(record.get('error'))}{took}"
        case _:
            return f"? {kind}"


def format_human(entry: Entry, seen: Seen) -> str:
    record, kind = entry.record, entry.kind
    t_ms = entry.data.get("t_ms")
    when = f"{t_ms:9.1f}" if isinstance(t_ms, int | float) else f"{'?':>9}"
    layer = _LAYER.get(kind, "")
    direction = direction_of(record, kind) or ""
    conn = record.get("conn") if isinstance(record.get("conn"), str) else ""
    return (
        f"{when} {entry.n:6d}  {layer:<5} {direction:<3} {conn:<5} {_summary(record, kind, seen)}"
    )


# ---- reports: on stderr ----


def _numbers(first: int, last: int) -> str:
    return f"n={first}" if first == last else f"n={first}-{last}"


@dataclass
class Report:
    """What `hare trace` says on stderr, and whether anything went unaccounted for."""

    out: TextIO
    incomplete: bool = False
    missing: list[tuple[int, int]] = field(default_factory=list)

    def say(self, text: str) -> None:
        print(f"hare trace: {text}", file=self.out, flush=True)

    def item(self, item: Item) -> None:
        match item:
            case Missing(first, last):
                self.incomplete = True
                self.missing.append((first, last))
                verb = "is" if first == last else "are"
                self.say(
                    f"{_numbers(first, last)} {verb} not in the trace "
                    "(hare-core could not write them; see hare-core.log)"
                )
            case Unreadable(line_no, why, head, n):
                self.incomplete = True
                which = f" (n={n})" if n is not None else ""
                self.say(f"line {line_no}{which}: {why}: {head!r}")
            case RunStarted(directory):
                print(f"── {directory.name} ──", file=self.out, flush=True)
            case RunEnded():
                self._ended(item)
            case Entry() | CaughtUp():
                pass

    def _ended(self, ended: RunEnded) -> None:
        if not ended.started:
            self.incomplete = True
            self.say("this trace has no trace.started record; cannot tell whether it is whole")
        match ended.how:
            case "closed":
                pass
            case "died":
                self.incomplete = True
                self.say(
                    f"hare-core (pid {ended.pid}) ended without closing the trace; "
                    f"records after n={ended.last_n} may be lost"
                )
            case "running":
                still = "; its next line is still being written" if ended.unfinished else ""
                self.say(f"the run is still going; read up to n={ended.last_n}{still}")
            case "replaced":
                self.incomplete = True
                self.say("the trace file was replaced while being read; stopped")
            case "shrunk":
                self.incomplete = True
                self.say("the trace file got shorter while being read; stopped")

    def interrupted(self, last_n: int) -> None:
        if self.missing:
            gaps = ", ".join(_numbers(first, last) for first, last in self.missing)
            self.say(f"read up to n={last_n}; missing {gaps}")


# ---- the command ----


def _items(args: argparse.Namespace, config: Config) -> Iterator[Item]:
    """What to read: --run, or the newest run in HARE_TRACE_DIR. Raises UsageError."""
    if args.run is not None:
        path = args.run / TRACE_FILE_NAME if args.run.is_dir() else args.run
        if not path.is_file():
            raise UsageError(f"no trace at {args.run}")
        return _one_run(path, follow=args.follow)
    if config.trace_dir is None:
        raise UsageError("trace is off: set HARE_TRACE_DIR, or give --run")
    if args.follow:
        return follow_runs(config.trace_dir)
    run = latest_run(config.trace_dir)
    if run is None:
        raise UsageError(f"no trace in {config.trace_dir}")
    return _one_run(run / TRACE_FILE_NAME, follow=False)


def _one_run(path: Path, *, follow: bool) -> Iterator[Item]:
    yield RunStarted(path.parent)
    yield from read_run(path, follow=follow)


def _start(args: argparse.Namespace) -> int | None:
    """--from as the first `n` to print; None for "now". Raises UsageError."""
    if args.start is None:
        return 1
    if args.start == "now":
        if not args.follow:
            raise UsageError("--from now needs -f")
        return None
    if not args.start.isdigit() or int(args.start) < 1:
        raise UsageError(f"--from: {args.start!r} is not a record number (1, 2, ...) or now")
    return int(args.start)


def run(args: argparse.Namespace, config: Config) -> int:
    report = Report(sys.stderr)
    try:
        matches = Filter.from_args(args)
        start = _start(args)
        items = _items(args, config)
    except UsageError as exc:
        report.say(str(exc))
        return EXIT_USAGE

    stdout = sys.stdout
    pairs = Pairs()
    runs_seen = 0
    caught_up = False  # the first run has been read up to where it was when we began
    last_n = 0
    try:
        for item in items:
            match item:
                case Entry():
                    last_n = item.n
                    seen = pairs.see(item)
                    if runs_seen > 1:  # --from is about the first run; later ones are new
                        shown = True
                    elif start is None:  # --from now
                        shown = caught_up
                    else:
                        shown = item.n >= start
                    if shown and matches.matches(item, seen):
                        if args.raw:
                            stdout.flush()
                            stdout.buffer.write(item.raw + b"\n")
                        else:
                            stdout.write(format_human(item, seen) + "\n")
                        if args.follow:
                            stdout.flush()
                case CaughtUp():
                    caught_up = True
                    stdout.flush()
                case RunStarted():
                    runs_seen += 1
                    pairs = Pairs()
                case _:
                    pass
            report.item(item)
    except KeyboardInterrupt:
        report.interrupted(last_n)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # Whoever read stdout stopped reading (`| head`). Point stdout at /dev/null so the
        # flush at exit does not fail all over again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_OK
    except OSError as exc:
        report.say(f"cannot read the trace: {exc}")
        return EXIT_INCOMPLETE
    stdout.flush()
    return EXIT_INCOMPLETE if report.incomplete else EXIT_OK

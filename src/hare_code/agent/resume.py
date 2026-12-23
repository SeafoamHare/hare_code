"""Resuming a session: its history and state, rebuilt from the records of its session file.

    records = list(read_records(path))
    restored = restore(records, tail_size=1000)  # ResumeError when it cannot be resumed
    restored.history                             # what the model saw before the session closed

The session file is the only record kept (docs/design/session-resume.md 2). The history is
what its events add up to, by the loop's own rules (agent/loop.py):

    turn.started    the text joins the last user message, or starts a new one
    llm.replied     the reply; cut off by max_tokens with tool calls: CUT_OFF for each
    tool.started    the call began
    tool.finished   the call's result, as it went into the history
    approval.*      nothing: they come between a call's tool.started and tool.finished
    sandbox.changed nothing: it may come there too
    subagent.*      nothing: started and finished in an agent call, or in the background
    history.cleared the same results cleared again, by compact.clear_results
    history.compacted   its summary put in again, by compact.compacted; nothing if it failed
    other events, and the end of the records, first settle the calls still unanswered

Only the root agent's events count (events.is_root). A subagent's events are in the same
file, with agent set, but its history was never the session's: all the root got of it is
the agent call's tool.finished (docs/design/subagents.md 7.3).

Settling answers every call of the last reply in one user message, in order: its
tool.finished result if it has one, interrupted(...) if it started, NOT_STARTED if not.
That is what a cancel leaves (a turn is cancelled only while a tool runs, after its
tool.started), and a crash leaves the same: a tool cut off midway may have done part of
its work. Whether it is safe to run again comes from the built-in tools' own declarations
(tools.is_idempotent): a session file only holds calls to them. A test holds the rules
to the loop: the history an AgentRunner built and the one rebuilt from its records are
equal.

open_to_resume does the whole of it for a file: it locks the file first (JsonlRecorder),
so nobody else appends to it while it is read, and the recorder it returns goes on
writing to it.

A crash may also leave a turn without an end, and subagents that never finished.
closing_events gives what a cancel would have emitted, with turn.failed for each turn and
subagent.finished(outcome="lost") for each subagent, so every turn.started in the file
still has one end and every subagent.started one subagent.finished (subagents.md 6.5).
They change nothing in the rebuilt history.
"""

import logging
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from hare_code.agent.compact import clear_results, compacted
from hare_code.agent.events import (
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    HistoryCleared,
    HistoryCompacted,
    LLMReplied,
    Record,
    SandboxChanged,
    SessionEvent,
    SessionResumed,
    SessionSettings,
    SessionStarted,
    SubagentFinished,
    SubagentStarted,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
    agent_of,
    is_root,
)
from hare_code.agent.llm import Usage, total_usage
from hare_code.agent.loop import NOT_STARTED, add_user_text, cut_off, interrupted
from hare_code.agent.messages import (
    HistoryError,
    Message,
    ToolResultBlock,
    ToolUseBlock,
    user,
    validate_history,
)
from hare_code.agent.recorder import JsonlRecorder, RecordFileError, read_records
from hare_code.agent.tools import is_idempotent

log = logging.getLogger(__name__)

type Outcome = Literal["finished", "failed", "cancelled"]
_OUTCOMES: dict[type, Outcome] = {
    TurnFinished: "finished",
    TurnFailed: "failed",
    TurnCancelled: "cancelled",
}

# turn.failed's error for a turn that a crash left without an end.
PROCESS_ENDED = "the process ended before this turn did"
# subagent.finished's error for a subagent that a crash left running.
SUBAGENT_LOST = "the process ended before this subagent did"


class ResumeError(ValueError):
    """The records cannot be resumed: a file from before resuming existed, or a history
    that would not be valid to send."""


@dataclass(frozen=True)
class OpenTurn:
    """A turn the file has no end for: the process stopped while it ran."""

    turn: int
    unfinished: tuple[ToolUseBlock, ...]  # calls that started and never finished
    usage: Usage | None  # what its replies cost, as turn.failed carries it
    agent: str | None = None  # whose turn: None for the session's own agent


@dataclass(frozen=True)
class LostSubagent:
    """A subagent the file has a subagent.started for and no subagent.finished."""

    started: SubagentStarted
    steps: int  # the LLM calls it made, as subagent.finished counts them
    usage: Usage | None
    open_turn: OpenTurn | None  # its turn, if it had started and not ended


@dataclass(frozen=True)
class Restored:
    history: tuple[Message, ...]
    settings: SessionSettings  # of the last session.started or session.resumed
    last_seq: int
    turns: int  # turns started so far
    open_turn: OpenTurn | None
    tail: tuple[Record, ...]  # the last records, for the runner's replay buffer
    # How the last turn that ended, ended, and what the session's turns cost, as hare-core
    # sums them up: turns that reported no usage are left out.
    last_outcome: Outcome | None = None
    usage: Usage | None = None
    lost: tuple[LostSubagent, ...] = ()  # in the order they started
    # How the root's own subagents that ended did, as the file says (root_subagents).
    subagents: tuple[SubagentFinished, ...] = ()


class _Rebuild:
    def __init__(self) -> None:
        self.history: list[Message] = []
        self._calls: tuple[ToolUseBlock, ...] = ()  # the last reply's, still unanswered
        self._started: set[str] = set()
        self._results: dict[str, ToolResultBlock] = {}

    def add(self, event: AgentEvent) -> None:
        match event:
            case ToolStarted(call=call):
                self._started.add(call.id)
            case ToolFinished(result=result):
                self._results[result.tool_use_id] = result
            case ApprovalRequested() | ApprovalResolved() | SandboxChanged():
                pass  # between a call's tool.started and its tool.finished
            case SubagentStarted() | SubagentFinished():
                pass  # within an agent call, or in the background at any time
            case TurnStarted(text=text):
                self.settle()
                add_user_text(self.history, text)
            case LLMReplied(message=message, stop_reason=stop_reason):
                self.settle()
                self.history.append(message)
                calls = message.tool_uses
                if calls and stop_reason == "max_tokens":
                    self.history.append(user(*(cut_off(call) for call in calls)))
                else:
                    self._calls = calls
            case HistoryCleared(call_ids=ids):
                self.settle()  # the loop clears after a step's results joined the history
                self.history, _ = clear_results(self.history, ids)
            case HistoryCompacted(summary=str(summary), kept_from=kept_from):
                self.settle()
                self.history = compacted(self.history, summary, kept_from)
            case _:
                self.settle()

    def settle(self) -> None:
        """Answer the last reply's calls, if they are still unanswered."""
        if not self._calls:
            return
        self.history.append(user(*(self._result(call) for call in self._calls)))
        self._calls, self._started, self._results = (), set(), {}

    def unfinished(self) -> tuple[ToolUseBlock, ...]:
        """The calls that started and have no result yet."""
        started, results = self._started, self._results
        return tuple(c for c in self._calls if c.id in started and c.id not in results)

    def _result(self, call: ToolUseBlock) -> ToolResultBlock:
        if call.id in self._results:
            return self._results[call.id]
        if call.id not in self._started:
            content = NOT_STARTED
        else:
            content = interrupted(is_idempotent(call.name))
        return ToolResultBlock(tool_use_id=call.id, content=content, is_error=True)


class _Run:
    """One agent's turns as far as the records go: enough to end its last one."""

    def __init__(self) -> None:
        self.rebuild = _Rebuild()
        self.open_turn: int | None = None
        self.usages: list[Usage | None] = []  # of the last turn
        self.steps = 0  # LLM calls over all its turns

    def add(self, event: AgentEvent) -> None:
        self.rebuild.add(event)
        match event:
            case TurnStarted(turn=turn):
                self.open_turn, self.usages = turn, []
            case LLMReplied(usage=usage):
                self.usages.append(usage)
                self.steps += 1
            case HistoryCompacted(turn=int(), usage=Usage() as usage):
                self.usages.append(usage)  # the loop adds a summary call's usage when it has one
            case TurnFinished() | TurnFailed() | TurnCancelled():
                self.open_turn = None
            case _:
                pass

    def opened(self, agent: str | None) -> OpenTurn | None:
        """Its turn the records have no end for, if any."""
        if self.open_turn is None:
            return None
        unfinished = self.rebuild.unfinished()
        return OpenTurn(self.open_turn, unfinished, total_usage(self.usages), agent)


def rebuild_history(records: Iterable[Record]) -> list[Message]:
    """The history these records add up to, as the loop built it."""
    rebuild = _Rebuild()
    for record in records:
        if is_root(record.event):
            rebuild.add(record.event)
    rebuild.settle()
    return rebuild.history


def restore(records: Sequence[Record], *, tail_size: int) -> Restored:
    """Everything needed to go on with the session these records are of.

    The first record must be session.started: an older file does not say what the session
    was built with. Raises ResumeError otherwise, or when the rebuilt history is not one
    the LLM would accept.
    """
    if not records or not isinstance(records[0].event, SessionStarted):
        raise ResumeError("the session file was recorded before sessions could be resumed")
    root = _Run()
    subagents: dict[str, _Run] = {}  # by path
    started: dict[str, SubagentStarted] = {}  # not finished yet
    ended: list[SubagentFinished] = []  # the root's own
    settings: SessionEvent = records[0].event
    turns = 0
    last_outcome: Outcome | None = None
    spent: Usage | None = None
    for record in records:
        event = record.event
        match event:
            case SubagentStarted(id=path):
                started[path] = event
            case SubagentFinished(id=path):
                started.pop(path, None)
                if event.agent is None:
                    ended.append(event)
            case _:
                pass
        agent = agent_of(event)
        if agent is not None:  # a subagent's: its turns, usage and history are not the session's
            subagents.setdefault(agent, _Run()).add(event)
            continue
        root.add(event)
        match event:
            case SessionStarted() | SessionResumed():
                settings = event
            case TurnStarted(turn=turn):
                turns = turn
            case HistoryCompacted(turn=None, usage=Usage() as usage):  # between turns
                spent = usage if spent is None else spent + usage
            case TurnFinished() | TurnFailed() | TurnCancelled():
                last_outcome = _OUTCOMES[type(event)]
                if event.usage is not None:
                    spent = event.usage if spent is None else spent + event.usage
            case _:
                pass
    open_turn = root.opened(None)
    root.rebuild.settle()
    _check(root.rebuild.history)
    return Restored(
        history=tuple(root.rebuild.history),
        settings=settings.settings(),
        last_seq=records[-1].seq,
        turns=turns,
        open_turn=open_turn,
        tail=tuple(records[-tail_size:]),
        last_outcome=last_outcome,
        usage=spent,
        lost=tuple(_lost(event, subagents.get(path)) for path, event in started.items()),
        subagents=tuple(ended),
    )


def root_subagents(restored: Restored) -> tuple[SubagentFinished, ...]:
    """How every subagent the root started ended: as the file says, then the ones
    closing_events ends as lost. What the root's Spawner goes on from (its `earlier`)."""
    closing = closing_events(restored)
    lost = (e for e in closing if isinstance(e, SubagentFinished) and e.agent is None)
    return restored.subagents + tuple(lost)


def _lost(started: SubagentStarted, run: _Run | None) -> LostSubagent:
    if run is None:  # the process ended before its turn started
        return LostSubagent(started, steps=0, usage=None, open_turn=None)
    return LostSubagent(started, run.steps, total_usage(run.usages), run.opened(started.id))


def closing_events(restored: Restored) -> list[AgentEvent]:
    """What a cancel would have emitted for whatever the records left running: each turn
    without an end ends with turn.failed, each subagent with subagent.finished(lost).

    In the order a cancel goes: a subagent's own subagents end before it, and it before
    the call that waited for it, so that call's tool.finished comes after its end.
    """
    lost = {sub.started.id for sub in restored.lost}

    def close(agent: str | None, open_turn: OpenTurn | None) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        for sub in restored.lost:
            parent = sub.started.agent
            # The root also takes those whose parent ended: nothing else would end them.
            if parent == agent or (agent is None and parent not in lost):
                events += close(sub.started.id, sub.open_turn)
                events.append(
                    SubagentFinished(
                        turn=sub.started.turn,
                        agent=parent,
                        id=sub.started.id,
                        outcome="lost",
                        error=SUBAGENT_LOST,
                        steps=sub.steps,
                        usage=sub.usage,
                    )
                )
        if open_turn is not None:
            events += _closing_turn(open_turn)
        return events

    return close(None, restored.open_turn)


def _closing_turn(open_turn: OpenTurn) -> list[AgentEvent]:
    """What a cancel would have emitted for this turn, ending it with turn.failed."""
    turn, agent = open_turn.turn, open_turn.agent
    events: list[AgentEvent] = [
        ToolFinished(
            turn=turn,
            agent=agent,
            name=call.name,
            result=ToolResultBlock(
                tool_use_id=call.id, content=interrupted(is_idempotent(call.name)), is_error=True
            ),
            duration_ms=0,
        )
        for call in open_turn.unfinished
    ]
    events.append(TurnFailed(turn=turn, agent=agent, error=PROCESS_ENDED, usage=open_turn.usage))
    return events


def _check(history: Sequence[Message]) -> None:
    """Raise ResumeError unless the next turn's text makes `history` valid to send."""
    if not history:
        return
    after_next_text = list(history)
    add_user_text(after_next_text, "next")
    try:
        validate_history(after_next_text)
    except HistoryError as exc:
        raise ResumeError(f"the history rebuilt from the session file is not valid: {exc}") from exc


def open_to_resume(path: Path, *, tail_size: int) -> tuple[JsonlRecorder, Restored]:
    """Lock the session file at `path`, read it, and restore the session.

    The recorder returned holds the lock and appends to the same file; the caller closes
    it (the runner does, in aclose). Raises FileNotFoundError when there is no such file,
    FileInUseError (an OSError) when another hare process records to it, and ResumeError
    when it cannot be resumed.
    """
    if not path.is_file():
        raise FileNotFoundError(f"no such session file: {path}")
    recorder = JsonlRecorder(path)  # the lock, before anything is read
    try:
        _end_last_line(path)
        restored = restore(list(read_records(path)), tail_size=tail_size)
    except (RecordFileError, UnicodeDecodeError) as exc:
        recorder.close()
        raise ResumeError(f"damaged session file: {exc}") from exc
    except BaseException:
        recorder.close()
        raise
    return recorder, restored


def recorded_owner(path: Path) -> str | None:
    """Whose session the file at `path` is, from its first record alone, without the lock.
    None when it does not say, or cannot be read."""
    try:
        first = next(read_records(path), None)
    except (OSError, RecordFileError, UnicodeDecodeError):
        return None
    if first is None or not isinstance(first.event, SessionStarted):
        return None
    return first.event.owner


def _end_last_line(path: Path) -> None:
    """Make the file end with a whole line, so the next record starts a line of its own.

    A crash mid-write leaves a last line without its newline. read_records skips it, but
    a record appended to it would make one bad line in the middle of the file, and the
    file could never be read again. Such a line is cut off, since it was never readable;
    one that is a whole record without its newline only gets the newline.
    """
    with path.open("r+b") as file:
        size = file.seek(0, os.SEEK_END)
        if size == 0:
            return
        file.seek(size - 1)
        if file.read(1) == b"\n":
            return
        start = size
        while start > 0:
            step = min(64 * 1024, start)
            start -= step
            file.seek(start)
            newline = file.read(step).rfind(b"\n")
            if newline >= 0:
                start += newline + 1
                break
        file.seek(start)
        last = file.read()
        try:
            Record.model_validate_json(last)
        except ValidationError:
            log.warning("cutting off a last line a crash left", extra={"path": str(path)})
            file.truncate(start)
        else:
            file.seek(size)
            file.write(b"\n")

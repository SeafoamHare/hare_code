"""AgentRunner: one session, owned in one place: its history, LLM, tools, event bus and file.

    runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM, recorder=recorder)
    runner.subscribe(display)            # since_seq=0 would first replay what it missed
    turn = await runner.start_turn("README?")  # once it started; it runs in its own task
    runner.cancel()                      # the turn ends with turn.cancelled
    runner.start_compaction("the API")   # between turns: summarize all but the last turn
    await runner.wait()
    await runner.aclose()

run_turn runs one turn for whoever owns the history; this class is that owner, so the
same session works in `hare chat --local` and in hare-core. It knows nothing of sockets
or the wire format: hare-core puts it behind JSON-RPC (docs/design/s2-protocol.md,
section 7).

Every turn that start_turn starts ends with exactly one of turn.finished, turn.failed or
turn.cancelled, even one cancelled at once: the task starts eagerly, so start_turn returns
only after the loop has taken the text and emitted turn.started. A failed turn is logged,
not raised; watchers learn of it from turn.failed.

A turn for a skill (start_turn's `skill`) first has its file read, which may be the work of
the session's sandbox and take a while. The session is busy from then on, so nothing else
starts in between; a cancel or aclose meanwhile ends the reading, and no turn starts.

A compaction the user asks for (start_compaction) runs the same way, between turns, in the
task a turn would: no turn starts while it runs, and cancel stops it.

The last `replay_size` records stay in memory, so a watcher that subscribes late can catch
up (subscribe's since_seq). Anything older is only in the session file.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from hare_code.agent.compact import CompactionError, Compactor, base_chars
from hare_code.agent.events import (
    EventBus,
    Handler,
    McpLoaded,
    MemoryLoaded,
    Record,
    SessionEvent,
    SkillsLoaded,
    TurnStarted,
)
from hare_code.agent.llm import LLM
from hare_code.agent.loop import DEFAULT_MAX_STEPS, run_turn
from hare_code.agent.messages import Message
from hare_code.agent.recorder import JsonlRecorder
from hare_code.agent.resume import Restored, closing_events
from hare_code.agent.skills import SkillError, turn_text
from hare_code.agent.tools import ToolRegistry

log = logging.getLogger(__name__)

REPLAY_BUFFER_EVENTS = 1000


class TurnInProgressError(RuntimeError):
    """start_turn while a turn is running: a session runs one turn at a time. Also either
    of start_turn and start_compaction while a compaction runs, or start_compaction while a
    turn does."""


class RunnerClosedError(RuntimeError):
    """start_turn after aclose."""


@dataclass(frozen=True)
class Subscription:
    last_seq: int  # seq of the last event so far, 0 when none
    replay_from: int | None  # seq of the first record replayed; None when none was
    unsubscribe: Callable[[], None]


class AgentRunner:
    def __init__(
        self,
        *,
        llm: LLM,
        tools: ToolRegistry,
        system: str,
        max_steps: int = DEFAULT_MAX_STEPS,
        recorder: JsonlRecorder | None = None,
        replay_size: int = REPLAY_BUFFER_EVENTS,
        opening: SessionEvent | None = None,
        memory: MemoryLoaded | None = None,
        skills: SkillsLoaded | None = None,
        mcp: McpLoaded | None = None,
        restored: Restored | None = None,
        compactor: Compactor | None = None,
        bus: EventBus | None = None,
    ) -> None:
        """opening: session.started, or session.resumed with `restored`, emitted at once,
        so it comes before any turn. A subscriber that comes later and wants it subscribes
        with since_seq=0. memory: memory.loaded, the files `system` was made with, emitted
        right after it; skills: skills.loaded, the skills it found, after that; mcp:
        mcp.loaded, its MCP servers and their tools, last.

        restored: a session resumed from its file (agent.resume). The history, the turn
        count and the seq go on from it, and its last records are in the replay buffer.
        A turn the file left open is first ended as a cancel would have, with turn.failed
        (docs/design/session-resume.md 5.3).

        compactor: makes room in the history as it nears the context window
        (agent/compact.py); None never does, and the history only grows.

        bus: the session's, when something in `tools` needs it before the runner exists:
        the root Spawner sends its subagents' events to it (agent_setup.tool_registry). It
        must go on from restored's last seq and have nobody subscribed yet. None: one of
        the runner's own.
        """
        # Checked here: inside the turn task an error would only show up as turn.failed.
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if replay_size < 1:
            raise ValueError("replay_size must be at least 1")
        self._llm = llm
        self._tools = tools
        self._system = system
        self._max_steps = max_steps
        self._recorder = recorder
        self._compactor = compactor
        self._history: list[Message] = list(restored.history) if restored else []
        self._turns = restored.turns if restored else 0
        self._task: asyncio.Task[None] | None = None  # the running turn, or compaction
        self._compacting = False
        self._reading: asyncio.Task[str] | None = None  # the skill of a turn about to start
        self._reading_cancelled = False
        self._closed = False
        last_seq = restored.last_seq if restored else 0
        if bus is not None and bus.last_seq != last_seq:
            raise ValueError(f"the bus goes on from seq {bus.last_seq}, not {last_seq}")
        self._bus = bus if bus is not None else EventBus(last_seq=last_seq)
        self._buffer: deque[Record] = deque(restored.tail if restored else (), maxlen=replay_size)
        self._bus.subscribe(self._observe)
        if recorder is not None:
            self._bus.subscribe(recorder)
        if restored is not None:
            for event in closing_events(restored):  # what a crash left running
                self._bus.emit(event)
        self._opening_seq: int | None = None
        if opening is not None:
            self._bus.emit(opening)
            self._opening_seq = self._bus.last_seq
        if memory is not None:
            self._bus.emit(memory)
        if skills is not None:
            self._bus.emit(skills)
        if mcp is not None:
            self._bus.emit(mcp)

    @property
    def opening_seq(self) -> int | None:
        """seq of the opening event; None without one. A client that subscribes with this
        as since_seq sees what this run of the session began with (memory.loaded), but not
        what came before it."""
        return self._opening_seq

    @property
    def turns(self) -> int:
        """Turns started so far, the running one included."""
        return self._turns

    @property
    def turn_running(self) -> bool:
        """True while a turn runs, or a compaction (start_compaction), or a turn's skill is
        being read: each keeps the next turn from starting."""
        return self._reading is not None or (self._task is not None and not self._task.done())

    @property
    def history(self) -> tuple[Message, ...]:
        return tuple(self._history)

    async def start_turn(self, text: str, *, skill: str | None = None) -> int:
        """Start a turn and return its number, once turn.started is out. Without a skill it
        never waits, so nothing can come between a check before the call and the turn.

        skill: the user asked for this skill (docs/design/skills.md 6.2) and `text` is what
        they typed after its name, possibly nothing. The model is sent the skill's
        instructions and those words. Raises SkillError, and starts nothing, when the
        session has no such skill, it cannot be read, or the reading is cancelled;
        RunnerClosedError when the session closes meanwhile.
        """
        if self._closed:
            raise RunnerClosedError("the session is closed")
        if self.turn_running:
            raise TurnInProgressError(self._busy())
        typed = None
        if skill is not None:
            typed = text.strip() or None
            text = turn_text(skill, await self._read_skill(skill), text)
        # No await from here on: _read_skill left the session free, and it must still be.
        self._compacting = False
        turn = self._turns + 1
        # eager_start: run up to the loop's first await now, so turn.started is out (and
        # _turns updated) before this returns, and a cancel from here on reaches the loop.
        task = asyncio.Task(
            self._run(text, turn, skill, typed), loop=asyncio.get_running_loop(), eager_start=True
        )
        self._task = task
        task.add_done_callback(self._turn_done)
        return turn

    async def _read_skill(self, name: str) -> str:
        """Read a skill for start_turn, keeping the session busy meanwhile."""
        self._reading_cancelled = False
        self._reading = asyncio.create_task(self._tools.read_skill(name))
        try:
            # wait, not await: cancel() ends the reading only, while a cancel of whoever
            # called start_turn is raised here.
            await asyncio.wait({self._reading})
            if self._closed:
                raise RunnerClosedError("the session is closed")
            # The flag, not the task: a cancel may come just after it has finished.
            if self._reading_cancelled:
                raise SkillError(f"skill '{name}' was not loaded: the turn was cancelled")
            return self._reading.result()
        finally:
            self._reading.cancel()
            self._reading = None

    def start_compaction(self, focus: str | None = None) -> int:
        """Compact the history now (compact.Compactor.compact) and return how many turns
        the summary will replace. Call it from a running event loop, between turns.

        Raises TurnInProgressError while a turn or a compaction runs, CompactionError when
        compaction is off or there is nothing to summarize yet.
        """
        if self._closed:
            raise RunnerClosedError("the session is closed")
        if self.turn_running:
            raise TurnInProgressError(self._busy())
        if self._compactor is None:
            raise CompactionError("compaction is off (HARE_CONTEXT_TOKENS=0)")
        turns = self._compactor.turns_to_summarize(self._history)
        task = asyncio.Task(
            self._compact(self._compactor, focus),
            loop=asyncio.get_running_loop(),
            eager_start=True,
        )
        self._task, self._compacting = task, True
        task.add_done_callback(self._compaction_done)
        return turns

    def cancel(self) -> bool:
        """Ask the running turn to stop; False when none is running. turn.cancelled follows,
        unless the turn's skill was still being read: then start_turn raises instead."""
        if self._reading is not None:
            self._reading_cancelled = True
            self._reading.cancel()
            return True
        if self._task is None or self._task.done():
            return False
        self._task.cancel()
        return True

    async def wait(self) -> None:
        """Until the current turn, if any, has ended. Never raises the turn's error."""
        if self._reading is not None:
            await asyncio.wait({self._reading})
        # A done task may belong to an event loop that is already closed (`hare chat
        # --local` runs each turn in its own asyncio.run), and asyncio.wait would touch it.
        if self._task is not None and not self._task.done():
            await asyncio.wait({self._task})

    def subscribe(self, handler: Handler, *, since_seq: int | None = None) -> Subscription:
        """Send handler every record from now on, after replaying those with seq > since_seq.

        Replaying and subscribing happen with no await between them, so no record is
        missed or sent twice. Like the bus, a handler that raises is logged and skipped.
        """
        replay = [] if since_seq is None else [r for r in self._buffer if r.seq > since_seq]
        for record in replay:
            try:
                handler(record)
            except Exception:
                log.exception("event handler failed", extra={"seq": record.seq, "replay": True})
        unsubscribe = self._bus.subscribe(handler)
        return Subscription(
            last_seq=self._bus.last_seq,
            replay_from=replay[0].seq if replay else None,
            unsubscribe=unsubscribe,
        )

    async def aclose(self) -> None:
        """Cancel the running turn and the background subagents (the tools' context's
        Spawner), wait for them, end every subscription, and close the session file.
        Idempotent."""
        self._closed = True
        self.cancel()
        await self.wait()
        subagents = self._tools.context.subagents
        if subagents is not None:
            await subagents.aclose()  # each ends with subagent.finished(cancelled)
        # After the waits: turn.cancelled and subagent.finished still reach the subscribers.
        self._bus.unsubscribe_all()
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None

    async def _run(self, text: str, turn: int, skill: str | None, typed: str | None) -> None:
        await run_turn(
            self._history,
            text,
            turn=turn,
            llm=self._llm,
            tools=self._tools,
            system=self._system,
            max_steps=self._max_steps,
            events=self._bus,
            compactor=self._compactor,
            skill=skill,
            typed=typed,
        )

    async def _compact(self, compactor: Compactor, focus: str | None) -> None:
        await compactor.compact(
            self._history,
            llm=self._llm,
            events=self._bus,
            base_chars=base_chars(self._system, self._tools.specs()),
            focus=focus,
        )

    def _compaction_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("compaction failed", exc_info=error)

    def _busy(self) -> str:
        if self._compacting:
            return "the session is compacting its history"
        if self._reading is not None:
            return f"turn {self._turns + 1} is starting"
        return f"turn {self._turns} is still running"

    def _observe(self, record: Record) -> None:
        self._buffer.append(record)
        if isinstance(record.event, TurnStarted) and record.event.agent is None:
            self._turns = record.event.turn  # a subagent's turns are its own

    def _turn_done(self, task: asyncio.Task[None]) -> None:
        # Retrieving the error here keeps asyncio from warning that it was never retrieved.
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("turn failed", exc_info=error, extra={"turn": self._turns})

"""One agent turn: add the user's words, then call the LLM and run tools until it stops asking.

    history: list[Message] = []
    final = await run_turn(history, "README lines?", turn=1, llm=llm, tools=tools, system=SYSTEM)
    final = await run_turn(history, "And RUNBOOK?", turn=2, llm=llm, tools=tools, system=SYSTEM)

The caller owns `history` and passes the same list to every turn; run_turn appends to it.
The caller also numbers the turns: the history cannot, once compaction summarizes old
turns away (docs/design/compaction.md 7).
However the turn ends (a final answer, the step limit, an LLM error, cancellation), the
history is left valid to send, so the next turn can go on from it:

- Every tool_use gets a tool_result, even when cancelled midway: the tool that was running
  reads INTERRUPTED, the ones after it NOT_STARTED.
- If the previous turn stopped on a user message, the new text joins that message instead
  of starting a second user message in a row.
- A reply that reuses a tool_use id is refused before it joins the history (turn.failed):
  one bad reply must not make every later call fail validation.

The same tool failure (same tool, same error) twice in one turn gets REPEATED_HINT added
to it; a third time, every call of that reply is still answered and the turn then fails
with RepeatedToolFailureError, instead of spending the rest of max_steps on retries that
cannot work. Counts start afresh each turn (docs/design/tasks.md 4.4).

A reply cut off by max_tokens still joins the history. If it has tool calls, none of them
runs, since their input may be incomplete; each is answered with CUT_OFF and the loop goes
on, so the model can retry with smaller calls. If it has none, the turn ends with the
partial answer; its llm.replied carries stop_reason "max_tokens" for the display to flag.

Progress goes to `events` (see hare_code.agent.events); the loop never prints or writes.
With a Compactor, the history may be made smaller before each LLM call, once it nears
the context window (agent/compact.py): history.cleared and history.compacted say so. The
summary call history.compacted makes counts in the turn's usage, and a cancel while it
runs cancels the turn, the history left as it was.

A turn emits, in order:

    turn.started
    history.cleared, history.compacted             before a step's llm.requested, when it does
    llm.requested, llm.replied                     once per step
    tool.started, tool.finished                    per tool, after an llm.replied with tool_use
    approval.requested, approval.resolved          between them, for a tool that needs approval
    turn.finished | turn.failed | turn.cancelled   exactly one, last
"""

import asyncio
import time
from collections import Counter

from hare_code.agent.compact import Compactor, base_chars
from hare_code.agent.events import (
    NULL_SINK,
    EventSink,
    LLMReplied,
    LLMRequested,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import LLM, Usage, total_usage
from hare_code.agent.messages import (
    HistoryError,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    user,
)
from hare_code.agent.tools import ToolRegistry, rerun_note

DEFAULT_MAX_STEPS = 20
# Kept apart: a tool stopped midway may have changed something (a half-written file),
# unless it is idempotent (docs/design/tool-safety.md 7).
INTERRUPTED = f"cancelled while running. {rerun_note(False)}"
INTERRUPTED_IDEMPOTENT = f"cancelled while running. {rerun_note(True)}"
NOT_STARTED = "cancelled before this tool ran"


def interrupted(idempotent: bool) -> str:
    """The result of a call cancelled while it ran."""
    return INTERRUPTED_IDEMPOTENT if idempotent else INTERRUPTED


CUT_OFF = (
    "not run: your reply hit the output token limit (max_tokens) before this call was "
    "complete, so its input may be cut off. Retry with a smaller input, or split the work "
    "into several calls: for a long file, write_file with mode=create and the first part, "
    "then mode=append for each next part; to change part of a file, edit_file."
)


# The same failure this many times in one turn: a hint, then the end of the turn.
REPEAT_HINT_AT = 2
REPEAT_LIMIT = 3
REPEATED_HINT = (
    "[This call failed the same way earlier in this turn; repeating it will not change the "
    "result. Do something else first, or explain the problem in your answer. One more "
    "identical failure ends the turn.]"
)
REPEATED_STOP = (
    f"[This failed {REPEAT_LIMIT} times in this turn with the same error, so the turn was stopped.]"
)

# (tool name, error content) -> how often it came back this turn
type Failures = Counter[tuple[str, str]]


class MaxStepsExceededError(RuntimeError):
    """The LLM kept asking for tools; the turn stopped after max_steps calls."""


class RepeatedToolFailureError(RuntimeError):
    """A tool failed REPEAT_LIMIT times in one turn with the same error."""


async def run_turn(
    history: list[Message],
    user_text: str,
    *,
    turn: int,
    llm: LLM,
    tools: ToolRegistry,
    system: str,
    max_steps: int = DEFAULT_MAX_STEPS,
    events: EventSink = NULL_SINK,
    compactor: Compactor | None = None,
    skill: str | None = None,
    typed: str | None = None,
) -> Message:
    """Run turn number `turn` and return the final assistant message (also the last entry
    of history).

    skill and typed: the turn was started by the user asking for a skill, and user_text is
    what that made of it (TurnStarted); they only go into turn.started.
    """
    if turn < 1:
        raise ValueError("turn must be at least 1")
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1")
    add_user_text(history, user_text)
    events.emit(TurnStarted(turn=turn, text=user_text, skill=skill, typed=typed))
    usages: list[Usage | None] = []  # one per reply, summed on every way out of the turn
    failures: Failures = Counter()
    specs = tools.specs()
    sent_with = base_chars(system, specs) if compactor is not None else 0
    try:
        for step in range(1, max_steps + 1):
            if compactor is not None:
                usages += await compactor.before_call(
                    history, turn=turn, llm=llm, events=events, base_chars=sent_with
                )
            events.emit(LLMRequested(turn=turn, step=step))
            # A tuple: no LLM implementation can change or keep a live reference to our list.
            reply = await llm.complete(system=system, messages=tuple(history), tools=specs)
            _refuse_reused_ids(history, reply.message)
            history.append(reply.message)
            usages.append(reply.usage)
            if compactor is not None:
                compactor.replied(history, reply.usage)
            events.emit(
                LLMReplied(
                    turn=turn,
                    step=step,
                    message=reply.message,
                    stop_reason=reply.stop_reason,
                    usage=reply.usage,
                )
            )
            calls = reply.message.tool_uses
            if not calls:
                events.emit(TurnFinished(turn=turn, steps=step, usage=total_usage(usages)))
                return reply.message
            if reply.stop_reason == "max_tokens":
                history.append(user(*(cut_off(call) for call in calls)))
                continue
            stop = await _answer(history, calls, tools, events, turn, failures)
            if stop is not None:
                raise RepeatedToolFailureError(stop)
        raise MaxStepsExceededError(f"no final answer after {max_steps} LLM calls")
    except asyncio.CancelledError:
        events.emit(TurnCancelled(turn=turn, usage=total_usage(usages)))
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        events.emit(TurnFailed(turn=turn, error=error, usage=total_usage(usages)))
        raise


def add_user_text(history: list[Message], text: str) -> None:
    """The user's text as the next user message, or joined to the last one when the
    history already ends with a user message. Also how agent.resume rebuilds it."""
    block = TextBlock(text=text)
    if history and history[-1].role == "user":
        history[-1] = Message(role="user", content=(*history[-1].content, block))
    else:
        history.append(user(block))


def _refuse_reused_ids(history: list[Message], reply: Message) -> None:
    """Raise HistoryError if `reply` reuses a tool_use id; `history` is left as it was."""
    used = {call.id for message in history for call in message.tool_uses}
    ids = [call.id for call in reply.tool_uses]
    reused = sorted(used.intersection(ids)) or sorted({i for i in ids if ids.count(i) > 1})
    if reused:
        raise HistoryError(f"the LLM reused tool_use id(s) {reused}; the reply was dropped")


def cut_off(call: ToolUseBlock) -> ToolResultBlock:
    """The result of a call in a reply cut off by max_tokens: it was not run."""
    return ToolResultBlock(tool_use_id=call.id, content=CUT_OFF, is_error=True)


async def _answer(
    history: list[Message],
    calls: tuple[ToolUseBlock, ...],
    tools: ToolRegistry,
    events: EventSink,
    turn: int,
    failures: Failures,
) -> str | None:
    """Run the calls in order and append one user message with every result.

    Returns why the turn must stop, when a failure came back REPEAT_LIMIT times; the
    calls after it still run, so every call of the reply has its own result.
    """
    results: list[ToolResultBlock] = []
    started = 0.0
    stop: str | None = None
    try:
        for call in calls:
            events.emit(ToolStarted(turn=turn, call=call))
            started = time.monotonic()
            ran = await tools.run(call, events=events, turn=turn)
            result, count = _count_failure(failures, call, ran)
            if count == REPEAT_LIMIT and stop is None:
                error = result.content.partition("\n")[0]
                stop = f"{call.name} failed {count} times in this turn with the same error: {error}"
            results.append(result)
            events.emit(_finished(turn, call, result, started))
    finally:
        # tools.run raises only when cancelled, so the first call without a result is the
        # one that was running (it emitted tool.started); the ones after it never started.
        unanswered = calls[len(results) :]
        results += [
            ToolResultBlock(
                tool_use_id=call.id,
                content=interrupted(tools.idempotent(call.name)) if i == 0 else NOT_STARTED,
                is_error=True,
            )
            for i, call in enumerate(unanswered)
        ]
        history.append(user(*results))
        if unanswered:
            running = results[len(calls) - len(unanswered)]
            events.emit(_finished(turn, unanswered[0], running, started))
    return stop


def _count_failure(
    failures: Failures, call: ToolUseBlock, result: ToolResultBlock
) -> tuple[ToolResultBlock, int]:
    """Count a failed result, and add the hint or the stop notice once it repeats.

    Keyed by the error, not the input: 2 and "#2" are one call, while read_file of another
    missing file fails differently. The same error means nothing it depends on changed.
    """
    if not result.is_error:
        return result, 0
    key = (call.name, result.content)
    failures[key] += 1
    count = failures[key]
    if count >= REPEAT_LIMIT:
        note = REPEATED_STOP
    elif count >= REPEAT_HINT_AT:
        note = REPEATED_HINT
    else:
        return result, count
    return result.model_copy(update={"content": f"{result.content}\n{note}"}), count


def _finished(
    turn: int, call: ToolUseBlock, result: ToolResultBlock, started: float
) -> ToolFinished:
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return ToolFinished(turn=turn, name=call.name, result=result, duration_ms=duration_ms)

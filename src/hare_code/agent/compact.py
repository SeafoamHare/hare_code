"""Compaction: make room in the history before it outgrows the model's context window.

Two tiers (docs/design/compaction.md), cheapest first:

    estimate >= budget.clear_at     clear_old_results: old, large tool results become one line
    still >= budget.compact_at      summarize the turns before cut_point, then compacted()

A summary is only worth it when it makes room: none is asked for when the turns before the
cut are under MIN_SUMMARIZED_PERCENT of each call, and one that comes out no smaller is
not used.

Most of this module is pure: the budget, the estimate, and the functions that turn one
history into the next. Each takes a history and returns a new one; none calls the LLM or
emits events. The same functions rebuild the history on resume, so it comes out as it was
when the session ran. Compactor applies them for the loop, before every LLM call, and
says what it did with an event.

    budget = Budget(context_tokens=128_000, reply_tokens=4096)
    if estimate(history, last) >= budget.clear_at:
        history, ids, saved = clear_old_results(history, KEEP_RESULTS)
    kept_from = cut_point(history, KEEP_TURNS)          # None: nothing to summarize yet
    text = transcript(history[:kept_from], max_chars=budget.transcript_chars)
    history = compacted(history, summary, kept_from)    # summary: the LLM's answer to text
"""

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from hare_code.agent.events import EventSink, HistoryCleared, HistoryCompacted
from hare_code.agent.llm import LLM, Usage
from hare_code.agent.messages import Message, TextBlock, ToolResultBlock, ToolUseBlock, user
from hare_code.agent.tools import ToolSpec

log = logging.getLogger(__name__)

# Deliberately low: English runs about 4 characters a token, Chinese 1 to 1.5. Clearing a
# little early costs little; hitting the limit fails the turn.
CHARS_PER_TOKEN = 2
CLEAR_AT_PERCENT = 60
COMPACT_AT_PERCENT = 80

KEEP_RESULTS = 6  # the newest tool results are never cleared
KEEP_RESULTS_ALONE = 2  # ... unless no earlier turn is left to summarize
CLEAR_MIN_CHARS = 500  # a result this short is not worth clearing
KEEP_TURNS = 2  # turns kept word for word when summarizing, the running one included
MAX_FAILURES = 2  # summaries failed in a row before the automatic ones stop
# What an automatic summary must take in, as a share of what every call sends. Below it
# the mark and the summary take back most of what it saves, or more: the context is
# mostly the system prompt and the tool specs, or the turns kept word for word.
MIN_SUMMARIZED_PERCENT = 10
# What clearing saves comes off the provider's count at this many characters a token: the
# fewest tokens it can have saved (English runs about 4), so the estimate stays high.
SAVED_CHARS_PER_TOKEN = 4

RESULT_TRANSCRIPT_CHARS = 2000  # of a tool result not cleared, what the summarizer sees
CALL_DESCRIPTION_CHARS = 200

CLEARED_PREFIX = "[cleared to save context: "
SUMMARY_MARK = (
    "[Summary of the earlier conversation, written by you when the context grew too long. "
    "Details not in it are gone; read files again if you need them.]"
)
OMITTED = "[Earlier parts of the conversation were left out to fit.]"
SKIPPED = "skipped: "  # history.compacted's error for a summary not worth asking for
SEPARATOR = "\n\n"  # between the messages of a transcript

SUMMARY_PROMPT = """\
Summarize the conversation below for yourself, so you can go on with the work without it.
Write in the language the user writes in.
Use these headings, and leave out one with nothing under it:

## Goal          what the user wants, in their words where possible
## Decisions     what was decided, and why
## Corrections   what the user corrected or asked you to do differently
## Files         files read, written or discussed, and what matters about each
## State         where the work is now; what was last done
## Next          what is left to do, in order

Keep names, paths, commands and numbers exact. Do not invent anything that is not below.
The task list, if there is one, is kept apart: say "see task_list" instead of copying it."""


@dataclass(frozen=True, slots=True)
class Budget:
    """The model's context window, less the room its reply needs, and the two thresholds."""

    context_tokens: int
    reply_tokens: int

    def __post_init__(self) -> None:
        if self.reply_tokens < 0 or self.context_tokens <= self.reply_tokens:
            raise ValueError(
                f"context_tokens ({self.context_tokens}) must be larger than "
                f"reply_tokens ({self.reply_tokens})"
            )

    @property
    def usable(self) -> int:
        return self.context_tokens - self.reply_tokens

    @property
    def clear_at(self) -> int:
        return self.usable * CLEAR_AT_PERCENT // 100

    @property
    def compact_at(self) -> int:
        return self.usable * COMPACT_AT_PERCENT // 100

    @property
    def transcript_chars(self) -> int:
        """At most half the usable tokens go to the summary call's transcript."""
        return self.usable // 2 * CHARS_PER_TOKEN


@dataclass(frozen=True, slots=True)
class LastCall:
    """What the provider counted for the latest LLM call (input plus output tokens), and
    how long the history was once that reply joined it. Forget it (None) whenever the
    history is replaced or cleared: it no longer describes what is there."""

    tokens: int
    length: int


def tokens(chars: int) -> int:
    """Characters to tokens, rounded up."""
    return -(-chars // CHARS_PER_TOKEN)


def message_chars(message: Message) -> int:
    """The characters of everything in `message` the model reads."""
    total = 0
    for block in message.content:
        match block:
            case TextBlock(text=text):
                total += len(text)
            case ToolUseBlock(name=name, input=args):
                total += len(name) + len(json.dumps(args, ensure_ascii=False))
            case ToolResultBlock(content=content):
                total += len(content)
    return total


def base_chars(system: str, specs: Sequence[ToolSpec]) -> int:
    """The characters sent with the history on every call: the system prompt, the tools."""
    return len(system) + sum(
        len(json.dumps(spec.model_dump(), ensure_ascii=False)) for spec in specs
    )


def estimate(history: Sequence[Message], last: LastCall | None, *, base_chars: int = 0) -> int:
    """Tokens the next call will read, about.

    After a measured call: what the provider counted, plus the messages added since, by
    their characters. Without one, the whole history by its characters, plus `base_chars`
    for what goes with it (the system prompt, the tool specs), which a measured call
    already includes.
    """
    if last is None or last.length > len(history):
        return tokens(base_chars + sum(message_chars(m) for m in history))
    return last.tokens + tokens(sum(message_chars(m) for m in history[last.length :]))


# ---- tier 1: clearing old tool results


def describe_call(call: ToolUseBlock | None) -> str:
    """`read_file path=src/app.py limit=40`: the name and its arguments, cut to one line."""
    if call is None:
        return "a tool call"
    args = " ".join(
        f"{key}={value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
        for key, value in call.input.items()
    )
    text = f"{call.name} {args}".rstrip()
    lines = text.splitlines()
    first = lines[0] if lines else ""
    if len(first) > CALL_DESCRIPTION_CHARS or len(lines) > 1:
        return f"{first[:CALL_DESCRIPTION_CHARS]}..."
    return first


def cleared_note(call: ToolUseBlock | None, chars: int) -> str:
    """What a cleared result reads: which call, how long it was, how to get it back."""
    return (
        f"{CLEARED_PREFIX}{describe_call(call)} returned {chars} characters. "
        "Call it again if you need it.]"
    )


def is_cleared(result: ToolResultBlock) -> bool:
    return result.content.startswith(CLEARED_PREFIX)


def results_to_clear(history: Sequence[Message], keep: int) -> tuple[str, ...]:
    """The tool_use ids of the results to clear, oldest first: all but the newest `keep`,
    and only those longer than CLEAR_MIN_CHARS and not cleared already.

    Results in the last message are never cleared, however few are kept: they answer the
    latest reply, and the model has not seen them yet.
    """
    if keep < 0:
        raise ValueError("keep must not be negative")
    results = [result for message in history for result in message.tool_results]
    unseen = {r.tool_use_id for r in history[-1].tool_results} if history else set()
    older = results[: max(len(results) - keep, 0)]
    return tuple(
        result.tool_use_id
        for result in older
        if len(result.content) > CLEAR_MIN_CHARS
        and not is_cleared(result)
        and result.tool_use_id not in unseen
    )


def clear_results(history: Sequence[Message], ids: Sequence[str]) -> tuple[list[Message], int]:
    """`history` with the results of `ids` replaced by cleared_note, and the characters
    that saved. is_error and the tool_use side are left as they were. A result already
    cleared, or an id not in the history, is passed over.

    Resume calls this with the ids history.cleared recorded, so only the ids need to be
    kept in the session file."""
    wanted = set(ids)
    calls = {call.id: call for message in history for call in message.tool_uses}
    saved = 0
    out: list[Message] = []
    for message in history:
        if not any(r.tool_use_id in wanted and not is_cleared(r) for r in message.tool_results):
            out.append(message)
            continue
        blocks = []
        for block in message.content:
            if (
                isinstance(block, ToolResultBlock)
                and block.tool_use_id in wanted
                and not is_cleared(block)
            ):
                note = cleared_note(calls.get(block.tool_use_id), len(block.content))
                saved += len(block.content) - len(note)
                block = block.model_copy(update={"content": note})
            blocks.append(block)
        out.append(Message(role=message.role, content=tuple(blocks)))
    return out, saved


def clear_old_results(
    history: Sequence[Message], keep: int
) -> tuple[list[Message], tuple[str, ...], int]:
    """Tier 1: the new history, the ids cleared (oldest first), and the characters saved."""
    ids = results_to_clear(history, keep)
    if not ids:
        return list(history), (), 0
    cleared, saved = clear_results(history, ids)
    return cleared, ids, saved


# ---- tier 2: summarizing old turns


def turn_starts(history: Sequence[Message]) -> list[int]:
    """Indexes of the messages a turn starts in: user messages holding text. Every turn
    adds its text to a user message, and tool results are never text."""
    return [
        index
        for index, message in enumerate(history)
        if message.role == "user" and any(isinstance(b, TextBlock) for b in message.content)
    ]


def cut_point(history: Sequence[Message], keep_turns: int) -> int | None:
    """Where the kept part starts: the start of the `keep_turns`-th turn from the end.
    None when no finished turn lies before it, so there is nothing to summarize."""
    if keep_turns < 1:
        raise ValueError("keep_turns must be at least 1: the running turn is always kept")
    starts = turn_starts(history)
    if len(starts) <= keep_turns:
        return None
    return starts[-keep_turns]


def compacted(history: Sequence[Message], summary: str, kept_from: int) -> list[Message]:
    """The history once the messages before `kept_from` are replaced by `summary`.

    The summary joins the first kept message, a user message, since two user messages
    may not follow each other. Any tool results in that message answer a call in the
    summarized part, so they go: their tool_use is gone, and what they said is in the
    summary. Resume calls this too, with what history.compacted recorded.
    """
    if kept_from not in turn_starts(history) or kept_from == 0:
        raise ValueError(f"kept_from ({kept_from}) is not the start of a turn after the first")
    first, *rest = history[kept_from:]
    texts = tuple(block for block in first.content if isinstance(block, TextBlock))
    return [user(TextBlock(text=f"{SUMMARY_MARK}\n\n{summary}"), *texts), *rest]


def is_summary(block: TextBlock) -> bool:
    return block.text.startswith(SUMMARY_MARK)


def _cut_result(content: str) -> str:
    if len(content) <= RESULT_TRANSCRIPT_CHARS:
        return content
    left = len(content) - RESULT_TRANSCRIPT_CHARS
    return f"{content[:RESULT_TRANSCRIPT_CHARS]}\n[... {left} more characters]"


def transcript(messages: Sequence[Message], *, max_chars: int, focus: str | None = None) -> str:
    """The part to summarize, as text for the summary call.

    A summary from an earlier compaction stays first, so summaries build on each other.
    Tool results not cleared already are cut to RESULT_TRANSCRIPT_CHARS. When it is still
    longer than `max_chars`, the oldest messages go first, and OMITTED says so: what
    happened lately matters more. `focus`, what the user asked to keep, comes last.
    """
    calls = {call.id: call for message in messages for call in message.tool_uses}
    pinned: list[str] = []
    entries: list[str] = []
    for message in messages:
        lines: list[str] = []
        for block in message.content:
            match block:
                case TextBlock() if is_summary(block):
                    summary = block.text.removeprefix(SUMMARY_MARK).strip()
                    pinned.append(f"Summary so far:\n{summary}")
                case TextBlock(text=text):
                    who = "User" if message.role == "user" else "Assistant"
                    lines.append(f"{who}: {text}")
                case ToolUseBlock():
                    lines.append(f"Assistant called: {describe_call(block)}")
                case ToolResultBlock(content=content, is_error=is_error):
                    kind = "Tool error" if is_error else "Tool result"
                    name = describe_call(calls.get(block.tool_use_id))
                    lines.append(f"{kind} ({name}):\n{_cut_result(content)}")
        if lines:
            entries.append("\n".join(lines))

    tail = [f"Keep in particular: {focus}"] if focus else []

    def parts(start: int) -> list[str]:
        return [*pinned, *([OMITTED] if start else []), *entries[start:], *tail]

    # Lengths of entries[start:], so dropping one more costs no new join.
    after = [0] * (len(entries) + 1)
    for index in range(len(entries) - 1, -1, -1):
        after[index] = after[index + 1] + len(entries[index])

    def size(start: int) -> int:
        fixed = [*pinned, *([OMITTED] if start else []), *tail]
        count = len(fixed) + len(entries) - start
        return sum(map(len, fixed)) + after[start] + len(SEPARATOR) * max(count - 1, 0)

    start = 0
    while start < len(entries) and size(start) > max_chars:
        start += 1
    return SEPARATOR.join(parts(start))


def summarized_share(
    history: Sequence[Message], kept_from: int, *, base_chars: int
) -> tuple[int, int]:
    """Of what every call sends, by characters: the percent before `kept_from`, which a
    summary would replace, and the percent that is the system prompt and the tool specs."""
    part = sum(message_chars(m) for m in history[:kept_from])
    whole = base_chars + sum(message_chars(m) for m in history)
    if whole == 0:
        return 0, 0
    return part * 100 // whole, base_chars * 100 // whole


# ---- applying it in the loop


CANCELLED = "cancelled"  # history.compacted's error for a compaction the user stopped


class CompactionError(RuntimeError):
    """A compaction the user asked for cannot start; the message says why."""


class Compactor:
    """One session's compaction: its budget, what the latest LLM call measured, and how
    many summaries in a row have failed.

    The loop awaits before_call ahead of every LLM call, and calls replied with every
    reply that joins the history.
    """

    def __init__(self, budget: Budget) -> None:
        self.budget = budget
        self._last: LastCall | None = None
        self._failures = 0
        self._said_skipped = False  # a skipped summary is said once a session, not every call

    def replied(self, history: Sequence[Message], usage: Usage | None) -> None:
        """The reply is the last message of `history`; usage is what the call cost."""
        self._last = (
            None
            if usage is None
            else LastCall(tokens=usage.input_tokens + usage.output_tokens, length=len(history))
        )

    async def before_call(
        self,
        history: list[Message],
        *,
        turn: int,
        llm: LLM,
        events: EventSink,
        base_chars: int = 0,
    ) -> list[Usage]:
        """Make room in `history`, in place, when the next call needs it; emit what was done.

        Clears old tool results at budget.clear_at; still at budget.compact_at, summarizes
        the turns before the last KEEP_TURNS with `llm`. With no earlier turn to summarize,
        clears harder instead. After MAX_FAILURES failed summaries in a row it stops trying,
        and after one that came out no smaller. With too little before the cut to be worth
        a summary, asks for none, and says so the first time.

        base_chars: the system prompt and the tool specs (base_chars()), for an estimate
        made before any call has been measured. Returns what the summary call cost, when
        one was made and the LLM counted it, for the turn's total.
        """
        size = estimate(history, self._last, base_chars=base_chars)
        if size < self.budget.clear_at:
            return []
        size = self._clear(
            history, KEEP_RESULTS, turn=turn, events=events, size=size, base_chars=base_chars
        )
        if size < self.budget.compact_at:
            return []
        kept_from = cut_point(history, KEEP_TURNS) or cut_point(history, 1)
        if kept_from is None:
            size = self._clear(
                history,
                KEEP_RESULTS_ALONE,
                turn=turn,
                events=events,
                size=size,
                base_chars=base_chars,
            )
            if size >= self.budget.compact_at:
                log.warning(
                    "this turn alone nearly fills the context; nothing earlier to summarize",
                    extra={"turn": turn, "estimate": size, "compact_at": self.budget.compact_at},
                )
            return []
        if self._failures >= MAX_FAILURES:
            return []
        share, base_share = summarized_share(history, kept_from, base_chars=base_chars)
        if share < MIN_SUMMARIZED_PERCENT:
            self._skip(
                history,
                kept_from,
                turn=turn,
                events=events,
                size=size,
                base_chars=base_chars,
                shares=(share, base_share),
            )
            return []
        return await self._summarize(
            history, kept_from, turn=turn, llm=llm, events=events, size=size, base_chars=base_chars
        )

    def _skip(
        self,
        history: Sequence[Message],
        kept_from: int,
        *,
        turn: int,
        events: EventSink,
        size: int,
        base_chars: int,
        shares: tuple[int, int],
    ) -> None:
        """No summary: too little before kept_from. Says so the first time, with what does
        fill the context, since nothing else will make room for the calls to come."""
        share, base_share = shares
        log.info(
            "too little to summarize",
            extra={"turn": turn, "estimate": size, "share": share, "base_share": base_share},
        )
        if self._said_skipped:
            return
        self._said_skipped = True
        reason = (
            f"the earlier turns are {f'{share}%' if share else 'under 1%'} of each call, "
            "too little to summarize; "
            f"the system prompt and tool specs are {base_share}%"
        )
        if tokens(base_chars) >= self.budget.compact_at:  # alone past it: nothing will help
            reason += f": is the context ({self.budget.context_tokens} tokens) the model's?"
        events.emit(
            HistoryCompacted(
                turn=turn,
                summary=None,
                error=f"{SKIPPED}{reason}",
                kept_from=kept_from,
                turns_summarized=sum(1 for start in turn_starts(history) if start < kept_from),
                tokens_before=size,
            )
        )

    def turns_to_summarize(self, history: Sequence[Message]) -> int:
        """How many turns compact would summarize: all but the last. Raises CompactionError
        when that is none."""
        kept_from = cut_point(history, 1)
        if kept_from is None:
            raise CompactionError("nothing to compact yet: the last turn is always kept")
        return sum(1 for start in turn_starts(history) if start < kept_from)

    async def compact(
        self,
        history: list[Message],
        *,
        llm: LLM,
        events: EventSink,
        base_chars: int = 0,
        focus: str | None = None,
    ) -> None:
        """What the user asked for (session.compact, /compact), between turns: whatever the
        estimate, clear old tool results, then summarize every turn but the last, keeping in
        particular `focus`. Its events carry no turn. Raises CompactionError when there is
        nothing to summarize; a summary that fails is a history.compacted with an error, as
        in a turn. A success lets automatic summaries run again after failures.
        """
        self.turns_to_summarize(history)
        kept_from = cut_point(history, 1)
        assert kept_from is not None  # turns_to_summarize said so
        size = estimate(history, self._last, base_chars=base_chars)
        size = self._clear(
            history, KEEP_RESULTS, turn=None, events=events, size=size, base_chars=base_chars
        )
        await self._summarize(
            history,
            kept_from,
            turn=None,
            llm=llm,
            events=events,
            size=size,
            base_chars=base_chars,
            focus=focus,
        )

    def _clear(
        self,
        history: list[Message],
        keep: int,
        *,
        turn: int | None,
        events: EventSink,
        size: int,
        base_chars: int,
    ) -> int:
        """Clear all but the newest `keep` results; the estimate once that is done."""
        last = self._last
        counted = last.length if last is not None and last.length <= len(history) else 0
        before = sum(message_chars(m) for m in history[:counted])
        cleared, ids, saved = clear_old_results(history, keep)
        if not ids:
            return size
        history[:] = cleared
        if last is not None:
            # The provider counted results that are gone. Take off what they cost, at its
            # least, so the estimate stays on the high side; what came after the call is
            # estimated from what is there now anyway.
            gone = before - sum(message_chars(m) for m in history[:counted])
            self._last = LastCall(
                tokens=max(last.tokens - gone // SAVED_CHARS_PER_TOKEN, 0), length=last.length
            )
        log.info(
            "cleared old tool results",
            extra={"turn": turn, "results": len(ids), "chars_saved": saved, "estimate": size},
        )
        events.emit(HistoryCleared(turn=turn, call_ids=ids, chars_saved=saved))
        return estimate(history, self._last, base_chars=base_chars)

    async def _summarize(
        self,
        history: list[Message],
        kept_from: int,
        *,
        turn: int | None,
        llm: LLM,
        events: EventSink,
        size: int,
        base_chars: int,
        focus: str | None = None,
    ) -> list[Usage]:
        """Summarize the turns before `kept_from` and put the summary in; turn None: asked
        for by the user (compact), between turns."""
        text = transcript(history[:kept_from], max_chars=self.budget.transcript_chars, focus=focus)
        summarized = sum(1 for start in turn_starts(history) if start < kept_from)
        summary: str | None = None
        error: str | None = None
        usage: Usage | None = None
        try:
            reply = await llm.complete(system=SUMMARY_PROMPT, messages=(user(text),), tools=())
        except asyncio.CancelledError:
            if turn is None:  # in a turn, turn.cancelled says so; here nothing else would
                events.emit(
                    HistoryCompacted(
                        turn=None,
                        summary=None,
                        error=CANCELLED,
                        kept_from=kept_from,
                        turns_summarized=summarized,
                        tokens_before=size,
                        focus=focus,
                    )
                )
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        else:
            usage = reply.usage
            summary = reply.message.text.strip() or None
            if summary is None:
                error = "the LLM wrote no summary"
        candidate: list[Message] = []
        after = 0
        stop = False  # no more automatic summaries: the next would come out no smaller
        if summary is not None:
            candidate = compacted(history, summary, kept_from)
            # Both by their characters: `size` may be the provider's count, and that would
            # set a count against an estimate.
            before = estimate(history, None, base_chars=base_chars)
            after = estimate(candidate, None, base_chars=base_chars)
            if after >= before:
                # The mark and the summary take more room than the turns they replace.
                error = f"the summary came out no smaller (~{before} -> ~{after} tokens)"
                summary = None
                if turn is not None:  # one that the user asks for stays theirs to try
                    error += "; no more automatic summaries"
                    stop = True
        if summary is None:
            self._failures = MAX_FAILURES if stop else self._failures + 1
            log.warning(
                "compaction failed",
                extra={"turn": turn, "error": error, "failures": self._failures},
            )
            events.emit(
                HistoryCompacted(
                    turn=turn,
                    summary=None,
                    error=error,
                    kept_from=kept_from,
                    turns_summarized=summarized,
                    tokens_before=size,
                    usage=usage,
                    focus=focus,
                )
            )
        else:
            history[:] = candidate
            self._failures = 0
            self._last = None  # what it counted is gone
            log.info(
                "compacted the history",
                extra={"turn": turn, "turns": summarized, "before": size, "after": after},
            )
            events.emit(
                HistoryCompacted(
                    turn=turn,
                    summary=summary,
                    kept_from=kept_from,
                    turns_summarized=summarized,
                    tokens_before=size,
                    tokens_after=after,
                    usage=usage,
                    focus=focus,
                )
            )
        return [] if usage is None else [usage]

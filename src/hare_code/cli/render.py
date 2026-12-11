"""TerminalRenderer: wire events (hare_code.protocol.events) as plain lines of text.

It reads the events a client of hare-core receives, so the same renderer serves a chat
through hare-core, `hare chat --local` and the replay of a session file; the last two
pass agent events through core.wire.wire_event first. It prints nothing that changes
between a live run and its replay (no clock), and nothing for hare-core's overview events
(session.created and the like).

    > How many lines in README?
    I'll read it.
      -> read_file path=README.md
      ok read_file  12ms
    README has 3 lines.

    > Read missing.md
      -> read_file path=missing.md
      error read_file  0ms  file not found: missing.md

A reply from an LLM that counts tokens adds a line with what it cost (TokenUsage), before
the tool calls it asked for:

    > How many lines in README?
      tokens  in 296  out 48 (reasoning 27)  cache read 0  cache write n/a
      -> read_file path=README.md
      ok read_file  1ms
    README.md has 134 lines.
      tokens  in 2485  out 92 (reasoning 40)  cache read 0  cache write n/a
      turn total  in 2781  out 140 (reasoning 67)  cache read 0  cache write n/a

Every turn ends with its total, even one that failed or was cancelled (only the calls
that replied are in it). n/a: the provider did not report that number.

llm.requested prints nothing: a line per step would bury the answer. A TUI that can redraw
uses it for a "thinking" indicator instead.
"""

from typing import TextIO

from hare_code.protocol.events import (
    Event,
    LLMRepliedEvent,
    TokenUsage,
    ToolCall,
    ToolFinishedEvent,
    ToolStartedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

MAX_SUMMARY_CHARS = 100


class TerminalRenderer:
    """Prints each wire event to `out`."""

    def __init__(self, out: TextIO, *, show_user_text: bool = True) -> None:
        """show_user_text=False for an interactive chat, where the user's line is already
        on screen after the prompt."""
        self._out = out
        self._show_user_text = show_user_text

    def __call__(self, event: Event) -> None:
        match event:
            case TurnStartedEvent(text=text):
                if self._show_user_text:
                    self._line(f"> {text}")
                    self._note_if_cut(event)
            case LLMRepliedEvent(text=text, tool_uses=calls, stop_reason=stop_reason, usage=usage):
                if text:
                    self._line(text)
                self._note_if_cut(event)
                if stop_reason == "max_tokens":
                    self._line(f"! {_cut_off_note(has_calls=bool(calls))}")
                if usage is not None:
                    self._line(f"  {describe_usage(usage)}")
            case ToolStartedEvent(call=call):
                self._line(f"  -> {_describe(call)}")
            case ToolFinishedEvent(name=name, is_error=is_error, preview=preview, duration_ms=ms):
                if is_error:
                    # The first line of the preview is the first line of the whole result.
                    self._line(f"  error {name}  {ms}ms  {_shorten(preview)}")
                else:
                    self._line(f"  ok {name}  {ms}ms")
            case TurnFinishedEvent(usage=usage):
                self._end_turn(usage)
            case TurnFailedEvent(error=error, usage=usage):
                self._line(f"! turn failed: {error}")
                self._note_if_cut(event)
                self._end_turn(usage)
            case TurnCancelledEvent(usage=usage):
                self._line("! cancelled")
                self._end_turn(usage)
            case _:
                pass  # llm.requested, and hare-core's overview events

    def _end_turn(self, usage: TokenUsage | None) -> None:
        if usage is not None:
            self._line(f"  {describe_usage(usage, label='turn total')}")
        self._line("")

    def _note_if_cut(self, event: TurnStartedEvent | LLMRepliedEvent | TurnFailedEvent) -> None:
        if event.truncated:
            self._line("! shown in part: too long to send whole")

    def _line(self, text: str) -> None:
        print(text, file=self._out, flush=True)


def describe_usage(usage: TokenUsage, label: str = "tokens") -> str:
    """`tokens  in 296  out 48 (reasoning 27)  cache read 0  cache write n/a`"""
    out = f"out {usage.output_tokens}"
    if usage.reasoning_tokens is not None:
        out += f" (reasoning {usage.reasoning_tokens})"
    return (
        f"{label}  in {usage.input_tokens}  {out}"
        f"  cache read {_count(usage.cache_read_tokens)}"
        f"  cache write {_count(usage.cache_write_tokens)}"
    )


def _cut_off_note(*, has_calls: bool) -> str:
    """What a reply cut off by max_tokens means for this turn (see agent.loop)."""
    if has_calls:
        return "reply cut off at max_tokens; its tool calls were not run"
    return "reply cut off at max_tokens; the answer above is incomplete"


def _count(value: int | None) -> str:
    return "n/a" if value is None else str(value)


def _describe(call: ToolCall) -> str:
    """`read_file path=README.md limit=3`: the name and its arguments, cut to one line."""
    args = " ".join(f"{key}={value}" for key, value in call.input.items())
    return _shorten(f"{call.name} {args}".rstrip())


def _shorten(text: str) -> str:
    """The first line, at most MAX_SUMMARY_CHARS; "..." marks anything left out."""
    lines = text.splitlines()
    first = lines[0] if lines else ""
    if len(first) > MAX_SUMMARY_CHARS or len(lines) > 1:
        return f"{first[:MAX_SUMMARY_CHARS]}..."
    return first

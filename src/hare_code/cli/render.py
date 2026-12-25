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

A command that needs approval shows whole, with what it is for and any warning, and then
how it was answered (by whom: a connection, the terminal, a timeout, the session's mode):

      -> bash command=npm run dev & description=Start the dev server
      ? bash wants to: Start the dev server
        $ npm run dev &
        ! this command may leave processes running after it ends
      denied (c2): the user denied it: not now
      error bash  0ms  bash was not run: the user denied it: not now

What a command printed is shown too, since the person approved it and should see what it
did, not only what the model says it did. The status line comes first, then up to
MAX_OUTPUT_LINES lines of the output, each cut to MAX_OUTPUT_LINE_CHARS:

      -> bash command=pytest -q description=Run the tests
      ...
      error bash  840ms  exit code 1
        F.
        FAILED tests/test_a.py::test_x - assert 1 == 2
        ... first 20 lines shown, of 12034 characters

Only what tool.finished carries can be shown: its preview, the first PREVIEW_MAX_CHARS
characters. The rest is in the history the model reads and the session file. Other tools'
results (a whole file for read_file) stay hidden; an error shows its first line.

A subagent's work shows under the agent call that started it, every line labelled with
its path and role and indented by its depth, since a background subagent's lines come
between its parent's (docs/design/subagents.md 7.4). Its own replies, tokens and turn
are not shown: what it says on the way is its own. How it ended shows once, with its
answer, from subagent.finished:

      -> agent reviewer: Review the change to loop.py
        [1 reviewer] -> read_file path=src/loop.py
        [1 reviewer] ok read_file  2ms
        [1 reviewer] done in 2 steps
        [1 reviewer]   No findings.
        [1 reviewer]   subagent total  in 900  out 90  cache read 0  cache write n/a
      ok agent  4210ms

A turn that ends with subagents still at work in the background says so, before its
total; their lines come later, between other turns' or after them:

      -> agent reviewer (in the background): Review the change to loop.py
      ok agent  3ms
    Started the review.
      ... still running in the background: [1 reviewer]

llm.requested prints nothing: a line per step would bury the answer. A TUI that can redraw
uses it for a "thinking" indicator instead.

Nearly all of what is printed comes from the model, a tool or a file, so every line goes
through visible() first: a control character in it is written out (\\x1b), not sent to the
terminal. Otherwise `\\x1b[2K\\x1b[1G` in a command would erase what came before it on the
line, and the person would approve a command they did not see whole.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TextIO

from hare_code.protocol.common import Decision
from hare_code.protocol.events import (
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    CallKey,
    Event,
    HistoryClearedEvent,
    HistoryCompactedEvent,
    LLMRepliedEvent,
    McpLoadedEvent,
    McpServerInfo,
    MemoryFile,
    MemoryLoadedEvent,
    SandboxChangedEvent,
    SessionResumedEvent,
    SkillsLoadedEvent,
    SubagentFinishedEvent,
    SubagentStartedEvent,
    TokenUsage,
    ToolCall,
    ToolFinishedEvent,
    ToolStartedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    call_key,
)

MAX_SUMMARY_CHARS = 100
MAX_OUTPUT_LINES = 20
MAX_OUTPUT_LINE_CHARS = 200
OUTPUT_SHOWN = frozenset({"bash"})  # tools whose result is shown, not only summed up

# A subagent's events that are not shown: its replies are its own, and how its turn ended
# shows once, from its subagent.finished.
_SUBAGENT_CHATTER = (
    TurnStartedEvent,
    LLMRepliedEvent,
    TurnFinishedEvent,
    TurnFailedEvent,
    TurnCancelledEvent,
)

# Every C0 control character but newline and tab, DEL, and the C1 controls (\x9b is CSI
# on some terminals), as \x1b and the like.
_VISIBLE = {
    code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if chr(code) not in "\n\t"
}


def visible(text: str) -> str:
    """`text` with the characters that would drive the terminal written out instead.

    What it returns is printable, so making it visible again changes nothing.
    """
    return text.translate(_VISIBLE)


class TerminalRenderer:
    """Prints each wire event to `out`."""

    def __init__(self, out: TextIO, *, show_user_text: bool = True) -> None:
        """show_user_text=False for an interactive chat, where the user's line is already
        on screen after the prompt."""
        self._out = out
        self._show_user_text = show_user_text
        self._asking: dict[CallKey, str] = {}  # (agent, call_id) -> tool, from approval.requested
        self._roles: dict[str, str] = {}  # subagent path -> role, from subagent.started
        self._running: list[str] = []  # the session's own subagents not finished yet
        self._prefix = ""  # while a subagent's lines are printed: its indent and label

    def __call__(self, event: Event) -> None:
        match event:
            case SubagentStartedEvent():
                self.remember(event)  # its parent's agent call is on screen already
                return
            case SubagentFinishedEvent(id=path):
                self.remember(event)
                with self._as(path):
                    self._finished(event)
                return
            case _:
                pass
        agent: str | None = getattr(event, "agent", None)  # turn events have one
        if agent is None:
            self._show(event)
        elif not isinstance(event, _SUBAGENT_CHATTER):
            with self._as(agent):
                self._show(event)

    def _show(self, event: Event) -> None:
        match event:
            case TurnStartedEvent(text=text, skill=asked):
                if self._show_user_text:
                    self._line(f"> /{asked} {text}".rstrip() if asked else f"> {text}")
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
            case ApprovalRequestedEvent():
                self._asking[call_key(event)] = event.tool
                self._line(f"  ? {event.tool} wants to: {event.description}")
                for n, line in enumerate(event.command.splitlines() or [""]):
                    if event.tool == "bash":
                        self._line(f"    {'$' if n == 0 else ' '} {line}")
                    else:
                        self._line(f"    {line}")
                # Whole, never shortened: what is approved must be seen (files.md 5.3).
                for line in (event.diff or "").splitlines():
                    self._line(f"    {line}")
                self._note_if_cut(event)
                for warning in event.warnings:
                    self._line(f"    ! {warning}")
            case ApprovalResolvedEvent(decision=decision, by=by, reason=reason):
                tool = self._asking.pop(call_key(event), "bash")
                self._line(f"  {describe_approval(decision, by, reason, tool)}")
            case ToolFinishedEvent(name=name) if name in OUTPUT_SHOWN:
                self._output(event)
            case ToolFinishedEvent(name=name, is_error=is_error, preview=preview, duration_ms=ms):
                if is_error:
                    # The first line of the preview is the first line of the whole result.
                    self._line(f"  error {name}  {ms}ms  {_shorten(preview)}")
                else:
                    self._line(f"  ok {name}  {ms}ms")
            case HistoryClearedEvent(results=results, chars_saved=saved):
                noun = "result" if results == 1 else "results"
                self._line(
                    f"── cleared {results} old tool {noun} ({saved} characters) to save context ──"
                )
            case HistoryCompactedEvent(error=None, turns_summarized=turns):
                before, after = event.tokens_before, event.tokens_after or 0
                noun = "turn" if turns == 1 else "turns"
                self._line(
                    f"── compacted: {turns} earlier {noun} summarized, "
                    f"{_tokens(before)} -> {_tokens(after)} tokens ──"
                )
                if event.usage is not None:
                    self._line(f"  {describe_usage(event.usage, label='summary')}")
            case HistoryCompactedEvent(error="cancelled"):  # compact.CANCELLED, between turns
                self._line("── compaction cancelled; the history is as it was ──")
            case HistoryCompactedEvent(error=str(error)) if error.startswith("skipped: "):
                # compact.SKIPPED: said whole, once a session; it says what fills the context.
                self._line(f"── not compacted: {error.removeprefix('skipped: ')} ──")
            case HistoryCompactedEvent(error=str(error)):
                self._line(f"── compaction failed: {_shorten(error)}; going on without it ──")
                self._note_if_cut(event)
            case TurnFinishedEvent(usage=usage):
                self._end_turn(usage)
            case TurnFailedEvent(error=error, usage=usage):
                self._line(f"! turn failed: {error}")
                self._note_if_cut(event)
                self._end_turn(usage)
            case TurnCancelledEvent(usage=usage):
                self._line("! cancelled")
                self._end_turn(usage)
            case SessionResumedEvent():
                self._line("── resumed ──")
            case MemoryLoadedEvent(sources=sources):
                read = [_memory_name(s) + (" (cut)" if s.truncated else "") for s in sources]
                if names := [n for n, s in zip(read, sources, strict=True) if s.error is None]:
                    self._line(f"memory: {', '.join(names)}")
                for source in sources:
                    if source.error is not None:
                        self._line(f"! memory: {_memory_name(source)} not read: {source.error}")
            case SkillsLoadedEvent(sources=sources):
                usable = [s for s in sources if s.status == "listed"]
                if names := [
                    s.name + (" (project)" if s.layer == "project" else "") for s in usable
                ]:
                    self._line(f"skills: {', '.join(names)}")
                for skill in sources:
                    if skill.status == "error":
                        self._line(f"! skills: {skill.name} not loaded: {skill.error}")
            case McpLoadedEvent(servers=servers):
                if ready := [s for s in servers if s.status == "ready"]:
                    self._line(f"mcp: {', '.join(_mcp_server(s) for s in ready)}")
                for server in servers:
                    if server.status == "error":
                        why = _without_server(server.name, server.error or "")
                        self._line(f"! mcp: {server.name} not started: {why}")
            case SandboxChangedEvent(state="starting"):
                self._line("── starting a sandbox ──")
            case SandboxChangedEvent(state="stopped", detail=why):
                self._line(f"── sandbox stopped: {_shorten(why or 'no reason given')} ──")
            case SandboxChangedEvent(state="failed", detail=why):
                self._line(f"! sandbox: {_shorten(why or 'it could not be started')}")
            case _:
                pass  # session.started, llm.requested, and hare-core's overview events

    def remember(self, event: Event) -> None:
        """Take in an event without printing it: one already shown, replayed again.

        What a later event needs from it is kept: the tool an approval.requested is for.
        """
        match event:
            case ApprovalRequestedEvent(tool=tool):
                self._asking[call_key(event)] = tool
            case ApprovalResolvedEvent():
                self._asking.pop(call_key(event), None)
            case SubagentStartedEvent(id=path, role=role, agent=None):
                self._roles[path] = role
                self._running.append(path)
            case SubagentStartedEvent(id=path, role=role):
                self._roles[path] = role
            case SubagentFinishedEvent(id=path) if path in self._running:
                self._running.remove(path)
            case _:
                pass

    def label(self, path: str) -> str:
        """`[1.2 reviewer]`: how subagent `path`'s lines are marked; `[1.2]` before its
        subagent.started was seen."""
        role = self._roles.get(path)
        return f"[{path} {role}]" if role is not None else f"[{path}]"

    @contextmanager
    def _as(self, path: str) -> Iterator[None]:
        """Print the lines inside as subagent `path`'s: indented by its depth, labelled."""
        depth = path.count(".") + 1
        self._prefix = "  " * (depth + 1) + self.label(path) + " "
        try:
            yield
        finally:
            self._prefix = ""

    def _finished(self, event: SubagentFinishedEvent) -> None:
        """How a subagent ended, with its answer, and what it cost."""
        steps = f"{event.steps} step" + ("" if event.steps == 1 else "s")
        match event.outcome:
            case "finished":
                self._line(f"  done in {steps}")
                result = (event.result or "").splitlines()
                for line in result[:MAX_OUTPUT_LINES]:
                    self._line(f"    {_cut(line, MAX_OUTPUT_LINE_CHARS)}")
                if len(result) > MAX_OUTPUT_LINES:
                    self._line(f"    ... first {MAX_OUTPUT_LINES} lines shown")
            case "failed":
                self._line(f"  failed after {steps}: {event.error}")
            case "cancelled":
                self._line(f"  cancelled after {steps}")
            case "lost":
                self._line(f"  lost: {event.error}")
        self._note_if_cut(event)
        if event.usage is not None:
            self._line(f"    {describe_usage(event.usage, label='subagent total')}")

    def _output(self, event: ToolFinishedEvent) -> None:
        """The status line (bash's first line), then the output under it."""
        status, *body = event.preview.splitlines() or [""]
        outcome = "error" if event.is_error else "ok"
        self._line(f"  {outcome} {event.name}  {event.duration_ms}ms  {status}")
        shown = body[:MAX_OUTPUT_LINES]
        for line in shown:
            self._line(f"    {_cut(line, MAX_OUTPUT_LINE_CHARS)}")
        line_cut = any(len(line) > MAX_OUTPUT_LINE_CHARS for line in shown)
        if event.truncated or len(body) > len(shown) or line_cut:
            self._line(
                f"    ... first {len(shown)} lines shown, of {event.content_chars} characters"
            )

    def _end_turn(self, usage: TokenUsage | None) -> None:
        if self._running:
            labels = ", ".join(self.label(path) for path in self._running)
            self._line(f"  ... still running in the background: {labels}")
        if usage is not None:
            self._line(f"  {describe_usage(usage, label='turn total')}")
        self._line("")

    def _note_if_cut(
        self,
        event: TurnStartedEvent
        | LLMRepliedEvent
        | TurnFailedEvent
        | ApprovalRequestedEvent
        | HistoryCompactedEvent
        | SubagentFinishedEvent,
    ) -> None:
        if event.truncated:
            self._line("! shown in part: too long to send whole")

    def _line(self, text: str) -> None:
        if self._prefix:
            text = self._prefix + text.removeprefix("  ")
        print(visible(text), file=self._out, flush=True)


def _mcp_server(server: McpServerInfo) -> str:
    count = len(server.tools)
    return f"{server.name} ({count} tool{'' if count == 1 else 's'})"


def _without_server(name: str, error: str) -> str:
    """The hub's "MCP server github: command not found: x", without what the line says."""
    for prefix in (f"MCP server {name}: ", f"MCP server {name} "):
        if error.startswith(prefix):
            return error.removeprefix(prefix)
    return error


def _memory_name(source: MemoryFile) -> str:
    """`~/.hare/HARE.md`, `HARE.md` (the workspace's), `project/MEMORY.md`."""
    if source.kind == "memory":
        return f"{source.layer}/MEMORY.md"
    return "HARE.md" if source.layer == "project" else source.path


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


def describe_approval(decision: Decision, by: str, reason: str | None, tool: str = "bash") -> str:
    """`approved (c2)`, `approved for this session (terminal)`, `denied (timeout): ...`,
    `approved (--write allow)`, `approved (rule bash(git status))`."""
    if decision == "deny":
        return f"denied ({by}): {reason}" if reason else f"denied ({by})"
    if by == "rule":
        return f"approved (rule {reason})" if reason else "approved (rule)"
    if by == "mode":
        return f"approved ({mode_flag(tool)} allow)"
    if by == "session":
        return "approved (allowed earlier in this session)"
    if decision == "allow_session":
        return f"approved for this session ({by})"
    return f"approved ({by})"


def mode_flag(tool: str) -> str:
    """The flag that sets how `tool` is approved: --bash, --write (files.md 5.1)."""
    return "--write" if tool in ("write_file", "edit_file") else "--bash"


def _cut_off_note(*, has_calls: bool) -> str:
    """What a reply cut off by max_tokens means for this turn (see agent.loop)."""
    if has_calls:
        return "reply cut off at max_tokens; its tool calls were not run"
    return "reply cut off at max_tokens; the answer above is incomplete"


def _tokens(count: int) -> str:
    """An estimate: `~96k`, or `~800` under a thousand."""
    return f"~{round(count / 1000)}k" if count >= 1000 else f"~{count}"


def _count(value: int | None) -> str:
    return "n/a" if value is None else str(value)


def _describe(call: ToolCall) -> str:
    """`read_file path=README.md limit=3`: the name and its arguments, cut to one line.
    An agent call says the role and what it is for: `agent reviewer: Review the diff`."""
    role, what = call.input.get("role"), call.input.get("description")
    if call.name == "agent" and isinstance(role, str) and isinstance(what, str):
        where = " (in the background)" if call.input.get("background") is True else ""
        return _shorten(f"agent {role}{where}: {what}")
    args = " ".join(f"{key}={value}" for key, value in call.input.items())
    return _shorten(f"{call.name} {args}".rstrip())


def _shorten(text: str) -> str:
    """The first line, at most MAX_SUMMARY_CHARS; "..." marks anything left out."""
    lines = text.splitlines()
    first = lines[0] if lines else ""
    if len(first) > MAX_SUMMARY_CHARS or len(lines) > 1:
        return f"{first[:MAX_SUMMARY_CHARS]}..."
    return first


def _cut(line: str, limit: int) -> str:
    return f"{line[:limit]}..." if len(line) > limit else line

"""EchoLLM: a fake that needs no script, for trying the loop by hand (`hare chat --local`).

It decides from the latest user message alone, so it is deterministic and reads nothing
itself:

- the message starts with "$ " and bash is offered ("$ ls -la"): one bash call with the
  rest of the line, for trying bash and its approval without a real model
- the message is "ls" or "ls PATH" and list_dir is offered: one list_dir call
- the message is "> PATH: text" and write_file is offered: one write_file call that
  creates PATH holding the text, for trying writes and their approval
- the message is "~ PATH: OLD => NEW" and edit_file is offered: one edit_file call that
  replaces OLD with NEW
- the message has text naming files ("How long is README.md?"): one read_file call per
  file, at most MAX_READS; a file that does not exist shows the tool's error path
- the message has tool results: one line per result ("README.md: 120 lines"); for bash,
  list_dir, write_file and edit_file, the whole result
- a summary call (agent/compact.py's SUMMARY_PROMPT): a one-line summary that says how
  long the text was

A summary that compaction put at the start of a user message is not part of the latest
message's text: the fake answers what the user wrote after it.
- anything else: it echoes the text back

A word names a file when it is made of ASCII path characters, holds a letter, and has a
"/" or a "." with something after it: README.md, src/app.py, docs/. Trailing sentence
punctuation is dropped, so "Read README.md." asks for README.md.
"""

import re
from collections.abc import Sequence

from pydantic import JsonValue

from hare_code.agent.compact import SUMMARY_PROMPT, is_summary
from hare_code.agent.llm import LLMReply
from hare_code.agent.messages import (
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    validate_history,
)
from hare_code.agent.tools import ToolSpec

MAX_READS = 5
PREFIX = "(fake LLM) "
COMMAND = "$ "
COMMAND_DESCRIPTION = "Run the command the user typed"
WRITE_DESCRIPTION = "Write the file the user asked for"
EDIT_DESCRIPTION = "Edit the file the user asked for"
# Results reported as they are.
SHOWN_WHOLE = frozenset({"bash", "list_dir", "write_file", "edit_file"})
_WORD = re.compile(r"[A-Za-z0-9_./-]+")
_LIST = re.compile(r"ls(?:\s+(\S+))?")
_WRITE = re.compile(r">\s*([^\s:]+):\s?(.*)", re.DOTALL)
_EDIT = re.compile(r"~\s*([^\s:]+):\s?(.+?) => (.*)", re.DOTALL)


class EchoLLM:
    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)  # a real API rejects a broken history, so the fake does too
        latest = messages[-1]
        text = "".join(
            block.text
            for block in latest.content
            if isinstance(block, TextBlock) and not is_summary(block)
        )
        offered = {spec.name for spec in tools}
        if system == SUMMARY_PROMPT:
            return _reply(assistant(f"{PREFIX}summary of {len(text)} characters"))
        if text.startswith(COMMAND) and text[len(COMMAND) :].strip() and "bash" in offered:
            return _reply(assistant(_bash_call(text[len(COMMAND) :].strip(), messages)))
        listing = _LIST.fullmatch(text.strip())
        if listing and "list_dir" in offered:
            path = listing.group(1) or "."
            return _reply(assistant(_call("list_dir", {"path": path}, messages)))
        writing = _WRITE.fullmatch(text.strip())
        if writing and "write_file" in offered:
            path, content = writing.groups()
            tool_input: dict[str, JsonValue] = {
                "path": path,
                "description": WRITE_DESCRIPTION,
                "content": content,
            }
            return _reply(assistant(_call("write_file", tool_input, messages)))
        editing = _EDIT.fullmatch(text.strip())
        if editing and "edit_file" in offered:
            path, old, new = editing.groups()
            tool_input = {
                "path": path,
                "description": EDIT_DESCRIPTION,
                "old_string": old,
                "new_string": new,
            }
            return _reply(assistant(_call("edit_file", tool_input, messages)))
        if text:
            paths = file_paths(text)
            if paths and "read_file" in offered:
                return _reply(assistant(*_read_calls(paths, messages)))
            return _reply(assistant(f"{PREFIX}You said: {text}"))
        return _reply(assistant(_report(latest.tool_results, messages[-2])))


def file_paths(text: str) -> list[str]:
    """The words of `text` that name files, in order, without repeats, at most MAX_READS."""
    found: list[str] = []
    for word in _WORD.findall(text):
        word = word.rstrip(".")
        names_a_file = "/" in word or "." in word[1:]
        if names_a_file and re.search(r"[A-Za-z]", word) and word not in found:
            found.append(word)
    return found[:MAX_READS]


def _bash_call(command: str, history: Sequence[Message]) -> ToolUseBlock:
    return _call("bash", {"command": command, "description": COMMAND_DESCRIPTION}, history)


def _call(name: str, tool_input: dict[str, JsonValue], history: Sequence[Message]) -> ToolUseBlock:
    return ToolUseBlock(id=f"toolu_{_last_id(history) + 1:03d}", name=name, input=tool_input)


def _read_calls(paths: list[str], history: Sequence[Message]) -> list[ToolUseBlock]:
    last = _last_id(history)
    return [
        ToolUseBlock(id=f"toolu_{last + n:03d}", name="read_file", input={"path": path})
        for n, path in enumerate(paths, start=1)
    ]


def _last_id(history: Sequence[Message]) -> int:
    """The number of the newest toolu_NNN id in `history`, 0 when there is none. Not a
    count of the calls: once compaction has summarized some away, a count would give out
    an id still in the history again."""
    numbers = [
        int(call.id.removeprefix("toolu_"))
        for message in history
        for call in message.tool_uses
        if call.id.startswith("toolu_") and call.id.removeprefix("toolu_").isdigit()
    ]
    return max(numbers, default=0)


def _report(results: tuple[ToolResultBlock, ...], asked: Message) -> str:
    calls = {call.id: call for call in asked.tool_uses}
    lines = []
    for result in results:
        call = calls.get(result.tool_use_id)
        if call is not None and call.name in SHOWN_WHOLE:
            lines.append(result.content.rstrip("\n"))
        else:
            name = str(call.input.get("path", call.name)) if call is not None else "?"
            lines.append(f"{name}: {_summary(result)}")
    return PREFIX + "\n".join(lines)


def _summary(result: ToolResultBlock) -> str:
    if result.is_error:
        return f"error: {result.content}"
    if result.content == "(empty file)":
        return "empty"
    numbered = sum(1 for line in result.content.splitlines() if line[:6].strip().isdigit())
    if "more follow" in result.content:
        return f"more than {numbered} lines"
    return f"{numbered} lines"


def _reply(message: Message) -> LLMReply:
    return LLMReply(message=message, stop_reason="tool_use" if message.tool_uses else "end_turn")

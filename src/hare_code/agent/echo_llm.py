"""EchoLLM: a fake that needs no script, for trying the loop by hand (`hare chat --local`).

It decides from the latest user message alone, so it is deterministic and reads nothing
itself:

- the message has text naming files ("How long is README.md?"): one read_file call per
  file, at most MAX_READS; a file that does not exist shows the tool's error path
- the message has tool results: one line per result ("README.md: 120 lines")
- anything else: it echoes the text back

A word names a file when it is made of ASCII path characters, holds a letter, and has a
"/" or a "." with something after it: README.md, src/app.py, docs/. Trailing sentence
punctuation is dropped, so "Read README.md." asks for README.md.
"""

import re
from collections.abc import Sequence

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
_WORD = re.compile(r"[A-Za-z0-9_./-]+")


class EchoLLM:
    async def complete(
        self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMReply:
        validate_history(messages)  # a real API rejects a broken history, so the fake does too
        latest = messages[-1]
        text = "".join(block.text for block in latest.content if isinstance(block, TextBlock))
        if text:
            paths = file_paths(text)
            if paths and any(spec.name == "read_file" for spec in tools):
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


def _read_calls(paths: list[str], history: Sequence[Message]) -> list[ToolUseBlock]:
    used = sum(len(message.tool_uses) for message in history)  # ids stay unique per session
    return [
        ToolUseBlock(id=f"toolu_{used + n:03d}", name="read_file", input={"path": path})
        for n, path in enumerate(paths, start=1)
    ]


def _report(results: tuple[ToolResultBlock, ...], asked: Message) -> str:
    paths = {call.id: str(call.input.get("path", call.name)) for call in asked.tool_uses}
    lines = [f"{paths.get(result.tool_use_id, '?')}: {_summary(result)}" for result in results]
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

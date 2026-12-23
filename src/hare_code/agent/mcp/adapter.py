"""From the tools an MCP server lists to hare's Tool (docs/design/mcp.md 5).

    adapted = adapt("github", await client.list_tools(), client.call_tool, timeout_s=60,
                    overrides={"search_code": ToolOverride(effect=Effect.READ, idempotent=True)})
    adapted.tools     # Tool, named mcp__github__<tool>, in the order the server listed them
    adapted.skipped   # "<tool>: <why>", for what the model is not given

Each Tool:

- is named mcp__<server>__<tool>, with every character outside [a-zA-Z0-9_-] made `_`.
  A name longer than MAX_NAME, or one two tools share, leaves those tools out: cutting or
  numbering would make a name depend on the order the server lists its tools.
- shows the model the server's inputSchema as it is (Tool.input_schema). Its params model
  takes any object: the server checks the arguments, and says what is wrong.
- runs in hare-core even when the session has a sandbox: the server does
  (docs/design/cloud-native-phase5.md 3.1).
- is Effect.SYSTEM and not idempotent, unless the user's config says otherwise or the
  user trusts the server's annotations (readOnlyHint, idempotentHint): the server's word
  alone never spares anyone a question.
- shows the person approving its arguments as JSON, and which server and tool they go to.
- answers the model with its result as text (result_text). What the model can act on is a
  ToolError: the server's error, the tool's isError, a server that stopped during the
  call. A server that breaks the protocol (ProtocolError) is left to ToolRegistry as a bug.
"""

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from hare_code.agent.approval import Shown
from hare_code.agent.mcp.client import (
    ListedTool,
    Listing,
    McpError,
    ProtocolError,
    ServerExited,
)
from hare_code.agent.tools.base import Effect, Tool, ToolContext, ToolError
from hare_code.agent.tools.registry import rerun_note

PREFIX = "mcp__"
MAX_NAME = 64  # the tool-name rule of the Anthropic API, as Tool checks it
MAX_DESCRIPTION = 1024  # of what the server wrote; every LLM call carries it
CUT = " [cut]"
NO_CONTENT = "(the tool answered with no content)"
_NOT_IN_NAME = re.compile(r"[^a-zA-Z0-9_-]")

type CallTool = Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any]]]
"""Sends tools/call: (the server's name for the tool, arguments) -> the result object."""


class McpArgs(BaseModel):
    """Any JSON object: the server checks the arguments against its own schema."""

    model_config = ConfigDict(extra="allow")


@dataclass(frozen=True, slots=True)
class ToolOverride:
    """What the user's config says about one tool (docs/design/mcp.md 3.2)."""

    effect: Effect | None = None
    idempotent: bool | None = None
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class Adapted:
    tools: tuple[Tool[McpArgs], ...]
    skipped: tuple[str, ...] = ()  # "<tool>: <why>", the listing's own first


def hare_name(server: str, tool: str) -> str:
    """mcp__<server>__<tool>, with what a tool name cannot hold made `_`."""
    return f"{PREFIX}{server}__{_NOT_IN_NAME.sub('_', tool)}"


def adapt(
    server: str,
    listing: Listing,
    call: CallTool,
    *,
    timeout_s: float,
    overrides: Mapping[str, ToolOverride] | None = None,
    trust_annotations: bool = False,
) -> Adapted:
    """The server's tools as Tool, and those left out with why.

    overrides: by the server's name for the tool. trust_annotations: the user's word that
    the server's readOnlyHint and idempotentHint may be believed.
    """
    overrides = overrides or {}
    sharing: dict[str, list[str]] = {}
    for listed in listing.tools:
        sharing.setdefault(hare_name(server, listed.name), []).append(listed.name)
    tools: list[Tool[McpArgs]] = []
    skipped = list(listing.skipped)
    for listed in listing.tools:
        override = overrides.get(listed.name, ToolOverride())
        name = hare_name(server, listed.name)
        why = _left_out(name, listed, override, sharing[name])
        if why is not None:
            skipped.append(f"{listed.name}: {why}")
            continue
        tools.append(_tool(server, name, listed, call, override, trust_annotations, timeout_s))
    return Adapted(tuple(tools), tuple(skipped))


def result_text(server: str, tool: str, result: Mapping[str, Any]) -> str:
    """What the model is told a tools/call result was (docs/design/mcp.md 5.6).

    ToolError: the tool failed (isError) or wants input hare cannot give.
    ProtocolError: `content` is not a list.
    """
    if result.get("resultType") == "input_required":
        raise ToolError(
            f"MCP server {server}: {tool} asked for more input, which hare does not support"
        )
    content = result.get("content", [])
    if not isinstance(content, list):
        raise ProtocolError(f"MCP server {server}: the content {tool} answered is not a list")
    parts: list[str] = []
    has_text = False
    for item in content:
        part, is_text = _content(item)
        parts.append(part)
        has_text = has_text or is_text
    structured = result.get("structuredContent")
    if not has_text and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False))
    text = "\n\n".join(parts)
    if result.get("isError") is True:
        raise ToolError(text or f"MCP server {server}: {tool} failed and did not say why")
    return text or NO_CONTENT


def _left_out(
    name: str, listed: ListedTool, override: ToolOverride, sharing: list[str]
) -> str | None:
    if not override.enabled:
        return "turned off in the MCP config"
    if len(name) > MAX_NAME:
        return f"{name} is longer than {MAX_NAME} characters"
    if len(sharing) > 1:
        others = ", ".join(sorted(n for n in sharing if n != listed.name)) or listed.name
        return f"{name} would also be the name of {others}"
    schema = listed.input_schema
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "its inputSchema is not an object schema"
    return None


def _tool(
    server: str,
    name: str,
    listed: ListedTool,
    call: CallTool,
    override: ToolOverride,
    trust_annotations: bool,
    timeout_s: float,
) -> Tool[McpArgs]:
    hints = listed.annotations if trust_annotations else {}
    effect = override.effect
    if effect is None:
        effect = Effect.READ if hints.get("readOnlyHint") is True else Effect.SYSTEM
    idempotent = override.idempotent
    if idempotent is None:
        idempotent = hints.get("idempotentHint") is True
    original = listed.name

    async def run(args: McpArgs, _: ToolContext) -> str:
        try:
            result = await call(original, args.model_dump())
        except ServerExited as exc:
            raise ToolError(f"{exc} during the call. {rerun_note(idempotent)}") from exc
        except ProtocolError:
            raise  # a bug of the server's: ToolRegistry logs it and says so
        except McpError as exc:  # its error answer, or it is not running
            raise ToolError(str(exc)) from exc
        return result_text(server, original, result)

    async def describe(args: McpArgs, _: ToolContext) -> Shown:
        arguments = json.dumps(args.model_dump(), ensure_ascii=False, sort_keys=True)
        return Shown(arguments, f"MCP server {server}: {original}")

    return Tool(
        name,
        _description(server, listed),
        McpArgs,
        run,
        effect=effect,
        idempotent=idempotent,
        timeout_s=timeout_s,
        describe=describe,
        input_schema=listed.input_schema,
        runs_in="core",
    )


def _description(server: str, listed: ListedTool) -> str:
    text = listed.description or listed.title or ""
    if len(text) > MAX_DESCRIPTION:
        text = text[:MAX_DESCRIPTION] + CUT
    return f"[MCP server {server}] {text}".rstrip()


def _content(item: Any) -> tuple[str, bool]:
    """One content item as text, and whether it was text the tool wrote."""
    if not isinstance(item, dict):
        return "[content hare cannot read]", False
    kind = item.get("type")
    if kind == "text" and isinstance(item.get("text"), str):
        return item["text"], True
    if kind == "resource_link":
        return _resource(item.get("name"), item.get("uri")), False
    if kind == "resource":
        resource = item.get("resource")
        resource = resource if isinstance(resource, dict) else {}
        if isinstance(resource.get("text"), str):
            return resource["text"], True
        return _resource(None, resource.get("uri")), False
    mime = item.get("mimeType")
    if isinstance(mime, str) and mime:
        shown = mime
    else:
        shown = kind if isinstance(kind, str) and kind else "content"
    return f"[{shown} from the tool, not shown]", False


def _resource(name: Any, uri: Any) -> str:
    named = " ".join(part for part in (name, uri) if isinstance(part, str) and part)
    return f"[resource: {named}]" if named else "[resource]"

"""A stdio MCP server for tests (docs/design/mcp.md 13): the standard library only.

    python fake_mcp_server.py [--version V] [--page-size N] [--extra-tools N] [--noise]
                              [--record FILE] [--hang-initialize] [--ignore-eof]
                              [--ignore-term]

Tools:
    echo(text)        answers text
    fail              answers isError: true
    slow(seconds)     answers "slept" after `seconds`, even if the call was cancelled
    image             answers an image
    structured        answers structuredContent only
    crash             exits with code 3 without answering
    big(chars)        answers a text of `chars` characters
    list_changed      lists one more tool, added, from then on; sends
                      notifications/tools/list_changed, then answers "sent"
    ask_client        sends the client a ping and a sampling/createMessage request, and
                      answers with the client's two replies as JSON

--record appends every message it receives to FILE, one JSON line each.
--version answers initialize with V instead of the client's version.
--noise writes a line that is not JSON to stdout, and a line to stderr, before answering.
--ignore-eof keeps running when stdin closes; --ignore-term ignores SIGTERM.
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
from typing import Any

_out = threading.Lock()
_answers: dict[str, Any] = {}
_answered = threading.Condition()
_changed = threading.Event()  # list_changed was called: list added too


def send(message: dict[str, Any]) -> None:
    with _out:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def tool(name: str, properties: dict[str, Any] | None = None) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties or {}}
    return {"name": name, "description": f"the {name} tool", "inputSchema": schema}


def tools(extra: int) -> list[dict[str, Any]]:
    listed = [
        tool("echo", {"text": {"type": "string"}}),
        tool("fail"),
        tool("slow", {"seconds": {"type": "number"}}),
        tool("image"),
        tool("structured"),
        tool("crash"),
        tool("big", {"chars": {"type": "integer"}}),
        tool("list_changed"),
        tool("ask_client"),
    ]
    listed[0]["annotations"] = {"readOnlyHint": True}
    listed += [tool(f"extra_{i}") for i in range(extra)]
    return listed


def text(value: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": value}], "isError": error}


def ask_client() -> dict[str, Any]:
    send({"jsonrpc": "2.0", "id": "s-ping", "method": "ping"})
    send({"jsonrpc": "2.0", "id": "s-sample", "method": "sampling/createMessage", "params": {}})
    with _answered:
        _answered.wait_for(lambda: {"s-ping", "s-sample"} <= _answers.keys(), timeout=5)
        replies = {key: _answers.get(key) for key in ("s-ping", "s-sample")}
    return text(json.dumps(replies))


def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "echo":
        return text(str(arguments.get("text", "")))
    if name == "fail":
        return text("it failed", error=True)
    if name == "slow":
        time.sleep(float(arguments.get("seconds", 1)))
        return text("slept")
    if name == "image":
        return {"content": [{"type": "image", "data": "aGk=", "mimeType": "image/png"}]}
    if name == "structured":
        return {"content": [], "structuredContent": {"answer": 42}}
    if name == "crash":
        os._exit(3)
    if name == "big":
        return text("x" * int(arguments.get("chars", 0)))
    if name == "list_changed":
        _changed.set()
        send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        return text("sent")
    if name == "ask_client":
        return ask_client()
    raise KeyError(name)


def handle_call(request_id: Any, params: dict[str, Any]) -> None:
    try:
        result = call(params["name"], params.get("arguments") or {})
    except KeyError:
        error = {"code": -32602, "message": f"Unknown tool: {params.get('name')}"}
        send({"jsonrpc": "2.0", "id": request_id, "error": error})
        return
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version")
    parser.add_argument("--page-size", type=int, default=0)
    parser.add_argument("--extra-tools", type=int, default=0)
    parser.add_argument("--noise", action="store_true")
    parser.add_argument("--record")
    parser.add_argument("--hang-initialize", action="store_true")
    parser.add_argument("--ignore-eof", action="store_true")
    parser.add_argument("--ignore-term", action="store_true")
    args = parser.parse_args()
    if args.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    listed = tools(args.extra_tools)

    for line in sys.stdin:
        message = json.loads(line)
        if args.record:
            with open(args.record, "a", encoding="utf-8") as record:
                record.write(json.dumps(message) + "\n")
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if method is None:  # an answer to one of our requests
            with _answered:
                _answers[str(request_id)] = message
                _answered.notify_all()
        elif method == "initialize":
            if args.hang_initialize:
                continue
            if args.noise:
                sys.stdout.write("this is not JSON\n")
                sys.stdout.flush()
                sys.stderr.write("fake server: starting\n")
                sys.stderr.flush()
            result = {
                "protocolVersion": args.version or params["protocolVersion"],
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "fake", "version": "0.1"},
                "instructions": "use echo",
            }
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
        elif method == "tools/list":
            current = listed + ([tool("added")] if _changed.is_set() else [])
            start = int(params.get("cursor") or 0)
            size = args.page_size or len(current)
            page: dict[str, Any] = {"tools": current[start : start + size]}
            if start + size < len(current):
                page["nextCursor"] = str(start + size)
            send({"jsonrpc": "2.0", "id": request_id, "result": page})
        elif method == "tools/call":
            threading.Thread(target=handle_call, args=(request_id, params), daemon=True).start()
        elif request_id is not None:
            error = {"code": -32601, "message": f"Method not found: {method}"}
            send({"jsonrpc": "2.0", "id": request_id, "error": error})

    if args.ignore_eof:
        while True:
            time.sleep(1)


if __name__ == "__main__":
    main()

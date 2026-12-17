"""McpClient with a real server process (tests/fixtures/fake_mcp_server.py).

docs/design/mcp.md 4: the handshake, tools/list and its pages, tools/call, what the
server sends that is not an answer, cancelling, a server that stops, and closing it.
"""

import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.mcp.client import (
    MAX_LINE,
    MAX_TOOLS,
    PROTOCOL_VERSION,
    McpClient,
    McpError,
    ServerError,
    ServerExited,
)

SERVER = Path(__file__).parents[2] / "fixtures" / "fake_mcp_server.py"
GRACE_S = 0.5

type Make = Callable[..., McpClient]


@pytest.fixture
async def make(tmp_path: Path) -> AsyncIterator[Make]:
    """make(*flags, **McpClient keywords): a client of the fake server, closed afterwards."""
    clients: list[McpClient] = []

    def factory(*flags: str, **kwargs: Any) -> McpClient:
        kwargs.setdefault("log_file", tmp_path / "mcp-fake.log")
        kwargs.setdefault("close_grace_s", GRACE_S)
        client = McpClient("fake", sys.executable, [str(SERVER), *flags], **kwargs)
        clients.append(client)
        return client

    yield factory
    for client in clients:
        await client.aclose()


def received(record: Path) -> list[dict[str, Any]]:
    """What the fake server was sent, in order."""
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def group_gone(pgid: int) -> bool:
    """As shell._alive has it: macOS answers EPERM for a group of zombies."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return True
    return False


async def wait_until(condition: Callable[[], bool], timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.02)


# ---- handshake ----


async def test_handshake(make: Make, tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    client = make("--record", str(record))

    info = await client.start()

    assert info.protocol_version == PROTOCOL_VERSION
    assert (info.name, info.version, info.instructions) == ("fake", "0.1", "use echo")
    assert info.list_changed
    assert client.info == info
    await wait_until(lambda: len(received(record)) == 2)
    initialize, initialized = received(record)
    assert initialize["method"] == "initialize"
    assert initialize["params"]["protocolVersion"] == PROTOCOL_VERSION
    assert initialize["params"]["capabilities"] == {}
    assert initialize["params"]["clientInfo"]["name"] == "hare"
    assert initialized == {"jsonrpc": "2.0", "method": "notifications/initialized"}


async def test_an_older_version_hare_knows_is_used(make: Make) -> None:
    info = await make("--version", "2025-06-18").start()
    assert info.protocol_version == "2025-06-18"


async def test_a_version_hare_does_not_know_stops_the_server(make: Make) -> None:
    client = make("--version", "2099-01-01")
    with pytest.raises(McpError, match="speaks MCP '2099-01-01'; hare speaks 2024-11-05"):
        await client.start()
    assert client.pid is None


async def test_a_server_that_never_answers_initialize(make: Make) -> None:
    client = make("--hang-initialize", startup_timeout_s=0.3)
    with pytest.raises(McpError, match=r"did not answer initialize within 0\.3s"):
        await client.start()


async def test_a_command_that_does_not_exist(tmp_path: Path) -> None:
    client = McpClient("ghost", str(tmp_path / "no-such-server"))
    with pytest.raises(McpError, match="MCP server ghost: command not found"):
        await client.start()


async def test_a_cwd_that_is_not_a_directory(tmp_path: Path) -> None:
    client = McpClient("fake", sys.executable, [str(SERVER)], cwd=tmp_path / "missing")
    with pytest.raises(McpError, match="cwd is not a directory"):
        await client.start()


async def test_it_runs_in_a_process_group_of_its_own(make: Make) -> None:
    """So the terminal's Ctrl+C, which stops a turn, never reaches it."""
    client = make()
    await client.start()
    assert client.pid is not None
    assert os.getpgid(client.pid) == client.pid != os.getpgid(0)


# ---- what is not an answer ----


async def test_stderr_goes_to_the_log_file_and_other_stdout_lines_are_skipped(
    make: Make, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="hare_code.agent.mcp.client")
    client = make("--noise")

    await client.start()

    assert "fake server: starting" in (tmp_path / "mcp-fake.log").read_text()
    assert any(record.msg == "mcp line is not JSON" for record in caplog.records)
    result = await client.call_tool("echo", {"text": "still fine"})
    assert result["content"][0]["text"] == "still fine"


async def test_requests_from_the_server_get_ping_and_nothing_else(make: Make) -> None:
    client = make()
    await client.start()

    result = await client.call_tool("ask_client", {})

    replies = json.loads(result["content"][0]["text"])
    assert replies["s-ping"]["result"] == {}
    assert replies["s-sample"]["error"]["code"] == -32601


async def test_list_changed_calls_back(make: Make) -> None:
    changed = asyncio.Event()
    client = make(on_list_changed=changed.set)
    await client.start()

    await client.call_tool("list_changed", {})

    await asyncio.wait_for(changed.wait(), 3)


# ---- tools/list ----


async def test_every_page_of_tools_is_read(make: Make, tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    client = make("--page-size", "2", "--record", str(record))
    await client.start()

    listing = await client.list_tools()

    assert [tool.name for tool in listing.tools] == [
        "echo", "fail", "slow", "image", "structured", "crash", "big", "list_changed", "ask_client",
    ]  # fmt: skip
    assert listing.skipped == ()
    echo = listing.tools[0]
    assert echo.description == "the echo tool"
    assert echo.input_schema == {"type": "object", "properties": {"text": {"type": "string"}}}
    assert echo.annotations == {"readOnlyHint": True}
    pages = [m for m in received(record) if m.get("method") == "tools/list"]
    assert [page["params"].get("cursor") for page in pages] == [None, "2", "4", "6", "8"]


async def test_at_most_max_tools_are_read(make: Make) -> None:
    client = make("--extra-tools", str(MAX_TOOLS), "--page-size", "300")
    await client.start()

    listing = await client.list_tools()

    assert len(listing.tools) == MAX_TOOLS
    assert listing.skipped == (f"tools after the first {MAX_TOOLS}: not loaded",)


# ---- tools/call ----


async def test_call_answers_the_result_as_sent(make: Make) -> None:
    client = make()
    await client.start()

    assert await client.call_tool("echo", {"text": "hi"}) == {
        "content": [{"type": "text", "text": "hi"}],
        "isError": False,
    }
    assert (await client.call_tool("fail", {}))["isError"] is True
    assert (await client.call_tool("structured", {}))["structuredContent"] == {"answer": 42}


async def test_an_error_answer_is_a_server_error(make: Make) -> None:
    client = make()
    await client.start()

    with pytest.raises(ServerError, match="MCP server fake: Unknown tool: nope") as caught:
        await client.call_tool("nope", {})
    assert caught.value.code == -32602


async def test_calls_run_at_the_same_time(make: Make) -> None:
    client = make()
    await client.start()

    started = time.monotonic()
    results = await asyncio.gather(*(client.call_tool("slow", {"seconds": 0.4}) for _ in range(3)))

    assert all(result["content"][0]["text"] == "slept" for result in results)
    assert time.monotonic() - started < 1.0


async def test_a_cancelled_call_is_cancelled_at_the_server_too(make: Make, tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    client = make("--record", str(record))
    await client.start()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await client.call_tool("slow", {"seconds": 0.5})

    def cancelled() -> list[dict[str, Any]]:
        return [m for m in received(record) if m.get("method") == "notifications/cancelled"]

    await wait_until(lambda: bool(cancelled()))
    call = next(m for m in received(record) if m.get("method") == "tools/call")
    assert cancelled()[0]["params"]["requestId"] == call["id"]
    await asyncio.sleep(0.5)  # the server answers anyway; nobody is waiting
    assert (await client.call_tool("echo", {"text": "next"}))["content"][0]["text"] == "next"


# ---- a server that stops ----


async def test_a_server_that_exits_fails_its_calls_and_starts_again(make: Make) -> None:
    client = make()
    await client.start()
    first = client.pid
    waiting = asyncio.create_task(client.call_tool("slow", {"seconds": 5}))
    await asyncio.sleep(0.1)

    with pytest.raises(ServerExited, match=r"MCP server fake exited \(code 3\)"):
        await client.call_tool("crash", {})
    with pytest.raises(ServerExited, match=r"exited \(code 3\)"):
        await waiting
    assert client.pid is None

    assert (await client.call_tool("echo", {"text": "back"}))["content"][0]["text"] == "back"
    assert client.pid is not None and client.pid != first


async def test_it_is_started_again_at_most_max_restarts_times(make: Make) -> None:
    client = make(max_restarts=1)
    await client.start()
    with pytest.raises(ServerExited):
        await client.call_tool("crash", {})
    await client.call_tool("echo", {"text": "restarted once"})
    with pytest.raises(ServerExited):
        await client.call_tool("crash", {})

    with pytest.raises(McpError, match=r"not running: it stopped 2 times, .* at most 1 times"):
        await client.call_tool("echo", {"text": "no more"})


async def test_a_line_over_max_line_stops_the_server(make: Make) -> None:
    client = make(max_restarts=0)
    await client.start()
    pid = client.pid
    assert pid is not None

    with pytest.raises(ServerExited, match=r"sent a line over .* bytes and was stopped"):
        await client.call_tool("big", {"chars": MAX_LINE + 10})
    await wait_until(lambda: group_gone(pid))


# ---- closing ----


@pytest.mark.parametrize(
    ("flags", "least_s", "most_s"),
    [
        ((), 0.0, GRACE_S),  # it exits when its stdin closes
        (("--ignore-eof",), GRACE_S, 2 * GRACE_S),  # SIGTERM
        (("--ignore-eof", "--ignore-term"), 2 * GRACE_S, 3 * GRACE_S),  # SIGKILL
    ],
)
async def test_close_closes_stdin_then_terms_then_kills(
    make: Make, flags: tuple[str, ...], least_s: float, most_s: float
) -> None:
    client = make(*flags)
    await client.start()
    pid = client.pid
    assert pid is not None

    started = time.monotonic()
    await client.aclose()

    assert least_s <= time.monotonic() - started < most_s + 0.5
    assert group_gone(pid)
    with pytest.raises(McpError, match="is closed"):
        await client.call_tool("echo", {})

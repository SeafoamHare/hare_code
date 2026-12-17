"""McpHub against real server processes (tests/fixtures/fake_mcp_server.py;
docs/design/mcp.md 6 and 7): starting, what a session gets, calls from other event loops,
tools/list_changed and closing. Then the hub wired into hare-core and `hare chat --local`.
"""

import asyncio
import contextlib
import io
import json
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.llm import ScriptedLLM
from hare_code.agent.mcp.adapter import ToolOverride
from hare_code.agent.mcp.client import McpError
from hare_code.agent.mcp.hub import THREAD_NAME, McpHub, ServerStatus
from hare_code.agent.mcp.servers import ServerConfig
from hare_code.agent.messages import ToolUseBlock, assistant
from hare_code.agent.policy import Rule
from hare_code.agent.tools import Effect
from hare_code.agent_setup import MCP_PROMPT
from hare_code.cli.commands import chat
from hare_code.cli.main import main
from hare_code.config import Config
from hare_code.core.app import serve

SERVER = Path(__file__).parents[2] / "fixtures" / "fake_mcp_server.py"
FAKE_TOOLS = (
    "ask_client",
    "big",
    "crash",
    "echo",
    "fail",
    "image",
    "list_changed",
    "slow",
    "structured",
)


def fake(name: str = "fake", *flags: str, **fields: Any) -> ServerConfig:
    return ServerConfig(name=name, command=sys.executable, args=(str(SERVER), *flags), **fields)


@pytest.fixture
def make_hub() -> Iterator[Callable[..., McpHub]]:
    """A started hub of these servers; closed after the test."""
    hubs: list[McpHub] = []

    def make(*servers: ServerConfig, **options: Any) -> McpHub:
        hub = McpHub(servers, close_grace_s=0.5, **options)
        hubs.append(hub)
        hub.start()
        return hub

    yield make
    for hub in hubs:
        hub.close()


def names(hub: McpHub, rules: tuple[Rule, ...] = ()) -> list[str]:
    return [tool.name for tool in hub.snapshot(rules).tools]


def hub_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == THREAD_NAME]


# ---- starting ----


def test_a_session_gets_the_tools_of_every_server_that_started(
    make_hub: Callable[..., McpHub],
) -> None:
    hub = make_hub(
        fake("fake"),
        ServerConfig(name="gone", command="/no/such/program"),
        fake("unset", error="env TOKEN uses ${NOT_SET}, which is not set"),
    )

    snapshot = hub.snapshot()

    assert [tool.name for tool in snapshot.tools] == [f"mcp__fake__{t}" for t in FAKE_TOOLS]
    ready, gone, unset = snapshot.servers
    assert ready == ServerStatus(
        "fake",
        "ready",
        protocol_version="2025-11-25",
        server="fake 0.1",
        tools=tuple(f"mcp__fake__{t}" for t in FAKE_TOOLS),
    )
    assert gone.status == "error"
    assert gone.error is not None and "/no/such/program" in gone.error
    assert unset == ServerStatus(
        "unset", "error", error="env TOKEN uses ${NOT_SET}, which is not set"
    )


def test_a_server_that_does_not_start_in_time_holds_up_no_other(
    make_hub: Callable[..., McpHub],
) -> None:
    hub = make_hub(fake("a"), fake("slow", "--hang-initialize"), startup_timeout_s=1)

    a, slow = hub.snapshot().servers

    assert a.status == "ready"
    assert slow.status == "error"
    assert slow.error is not None and "slow" in slow.error


def test_servers_and_their_tools_come_in_name_order(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(fake("b"), fake("a"))
    assert [server.name for server in hub.snapshot().servers] == ["a", "b"]
    assert names(hub)[:2] == ["mcp__a__ask_client", "mcp__a__big"]
    assert names(hub)[len(FAKE_TOOLS)] == "mcp__b__ask_client"


def test_no_servers_starts_no_thread() -> None:
    before = len(hub_threads())
    hub = McpHub(())
    hub.start()
    assert len(hub_threads()) == before
    assert hub.snapshot().servers == ()
    assert hub.snapshot().event() is None  # no mcp.loaded
    hub.close()


def test_mcp_loaded_is_what_the_session_got(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(fake(), ServerConfig(name="gone", command="/no/such/program"))

    event = hub.snapshot((Rule("deny", "mcp__fake__crash"),)).event()

    assert event is not None
    fake_server, gone = event.servers
    assert fake_server.model_dump() == {
        "name": "fake",
        "status": "ready",
        "protocol_version": "2025-11-25",
        "server": "fake 0.1",
        "tools": tuple(f"mcp__fake__{t}" for t in FAKE_TOOLS if t != "crash"),
        "skipped": ("crash: denied by rule mcp__fake__crash",),
        "error": None,
    }
    assert gone.status == "error"
    assert gone.error == "MCP server gone: command not found: /no/such/program"
    assert "/no/such" not in fake_server.model_dump_json()  # never a command


def test_a_hub_starts_once(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(fake())
    with pytest.raises(RuntimeError, match="already started"):
        hub.start()


def test_two_servers_cannot_share_a_name() -> None:
    with pytest.raises(ValueError, match="same name"):
        McpHub((fake("a"), fake("a")))


def test_what_a_server_writes_to_stderr_goes_to_its_log(
    make_hub: Callable[..., McpHub], tmp_path: Path
) -> None:
    make_hub(fake("noisy", "--noise"), log_dir=tmp_path)
    assert "fake server: starting" in (tmp_path / "mcp-noisy.log").read_text()


# ---- what a session gets ----


def test_a_tool_a_deny_rule_names_whole_is_not_given(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(fake())
    rules = (
        Rule("deny", "mcp__fake__crash"),
        Rule(
            "deny", "mcp__fake__echo", "rm *"
        ),  # a pattern: never matches, an MCP call has no subject
        Rule("allow", "mcp__fake__fail"),
    )

    snapshot = hub.snapshot(rules)

    given = [tool.name for tool in snapshot.tools]
    assert "mcp__fake__crash" not in given
    assert {"mcp__fake__echo", "mcp__fake__fail"} <= set(given)
    assert snapshot.servers[0].skipped == ("crash: denied by rule mcp__fake__crash",)


def test_the_config_says_how_each_tool_is(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(
        fake(
            tools={
                "echo": ToolOverride(effect=Effect.READ, idempotent=True),
                "crash": ToolOverride(enabled=False),
                "nothing": ToolOverride(effect=Effect.READ),
            },
            timeout_s=7,
        )
    )

    snapshot = hub.snapshot()

    tools = {tool.name: tool for tool in snapshot.tools}
    echo = tools["mcp__fake__echo"]
    assert (echo.effect, echo.idempotent, echo.timeout_s) == (Effect.READ, True, 7)
    assert tools["mcp__fake__fail"].effect is Effect.SYSTEM
    assert "mcp__fake__crash" not in tools
    assert snapshot.servers[0].skipped == (
        "crash: turned off in the MCP config",
        "nothing: named in the MCP config, but the server does not list it",
    )


# ---- calls ----


def test_a_call_works_from_each_turns_own_event_loop(make_hub: Callable[..., McpHub]) -> None:
    hub = make_hub(fake())
    for text in ("one", "two"):  # as `hare chat --local` does: an asyncio.run a turn
        result = asyncio.run(hub.call("fake", "echo", {"text": text}))
        assert result["content"] == [{"type": "text", "text": text}]


async def test_cancelling_a_call_tells_the_server(
    make_hub: Callable[..., McpHub], tmp_path: Path
) -> None:
    record = tmp_path / "record.jsonl"
    hub = make_hub(fake("fake", "--record", str(record)))

    call = asyncio.create_task(hub.call("fake", "slow", {"seconds": 5}))
    await asyncio.sleep(0.3)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    async with asyncio.timeout(3):
        while True:
            lines = record.read_text().splitlines()
            if "notifications/cancelled" in [json.loads(line).get("method") for line in lines]:
                break
            await asyncio.sleep(0.05)


async def test_a_server_that_is_not_running_cannot_be_called(
    make_hub: Callable[..., McpHub],
) -> None:
    hub = make_hub(ServerConfig(name="gone", command="/no/such/program"))
    with pytest.raises(McpError, match="MCP server gone is not running"):
        await hub.call("gone", "echo", {})
    with pytest.raises(McpError, match="MCP server nobody is not running"):
        await hub.call("nobody", "echo", {})


async def test_after_list_changed_new_sessions_get_the_new_list(
    make_hub: Callable[..., McpHub],
) -> None:
    hub = make_hub(fake())
    before = hub.snapshot()

    await hub.call("fake", "list_changed", {})

    async with asyncio.timeout(3):
        while "mcp__fake__added" not in names(hub):
            await asyncio.sleep(0.05)
    assert "mcp__fake__added" not in [tool.name for tool in before.tools]  # its own, still


# ---- closing ----


async def test_after_close_no_call_gets_through(make_hub: Callable[..., McpHub]) -> None:
    before = len(hub_threads())
    hub = make_hub(fake())
    assert len(hub_threads()) == before + 1

    hub.close()
    hub.close()  # twice is harmless

    with pytest.raises(McpError, match="not running"):
        await hub.call("fake", "echo", {"text": "hi"})
    assert len(hub_threads()) == before


def test_a_hub_never_started_closes() -> None:
    McpHub((fake(),)).close()


# ---- wired in ----


async def test_hare_core_starts_the_servers_before_it_listens_and_closes_them(
    free_port: Callable[[], int],
) -> None:
    hub = McpHub((fake(),), close_grace_s=0.5)
    port = free_port()
    stop = asyncio.Event()
    serving = asyncio.create_task(serve(Config(port=port, log_dir=None), stop, grace=1, mcp=hub))
    async with asyncio.timeout(10):
        while True:
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            await asyncio.sleep(0.01)
    assert names(hub)  # started by the time it listens

    stop.set()
    await asyncio.wait_for(serving, timeout=5)

    with pytest.raises(McpError, match="not running"):
        await hub.call("fake", "echo", {"text": "hi"})


def test_a_local_chat_uses_the_tools_of_the_servers_set_up(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = home / "mcp.toml"
    config.write_text(
        f"[servers.fake]\ncommand = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(SERVER))}]\n"
        '[servers.fake.tools.echo]\neffect = "read"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HARE_MCP_CONFIG", str(config))

    def echo(text: str) -> ToolUseBlock:
        return ToolUseBlock(id=f"t-{text}", name="mcp__fake__echo", input={"text": text})

    llm = ScriptedLLM(
        [assistant(echo("one")), assistant("done"), assistant(echo("two")), assistant("done")]
    )
    monkeypatch.setattr(chat, "_make_llm", lambda *_: (llm, "scripted LLM"))
    monkeypatch.setattr("sys.stdin", io.StringIO("first\nsecond\n"))

    assert main(["chat", "--local", "--no-record"]) == 0

    out = capsys.readouterr().out
    assert "mcp: fake (9 tools)\n" in out
    assert "-> mcp__fake__echo text=one" in out
    assert "-> mcp__fake__echo text=two" in out  # in the second turn's own event loop
    first = llm.calls[0]
    assert MCP_PROMPT in first.system
    assert first.tools[-1].name == "mcp__fake__structured"  # after every built-in tool
    assert [r.content for r in llm.calls[1].messages[-1].tool_results] == ["one"]
    assert [r.content for r in llm.calls[3].messages[-1].tool_results] == ["two"]


def test_a_wrong_mcp_config_stops_a_local_chat(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = home / "mcp.toml"
    config.write_text('[servers.fake]\ncomand = "x"\n', encoding="utf-8")
    monkeypatch.setenv("HARE_MCP_CONFIG", str(config))

    assert main(["chat", "--local", "--no-record"]) == 2
    assert (
        f"hare: invalid config: HARE_MCP_CONFIG={config}: servers.fake: unknown keys ['comand']"
        in capsys.readouterr().err
    )

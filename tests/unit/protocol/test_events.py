"""Server-pushed events: the `Event` union, its notification wrapper, and line classification."""

import json
import typing
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from hare_code.agent import events as agent_events
from hare_code.agent import llm as agent_llm
from hare_code.agent import subagents as agent_subagents
from hare_code.protocol.common import SessionSummary
from hare_code.protocol.envelope import SESSION_NOT_FOUND, JsonRpcError, JsonRpcSuccess, make_error
from hare_code.protocol.events import (
    AGENT_PATH,
    EVENT_METHOD,
    PREVIEW_MAX_CHARS,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    ClonedRepo,
    Event,
    EventNotification,
    EventParams,
    HistoryClearedEvent,
    HistoryCompactedEvent,
    LLMRepliedEvent,
    LLMRequestedEvent,
    McpLoadedEvent,
    McpServerInfo,
    MemoryFile,
    MemoryLoadedEvent,
    RoleName,
    SandboxChangedEvent,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionResumedEvent,
    SessionStartedEvent,
    SessionUpdatedEvent,
    SkillFile,
    SkillsLoadedEvent,
    StopReason,
    SubagentFinishedEvent,
    SubagentOutcome,
    SubagentStartedEvent,
    TokenUsage,
    ToolCall,
    ToolFinishedEvent,
    ToolStartedEvent,
    TurnCancelledEvent,
    TurnFailedEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    event_adapter,
    parse_event,
    parse_server_line,
)

TAIPEI = timezone(timedelta(hours=8))
AT = datetime(2026, 12, 9, 14, 3, 12, 500_000, tzinfo=TAIPEI)
USAGE = TokenUsage(input_tokens=296, output_tokens=48, reasoning_tokens=27)
CALL = ToolCall(id="t1", name="read_file", input={"path": "README.md"})


def _finished(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "type": "tool.finished",
        "turn": 1,
        "tool_use_id": "t1",
        "name": "read_file",
        "is_error": False,
        "preview": "120 lines",
        "content_chars": 9,
        "truncated": False,
        "duration_ms": 1,
    }
    return fields | overrides


# ---- one example of every event, in the order a turn emits them ----

EXAMPLES: list[Event] = [
    TurnStartedEvent(turn=1, text="How long is README.md?"),
    LLMRequestedEvent(turn=1, step=1),
    LLMRepliedEvent(
        turn=1, step=1, stop_reason="tool_use", text="Reading it", tool_uses=(CALL,), usage=USAGE
    ),
    ToolStartedEvent(turn=1, call=CALL),
    ApprovalRequestedEvent(
        turn=1,
        call_id="t1",
        tool="bash",
        command="sleep 9 &",
        description="Wait",
        warnings=("this command may leave processes running after it ends",),
    ),
    ApprovalResolvedEvent(turn=1, call_id="t1", decision="deny", by="c3", reason="no"),
    ToolFinishedEvent.model_validate(_finished()),
    HistoryClearedEvent(turn=1, results=9, chars_saved=182000),
    HistoryCompactedEvent(
        turn=1, summary_chars=900, turns_summarized=14, tokens_before=96000, tokens_after=9000
    ),
    LLMRequestedEvent(turn=1, step=2),
    LLMRepliedEvent(turn=1, step=2, stop_reason="end_turn", text="120 lines", usage=None),
    TurnFinishedEvent(turn=1, steps=2, usage=USAGE),
    TurnFailedEvent(turn=2, error="no final answer after 8 LLM calls", usage=None),
    TurnCancelledEvent(turn=3, usage=USAGE),
    SubagentStartedEvent(
        turn=4,
        id="1",
        call_id="t4",
        role="reviewer",
        description="Review the diff",
        prompt="Review the change to loop.py",
        background=True,
        tools=("read_file", "bash"),
    ),
    ToolStartedEvent(turn=1, agent="1", call=CALL),
    SubagentFinishedEvent(
        turn=4, id="1", outcome="failed", error="no final answer after 15 LLM calls", steps=15
    ),
]


# ---- the three events of a session's stream that belong to no turn ----

SESSION_EXAMPLES: list[Event] = [
    SessionStartedEvent(
        workspace="/work",
        llm="nim",
        model="z-ai/glm-5.3-flash",
        bash="ask",
        write="ask",
        max_steps=20,
        task_list="20261216-101530-s-1",
        subagents=True,
        repo=ClonedRepo(
            url="https://github.com/octocat/Hello-World.git",
            ref="master",
            commit="7fd1a60b01f91b314f59955a4e4d4e80d8edf11d",
        ),
        owner="amy",
    ),
    SessionResumedEvent(
        workspace="/work",
        llm="echo",
        model=None,
        bash="off",
        write="allow",
        max_steps=5,
        task_list=None,
        subagents=False,
        repo=None,
        owner=None,
    ),
    SkillsLoadedEvent(
        sources=(
            SkillFile(
                layer="project",
                name="release",
                path="/work/.hare/skills/release/SKILL.md",
                status="listed",
                size=140,
                sha256="d" * 64,
                error=None,
            ),
            SkillFile(
                layer="global",
                name="broken",
                path="~/.hare/skills/broken/SKILL.md",
                status="error",
                size=9,
                sha256=None,
                error="description is missing",
            ),
        )
    ),
    SandboxChangedEvent(state="starting"),
    SandboxChangedEvent(state="failed", detail="the sandbox did not start within 60s"),
    McpLoadedEvent(
        servers=(
            McpServerInfo(
                name="github",
                status="ready",
                protocol_version="2025-11-25",
                server="github-mcp 1.2.0",
                tools=("mcp__github__search_code",),
                skipped=("delete_repository: turned off in the MCP config",),
                error=None,
            ),
            McpServerInfo(
                name="slack",
                status="error",
                protocol_version=None,
                server=None,
                tools=(),
                skipped=(),
                error="MCP server slack: command not found: slack-mcp",
            ),
        )
    ),
    MemoryLoadedEvent(
        sources=(
            MemoryFile(
                layer="global",
                kind="instructions",
                path="~/.hare/HARE.md",
                size=120,
                sha256="3f9a" * 16,
                truncated=False,
                error=None,
            ),
            MemoryFile(
                layer="project",
                kind="instructions",
                path="/work/HARE.md",
                size=0,
                sha256=None,
                truncated=False,
                error="not UTF-8 text",
            ),
        )
    ),
]


# ---- one example of every daemon event (core.subscribe) ----

SUMMARY = SessionSummary(
    session_id="s-1",
    workspace="/work",
    llm_name="fake LLM",
    state="idle",
    turns=0,
    last_outcome=None,
    usage=None,
)

DAEMON_EXAMPLES: list[Event] = [
    SessionCreatedEvent(summary=SUMMARY),
    SessionUpdatedEvent(summary=SUMMARY.model_copy(update={"state": "running", "turns": 1})),
    SessionUpdatedEvent(summary=SUMMARY.model_copy(update={"state": "waiting", "turns": 1})),
    SessionClosedEvent(),
]


def test_every_event_type_has_an_example() -> None:
    union = typing.get_args(typing.get_args(Event.__value__)[0])
    assert {type(e) for e in EXAMPLES + SESSION_EXAMPLES + DAEMON_EXAMPLES} == set(union)


def test_daemon_event_types() -> None:
    assert [e.type for e in DAEMON_EXAMPLES] == [
        "session.created",
        "session.updated",
        "session.updated",
        "session.closed",
    ]


def test_session_closed_carries_nothing_but_its_type() -> None:
    assert SessionClosedEvent().model_dump(mode="json") == {"type": "session.closed"}


@pytest.mark.parametrize(
    "event", EXAMPLES + SESSION_EXAMPLES + DAEMON_EXAMPLES, ids=lambda e: e.type
)
def test_event_round_trip(event: Event) -> None:
    assert parse_event(event.model_dump_json()) == event


def test_event_types_match_the_agent_events() -> None:
    # Core translates agent events one to one; a renamed type on either side breaks that.
    assert {e.type for e in EXAMPLES + SESSION_EXAMPLES} == {
        "session.started",
        "session.resumed",
        "memory.loaded",
        "skills.loaded",
        "mcp.loaded",
        "sandbox.changed",
        "turn.started",
        "llm.requested",
        "llm.replied",
        "tool.started",
        "approval.requested",
        "approval.resolved",
        "tool.finished",
        "history.cleared",
        "history.compacted",
        "turn.finished",
        "turn.failed",
        "turn.cancelled",
        "subagent.started",
        "subagent.finished",
    }


def test_llm_replied_wire_format() -> None:
    assert EXAMPLES[2].model_dump(mode="json") == {
        "type": "llm.replied",
        "turn": 1,
        "agent": None,
        "truncated": False,
        "step": 1,
        "stop_reason": "tool_use",
        "text": "Reading it",
        "tool_uses": [{"id": "t1", "name": "read_file", "input": {"path": "README.md"}}],
        "usage": {
            "input_tokens": 296,
            "output_tokens": 48,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "reasoning_tokens": 27,
        },
    }


# ---- the copies of agent types must not drift ----


def test_token_usage_has_the_agent_usage_fields() -> None:
    assert TokenUsage.model_fields.keys() == agent_llm.Usage.model_fields.keys()


def test_cloned_repo_has_the_agent_fields() -> None:
    assert ClonedRepo.model_fields.keys() == agent_events.ClonedRepo.model_fields.keys()


def test_stop_reason_has_the_agent_values() -> None:
    assert typing.get_args(StopReason.__value__) == typing.get_args(agent_llm.StopReason.__value__)


def test_subagent_types_have_the_agent_values() -> None:
    assert typing.get_args(RoleName.__value__) == typing.get_args(
        agent_subagents.RoleName.__value__
    )
    assert typing.get_args(SubagentOutcome.__value__) == typing.get_args(
        agent_events.SubagentOutcome.__value__
    )
    assert AGENT_PATH == agent_events.AGENT_PATH


@pytest.mark.parametrize("path", ["0", "1.", "x", ""])
def test_an_event_s_agent_is_a_path(path: str) -> None:
    with pytest.raises(ValidationError, match="pattern"):
        TurnStartedEvent(turn=1, agent=path, text="hi")


# ---- tool.finished carries a preview, never the whole result ----


def test_tool_finished_accepts_a_truncated_preview() -> None:
    preview = "x" * PREVIEW_MAX_CHARS
    event = ToolFinishedEvent.model_validate(
        _finished(preview=preview, content_chars=1_000_000, truncated=True)
    )
    assert event.truncated


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"preview": "x" * (PREVIEW_MAX_CHARS + 1)}, id="preview-too-long"),
        pytest.param({"content_chars": 3}, id="preview-longer-than-content"),
        pytest.param({"content_chars": 50}, id="shorter-but-not-marked-truncated"),
        pytest.param({"truncated": True}, id="marked-truncated-but-whole"),
        pytest.param({"duration_ms": -1}, id="negative-duration"),
    ],
)
def test_tool_finished_rejects_inconsistent_preview(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ToolFinishedEvent.model_validate(_finished(**overrides))


# ---- parse_event rejects ----


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param('{"turn": 1, "text": "hi"}', id="missing-type"),
        pytest.param('{"type": "core.started", "turn": 1}', id="removed-type"),
        pytest.param('{"type": "turn.started", "turn": 0, "text": "hi"}', id="turn-zero"),
        pytest.param('{"type": "turn.started", "turn": "1", "text": "hi"}', id="string-turn"),
        pytest.param('{"type": "turn.started", "turn": 1, "text": "hi", "x": 0}', id="extra-field"),
        pytest.param('{"type": "llm.requested", "turn": 1, "step": 0}', id="step-zero"),
        pytest.param(
            '{"type": "llm.replied", "turn": 1, "step": 1, "stop_reason": "stop", "text": ""}',
            id="unknown-stop-reason",
        ),
        pytest.param(
            '{"type": "tool.started", "turn": 1, "call": {"id": "", "name": "x", "input": {}}}',
            id="empty-call-id",
        ),
    ],
)
def test_parse_event_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_event(raw)


# ---- the notification that carries an event ----


def _notification(event: Event, seq: int = 7) -> EventNotification:
    return EventNotification(
        jsonrpc="2.0", params=EventParams(session_id="s-1", seq=seq, at=AT, event=event)
    )


def test_event_notification_wire_format() -> None:
    line = _notification(EXAMPLES[3]).model_dump_json()
    assert json.loads(line) == {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {
            "session_id": "s-1",
            "seq": 7,
            "at": "2026-12-09T14:03:12.500000+08:00",
            "event": {
                "type": "tool.started",
                "turn": 1,
                "agent": None,
                "truncated": False,
                "call": {"id": "t1", "name": "read_file", "input": {"path": "README.md"}},
            },
        },
    }
    assert EVENT_METHOD == "event"


def test_event_notification_has_no_id() -> None:
    # Without an id it is a notification: the client must not answer it.
    assert "id" not in json.loads(_notification(EXAMPLES[0]).model_dump_json())


@pytest.mark.parametrize(
    ("params", "why"),
    [
        ({"seq": 0}, "seq-zero"),
        ({"session_id": ""}, "empty-session-id"),
        ({"at": "2026-12-09T14:03:12"}, "naive-datetime"),
    ],
)
def test_event_params_rejects_invalid(params: dict[str, object], why: str) -> None:
    good = json.loads(_notification(EXAMPLES[0]).model_dump_json())
    good["params"] |= params
    with pytest.raises(ValidationError):
        parse_server_line(json.dumps(good))


@pytest.mark.parametrize("event", DAEMON_EXAMPLES[:2], ids=lambda e: e.type)
def test_event_params_session_id_matches_the_summary(event: Event) -> None:
    assert _notification(event).params.session_id == "s-1"
    with pytest.raises(ValidationError, match="summary"):
        EventParams(session_id="s-2", seq=1, at=AT, event=event)


def test_session_closed_names_its_session_in_params() -> None:
    assert _notification(SessionClosedEvent()).params.session_id == "s-1"


# ---- parse_server_line: what the client does with every line it reads ----


def test_parse_server_line_returns_an_event() -> None:
    sent = _notification(EXAMPLES[4])
    got = parse_server_line(sent.model_dump_json())
    assert isinstance(got, EventNotification)
    assert got == sent
    assert got.params.at.utcoffset() == timedelta(hours=8)


def test_parse_server_line_returns_a_success() -> None:
    got = parse_server_line('{"jsonrpc": "2.0", "id": 3, "result": {"turn": 1}}')
    assert isinstance(got, JsonRpcSuccess)
    assert got.id == 3


def test_parse_server_line_returns_an_error() -> None:
    line = make_error(5, SESSION_NOT_FOUND, "Session not found").model_dump_json()
    assert isinstance(parse_server_line(line), JsonRpcError)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param('{"jsonrpc": "2.0", "method": "core.ping"}', id="other-notification"),
        pytest.param('{"jsonrpc": "2.0", "id": 1, "method": "event", "params": {}}', id="request"),
        pytest.param("not json", id="not-json"),
    ],
)
def test_parse_server_line_rejects_what_a_server_never_sends(raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_server_line(raw)


def test_event_union_schema_is_discriminated() -> None:
    assert event_adapter.json_schema()["discriminator"]["propertyName"] == "type"


def test_datetime_in_utc_is_also_aware() -> None:
    sent = EventNotification(
        jsonrpc="2.0",
        params=EventParams(session_id="s-1", seq=1, at=datetime.now(UTC), event=EXAMPLES[0]),
    )
    assert parse_server_line(sent.model_dump_json()) == sent

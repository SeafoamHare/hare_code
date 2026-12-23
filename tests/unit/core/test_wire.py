"""to_wire: every agent event has a wire form, and the wire form is what a client may rely on."""

import json
import typing
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue

from hare_code.agent.events import (
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    HistoryCleared,
    HistoryCompacted,
    LLMReplied,
    LLMRequested,
    McpLoaded,
    McpServer,
    MemoryLoaded,
    MemorySource,
    Record,
    SandboxChanged,
    SessionResumed,
    SessionStarted,
    SkillsLoaded,
    SkillSource,
    SubagentFinished,
    SubagentStarted,
    ToolFinished,
    ToolStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    TurnStarted,
)
from hare_code.agent.llm import Usage
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock, assistant
from hare_code.core.wire import event_line, to_wire, wire_event, wire_usage
from hare_code.protocol import events as wire
from hare_code.protocol.events import PREVIEW_MAX_CHARS, EventNotification, parse_server_line
from hare_code.protocol.transport import MAX_LINE_BYTES

AT = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
CALL = ToolUseBlock(id="t1", name="read_file", input={"path": "README.md", "limit": 3})
USAGE = Usage(input_tokens=296, output_tokens=48, reasoning_tokens=27)


def finished(content: str, *, is_error: bool = False) -> ToolFinished:
    return ToolFinished(
        turn=1,
        name="read_file",
        result=ToolResultBlock(tool_use_id="t1", content=content, is_error=is_error),
        duration_ms=12,
    )


ONE_OF_EACH: list[AgentEvent] = [
    TurnStarted(turn=1, text="How many lines?"),
    LLMRequested(turn=1, step=1),
    LLMReplied(
        turn=1, step=1, message=assistant("Reading", CALL), stop_reason="tool_use", usage=USAGE
    ),
    ToolStarted(turn=1, call=CALL),
    ApprovalRequested(
        turn=1, call_id="t1", tool="bash", command="ls", description="List", warnings=("w",)
    ),
    ApprovalResolved(turn=1, call_id="t1", decision="allow_session", by="c2"),
    finished("     1\ta"),
    TurnFinished(turn=1, steps=2, usage=USAGE),
    TurnFailed(turn=2, error="MaxStepsExceededError: no final answer after 20 LLM calls"),
    TurnCancelled(turn=3),
    HistoryCleared(turn=4, call_ids=("t1", "t2", "t3"), chars_saved=96000),
    HistoryCompacted(
        turn=4,
        summary="## Goal\nsecret plans",
        kept_from=6,
        turns_summarized=2,
        tokens_before=99000,
        tokens_after=9000,
        usage=USAGE,
        focus="the names",
    ),
    HistoryCompacted(
        turn=5,
        summary=None,
        error="RuntimeError: 503",
        kept_from=8,
        turns_summarized=3,
        tokens_before=99000,
    ),
    SubagentStarted(
        turn=6,
        id="1",
        call_id="t9",
        role="executor",
        description="Add the agent tool",
        prompt="Add agent/tools/agent.py as docs/design/subagents.md 4.1 says.",
        background=False,
        tools=("read_file", "write_file", "agent"),
    ),
    SubagentFinished(
        turn=1,
        agent="1",
        id="1.1",
        outcome="finished",
        result="No findings.",
        steps=4,
        usage=USAGE,
    ),
]


SETTINGS = dict[str, typing.Any](
    session_id="s-1a2b3c4d",
    workspace="/work",
    llm="nim",
    model="z-ai/glm-5.3-flash",
    bash="ask",
    write="off",
    max_steps=20,
    task_list="20261216-101530-s-1a2b3c4d",
    subagents=True,
    repo={
        "url": "https://github.com/octocat/Hello-World.git",
        "ref": None,
        "commit": "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d",
    },
    owner="amy",
)
SESSION_EVENTS: list[AgentEvent] = [
    SessionStarted.model_validate(SETTINGS),
    SessionResumed.model_validate(SETTINGS),
]

LOADED = MemoryLoaded(
    sources=(
        MemorySource(
            layer="global",
            kind="instructions",
            path="~/.hare/HARE.md",
            size=12,
            sha256="a" * 64,
            truncated=True,
            error=None,
        ),
        MemorySource(
            layer="project",
            kind="instructions",
            path="/work/HARE.md",
            size=0,
            sha256=None,
            truncated=False,
            error="not UTF-8 text",
        ),
    )
)


SKILLS = SkillsLoaded(
    sources=(
        SkillSource(
            layer="project",
            name="release",
            path="/work/.hare/skills/release/SKILL.md",
            status="listed",
            size=140,
            sha256="b" * 64,
            error=None,
        ),
        SkillSource(
            layer="global",
            name="broken",
            path="~/.hare/skills/broken/SKILL.md",
            status="error",
            size=9,
            sha256="c" * 64,
            error="description is missing",
        ),
    )
)


SANDBOX = SandboxChanged(state="stopped", detail="idle for 15 minutes")

MCP = McpLoaded(
    servers=(
        McpServer(
            name="github",
            status="ready",
            protocol_version="2025-11-25",
            server="github-mcp 1.2.0",
            tools=("mcp__github__search_code",),
            skipped=("delete_repository: turned off in the MCP config",),
            error=None,
        ),
        McpServer(
            name="slack",
            status="error",
            protocol_version=None,
            server=None,
            tools=(),
            skipped=(),
            error="MCP server slack: command not found: slack-mcp",
        ),
    )
)


def test_every_agent_event_type_is_covered() -> None:
    union = typing.get_args(typing.get_args(AgentEvent.__value__)[0])
    assert {type(e) for e in [*ONE_OF_EACH, *SESSION_EVENTS, LOADED, SKILLS, MCP, SANDBOX]} == set(
        union
    )


def test_mcp_loaded_carries_every_server_field_for_field() -> None:
    assert wire_event(SANDBOX).model_dump() == SANDBOX.model_dump()
    got = wire_event(MCP)
    assert isinstance(got, wire.McpLoadedEvent)
    assert got.model_dump() == MCP.model_dump()


def test_skills_loaded_carries_every_source_field_for_field() -> None:
    got = wire_event(SKILLS)
    assert isinstance(got, wire.SkillsLoadedEvent)
    assert got.model_dump() == SKILLS.model_dump()


def test_memory_loaded_carries_every_source_field_for_field() -> None:
    got = wire_event(LOADED)
    assert isinstance(got, wire.MemoryLoadedEvent)
    assert got.model_dump() == LOADED.model_dump()


@pytest.mark.parametrize("event", SESSION_EVENTS, ids=lambda e: e.type)
def test_session_events_carry_the_settings_but_not_the_id(event: AgentEvent) -> None:
    """The id is the notification's own session_id."""
    got = wire_event(event)
    assert got.type == event.type
    assert got.model_dump(exclude={"type"}) == {
        key: value for key, value in SETTINGS.items() if key != "session_id"
    }


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_the_wire_event_keeps_the_type_and_turn(event: AgentEvent) -> None:
    got = wire_event(event)
    assert (got.type, got.turn) == (event.type, event.turn)  # type: ignore[union-attr]


def test_plain_events_carry_over_field_for_field() -> None:
    assert wire_event(ONE_OF_EACH[0]) == wire.TurnStartedEvent(turn=1, text="How many lines?")
    assert wire_event(ONE_OF_EACH[1]) == wire.LLMRequestedEvent(turn=1, step=1)
    assert wire_event(ONE_OF_EACH[4]) == wire.ApprovalRequestedEvent(
        turn=1, call_id="t1", tool="bash", command="ls", description="List", warnings=("w",)
    )
    assert wire_event(ONE_OF_EACH[5]) == wire.ApprovalResolvedEvent(
        turn=1, call_id="t1", decision="allow_session", by="c2", reason=None
    )
    assert wire_event(ONE_OF_EACH[8]) == wire.TurnFailedEvent(
        turn=2, error="MaxStepsExceededError: no final answer after 20 LLM calls"
    )
    assert wire_event(ONE_OF_EACH[9]) == wire.TurnCancelledEvent(turn=3)


def test_history_cleared_says_how_many_not_which() -> None:
    assert wire_event(ONE_OF_EACH[10]) == wire.HistoryClearedEvent(
        turn=4, results=3, chars_saved=96000
    )


def test_a_reply_is_flattened_to_text_and_tool_calls() -> None:
    reply = LLMReplied(
        turn=1,
        step=2,
        message=assistant("Reading ", CALL, "both"),
        stop_reason="max_tokens",
        usage=USAGE,
    )

    assert wire_event(reply) == wire.LLMRepliedEvent(
        turn=1,
        step=2,
        stop_reason="max_tokens",
        text="Reading both",  # the text blocks joined, as the terminal shows them
        tool_uses=(
            wire.ToolCall(id="t1", name="read_file", input={"path": "README.md", "limit": 3}),
        ),
        usage=wire.TokenUsage(input_tokens=296, output_tokens=48, reasoning_tokens=27),
    )


def test_usage_carries_every_count_and_none_stays_none() -> None:
    full = Usage(
        input_tokens=1,
        output_tokens=2,
        cache_read_tokens=3,
        cache_write_tokens=4,
        reasoning_tokens=5,
    )
    got = wire_event(TurnFinished(turn=1, steps=1, usage=full))
    assert got.usage is not None  # type: ignore[union-attr]
    assert got.usage.model_dump() == full.model_dump()  # type: ignore[union-attr]
    assert wire_event(TurnFinished(turn=1, steps=1)).usage is None  # type: ignore[union-attr]


def test_a_started_tool_shows_its_call() -> None:
    assert wire_event(ToolStarted(turn=1, call=CALL)) == wire.ToolStartedEvent(
        turn=1,
        call=wire.ToolCall(id="t1", name="read_file", input={"path": "README.md", "limit": 3}),
    )


def test_a_short_tool_result_is_sent_whole() -> None:
    got = wire_event(finished("     1\ta", is_error=True))

    assert got == wire.ToolFinishedEvent(
        turn=1,
        tool_use_id="t1",
        name="read_file",
        is_error=True,
        preview="     1\ta",
        content_chars=8,
        truncated=False,
        duration_ms=12,
    )


@pytest.mark.parametrize("extra", [1, 100_000])
def test_a_long_tool_result_is_cut_to_a_preview(extra: int) -> None:
    content = "x" * (PREVIEW_MAX_CHARS + extra)

    got = wire_event(finished(content))

    assert isinstance(got, wire.ToolFinishedEvent)
    assert got.preview == content[:PREVIEW_MAX_CHARS]
    assert (got.content_chars, got.truncated) == (len(content), True)


def test_a_result_of_exactly_the_preview_size_is_not_truncated() -> None:
    got = wire_event(finished("x" * PREVIEW_MAX_CHARS))
    assert not got.truncated  # type: ignore[union-attr]


def test_to_wire_keeps_seq_and_time_and_names_the_session() -> None:
    record = Record(seq=7, at=AT, event=ONE_OF_EACH[3])

    params = to_wire(record, session_id="s-1")

    assert (params.session_id, params.seq, params.at) == ("s-1", 7, AT)
    assert params.event == wire_event(record.event)


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_what_to_wire_makes_is_a_line_a_client_can_read(event: AgentEvent) -> None:
    sent = EventNotification(
        jsonrpc="2.0", params=to_wire(Record(seq=1, at=AT, event=event), "s-1")
    )

    line = sent.model_dump_json()

    assert parse_server_line(line) == sent
    assert "\n" not in line
    assert json.loads(line)["method"] == "event"


# ---- event_line: never a line the client could not read ----


def params_of(event: AgentEvent) -> wire.EventParams:
    return to_wire(Record(seq=7, at=AT, event=event), "s-1")


def read_back(line: bytes | None) -> wire.EventParams:
    assert line is not None
    assert len(line) + 1 <= MAX_LINE_BYTES  # + 1: the newline counts
    sent = parse_server_line(line)
    assert isinstance(sent, EventNotification)
    return sent.params


def replied(*parts: ToolUseBlock | str) -> LLMReplied:
    return LLMReplied(turn=1, step=1, message=assistant(*parts), stop_reason="tool_use")


def call(id: str = "t1", **input: JsonValue) -> ToolUseBlock:
    return ToolUseBlock(id=id, name="write_file", input=input)


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_an_event_that_fits_is_sent_as_it_is(event: AgentEvent) -> None:
    params = params_of(event)
    assert read_back(event_line(params)) == params


def test_the_longest_line_that_fits_is_not_cut() -> None:
    empty = event_line(params_of(TurnStarted(turn=1, text="")))
    assert empty is not None
    room = MAX_LINE_BYTES - 1 - len(empty)

    fits = read_back(event_line(params_of(TurnStarted(turn=1, text="x" * room)))).event
    over = read_back(event_line(params_of(TurnStarted(turn=1, text="x" * (room + 1))))).event

    assert fits == wire.TurnStartedEvent(turn=1, text="x" * room)
    assert isinstance(over, wire.TurnStartedEvent)
    assert over.truncated


# A character is 1 byte, 3 or 4 in UTF-8, or 6 when JSON escapes it (\u0001).
@pytest.mark.parametrize(
    "char", ["x", "字", "🐇", "\x01"], ids=["ascii", "cjk", "emoji", "escaped"]
)
def test_long_text_keeps_its_start_and_says_it_was_cut(char: str) -> None:
    text = char * MAX_LINE_BYTES

    started = read_back(event_line(params_of(TurnStarted(turn=3, text=text))))
    failed = read_back(event_line(params_of(TurnFailed(turn=3, error=text)))).event
    reply = read_back(event_line(params_of(replied(text)))).event

    assert (started.session_id, started.seq, started.at) == ("s-1", 7, AT)
    assert isinstance(started.event, wire.TurnStartedEvent)
    assert isinstance(failed, wire.TurnFailedEvent)
    assert isinstance(reply, wire.LLMRepliedEvent)
    for kept, cut in (
        (started.event.text, started.event.truncated),
        (failed.error, failed.truncated),
        (reply.text, reply.truncated),
    ):
        assert cut
        assert kept and text.startswith(kept)


@pytest.mark.parametrize(
    "big",
    [
        call(path="a.txt", content="x" * MAX_LINE_BYTES),
        call(edits=[{"old": "x" * 5000, "new": "y" * 5000} for _ in range(200)]),
        call(numbers=list(range(300_000))),  # no string to cut: the input goes
        ToolUseBlock(id="t1", name="write_file", input={"k" * MAX_LINE_BYTES: 1}),
    ],
    ids=["one-string", "many-strings", "no-strings", "long-key"],
)
def test_a_large_tool_call_still_says_which_call_it_is(big: ToolUseBlock) -> None:
    started = read_back(event_line(params_of(ToolStarted(turn=1, call=big)))).event
    reply = read_back(event_line(params_of(replied("Writing", big, call("t2"))))).event

    assert isinstance(started, wire.ToolStartedEvent)
    assert isinstance(reply, wire.LLMRepliedEvent)
    assert started.truncated and reply.truncated
    assert (started.call.id, started.call.name) == ("t1", "write_file")
    assert [c.id for c in reply.tool_uses] == ["t1", "t2"]
    assert reply.text == "Writing"


def test_cutting_a_tool_call_keeps_its_short_arguments() -> None:
    big = call(path="a.txt", content="x" * MAX_LINE_BYTES)
    started = read_back(event_line(params_of(ToolStarted(turn=1, call=big)))).event
    assert isinstance(started, wire.ToolStartedEvent)
    assert started.call.input["path"] == "a.txt"


def test_an_event_that_cannot_be_cut_to_fit_gives_no_line() -> None:
    # An id pairs a call with its result, so it is never cut.
    assert event_line(params_of(ToolStarted(turn=1, call=call("t" * MAX_LINE_BYTES)))) is None


def test_a_long_diff_is_cut_and_says_so() -> None:
    asked = ApprovalRequested(
        turn=1,
        call_id="t1",
        tool="write_file",
        command="write a.py",
        description="d",
        diff="+" + "x" * MAX_LINE_BYTES,
    )
    event = read_back(event_line(params_of(asked))).event
    assert isinstance(event, wire.ApprovalRequestedEvent)
    assert event.truncated
    assert event.command == "write a.py"
    assert event.diff and asked.diff and asked.diff.startswith(event.diff)


def test_history_compacted_sends_the_summarys_length_not_the_summary() -> None:
    assert wire_event(ONE_OF_EACH[11]) == wire.HistoryCompactedEvent(
        turn=4,
        summary_chars=len("## Goal\nsecret plans"),
        turns_summarized=2,
        tokens_before=99000,
        tokens_after=9000,
        usage=wire_usage(USAGE),
        focus="the names",
    )
    assert "secret plans" not in wire_event(ONE_OF_EACH[11]).model_dump_json()
    assert wire_event(ONE_OF_EACH[12]) == wire.HistoryCompactedEvent(
        turn=5,
        summary_chars=None,
        error="RuntimeError: 503",
        turns_summarized=3,
        tokens_before=99000,
    )


def test_a_compaction_between_turns_has_no_turn() -> None:
    cleared = HistoryCleared(turn=None, call_ids=("t1",), chars_saved=900)
    compacted = HistoryCompacted(
        turn=None,
        summary="S",
        kept_from=2,
        turns_summarized=1,
        tokens_before=50,
        tokens_after=20,
    )
    assert wire_event(cleared) == wire.HistoryClearedEvent(turn=None, results=1, chars_saved=900)
    assert wire_event(compacted) == wire.HistoryCompactedEvent(
        turn=None, summary_chars=1, turns_summarized=1, tokens_before=50, tokens_after=20
    )


# ---- subagents: their events say whose they are ----


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: e.type)
def test_a_subagent_s_event_keeps_its_agent(event: AgentEvent) -> None:
    tagged = event.model_copy(update={"agent": "2.1"})
    assert wire_event(tagged).agent == "2.1"  # type: ignore[union-attr]
    assert wire_event(tagged).model_dump(exclude={"agent"}) == wire_event(event).model_dump(
        exclude={"agent"}
    )


def test_the_root_s_events_name_no_agent() -> None:
    assert all(wire_event(e).agent is None for e in ONE_OF_EACH[:-1])  # type: ignore[union-attr]


def test_subagent_events_carry_over_field_for_field() -> None:
    assert wire_event(ONE_OF_EACH[-2]) == wire.SubagentStartedEvent(
        turn=6,
        id="1",
        call_id="t9",
        role="executor",
        description="Add the agent tool",
        prompt="Add agent/tools/agent.py as docs/design/subagents.md 4.1 says.",
        background=False,
        tools=("read_file", "write_file", "agent"),
    )
    assert wire_event(ONE_OF_EACH[-1]) == wire.SubagentFinishedEvent(
        turn=1,
        agent="1",
        id="1.1",
        outcome="finished",
        result="No findings.",
        steps=4,
        usage=wire_usage(USAGE),
    )


def test_a_long_prompt_or_result_is_cut_and_says_so() -> None:
    text = "x" * MAX_LINE_BYTES
    started = ONE_OF_EACH[-2].model_copy(update={"prompt": text})
    finished = ONE_OF_EACH[-1].model_copy(update={"result": text})

    sent = read_back(event_line(params_of(started))).event
    got = read_back(event_line(params_of(finished))).event

    assert isinstance(sent, wire.SubagentStartedEvent)
    assert isinstance(got, wire.SubagentFinishedEvent)
    assert sent.truncated and got.truncated
    assert sent.prompt and text.startswith(sent.prompt)
    assert got.result and text.startswith(got.result)
    assert (sent.id, sent.call_id, got.id, got.outcome) == ("1", "t9", "1.1", "finished")

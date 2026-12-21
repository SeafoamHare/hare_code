"""Per-method params and results, and how they fit inside the JSON-RPC envelope."""

import pytest
from pydantic import BaseModel, ValidationError

from hare_code.protocol.commands import (
    METHODS,
    PLANNED_METHODS,
    CoreSubscribeCommand,
    CoreSubscribedResult,
    CoreUnsubscribeCommand,
    EmptyResult,
    PingCommand,
    PongResult,
    SessionCloseCommand,
    SessionCompactCommand,
    SessionCompactResult,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionSubscribeCommand,
    SessionUnsubscribeCommand,
    SubscribedResult,
    TurnCancelCommand,
    TurnCancelResult,
    TurnStartCommand,
    TurnStartResult,
)
from hare_code.protocol.envelope import JsonRpcRequest, JsonRpcSuccess, parse_response

SUMMARY = {
    "session_id": "s-1",
    "workspace": "/work",
    "llm_name": "fake LLM",
    "state": "running",
    "turns": 1,
    "last_outcome": None,
    "usage": None,
}

# ---- PingCommand ----


def test_ping_method_name() -> None:
    assert PingCommand.METHOD == "core.ping"


def test_ping_method_is_not_serialized() -> None:
    # The method name travels once, in the envelope's `method`, never inside params.
    assert PingCommand().model_dump(mode="json") == {}


def test_ping_accepts_omitted_params() -> None:
    req = JsonRpcRequest.model_validate_json('{"jsonrpc": "2.0", "id": 1, "method": "core.ping"}')
    assert PingCommand.model_validate(req.params) == PingCommand()


def test_ping_rejects_unknown_params() -> None:
    # The envelope is valid; only the params are wrong -> the agent answers INVALID_PARAMS.
    req = JsonRpcRequest.model_validate_json(
        '{"jsonrpc": "2.0", "id": 1, "method": "core.ping", "params": {"force": true}}'
    )
    with pytest.raises(ValidationError):
        PingCommand.model_validate(req.params)


def test_ping_rejects_positional_params() -> None:
    req = JsonRpcRequest.model_validate_json(
        '{"jsonrpc": "2.0", "id": 1, "method": "core.ping", "params": []}'
    )
    with pytest.raises(ValidationError):
        PingCommand.model_validate(req.params)


# ---- PongResult ----


def test_pong_wire_format() -> None:
    pong = PongResult(server_version="0.0.1", uptime_ms=1500)
    assert pong.model_dump(mode="json") == {"server_version": "0.0.1", "uptime_ms": 1500}


def test_pong_round_trip_through_envelope() -> None:
    sent = PongResult(server_version="0.0.1", uptime_ms=1500)
    line = JsonRpcSuccess(
        jsonrpc="2.0", id=1, result=sent.model_dump(mode="json")
    ).model_dump_json()

    resp = parse_response(line)

    assert isinstance(resp, JsonRpcSuccess)
    assert PongResult.model_validate(resp.result) == sent


def test_pong_accepts_zero_uptime() -> None:
    # A freshly started agent.
    assert PongResult(server_version="0.0.1", uptime_ms=0).uptime_ms == 0


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"server_version": "0.0.1", "uptime_ms": -1}, id="negative-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": True}, id="bool-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": "1500"}, id="string-uptime"),
        pytest.param({"server_version": "0.0.1", "uptime_ms": 1500.0}, id="float-uptime"),
        pytest.param({"uptime_ms": 1500}, id="missing-version"),
        pytest.param(
            {"server_version": "0.0.1", "uptime_ms": 1500, "received_at": "2026-12-03T00:00:00Z"},
            id="unknown-field",
        ),
    ],
)
def test_pong_rejects_invalid_result(result: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PongResult.model_validate(result)


def test_pong_is_immutable() -> None:
    pong = PongResult(server_version="0.0.1", uptime_ms=1500)
    with pytest.raises(ValidationError):
        pong.uptime_ms = 0


# ---- S2 commands ----


def test_registries_are_disjoint_and_keyed_by_method() -> None:
    # A method is either served (METHODS) or only defined so far (PLANNED_METHODS).
    assert METHODS.keys().isdisjoint(PLANNED_METHODS.keys())
    for registry in (METHODS, PLANNED_METHODS):
        for method, (params_model, _) in registry.items():
            assert method == params_model.METHOD  # type: ignore[attr-defined]


def test_s2_method_names() -> None:
    assert set(METHODS) == {
        "core.ping",
        "core.subscribe",
        "core.unsubscribe",
        "session.create",
        "session.resume",
        "session.subscribe",
        "session.unsubscribe",
        "session.close",
        "session.compact",
        "turn.start",
        "turn.cancel",
        "tool.approve",
    }
    assert PLANNED_METHODS == {}  # every S2 method is served


def test_session_create_defaults() -> None:
    command = SessionCreateCommand.model_validate({"workspace": "/work"})
    assert command.model_dump(mode="json") == {
        "workspace": "/work",
        "repo": None,
        "llm": "echo",
        "model": None,
        "max_steps": None,
        "record": True,
        "bash": None,
        "write": None,
    }


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({}, id="missing-workspace"),
        pytest.param({"workspace": ""}, id="empty-workspace"),
        pytest.param({"workspace": "/w", "llm": "openai"}, id="unknown-llm"),
        pytest.param({"workspace": "/w", "model": ""}, id="empty-model"),
        pytest.param({"workspace": "/w", "max_steps": 0}, id="zero-max-steps"),
        pytest.param({"workspace": "/w", "api_key": "k"}, id="api-key-is-never-sent"),
        pytest.param(
            {"workspace": "/w", "repo": {"url": "https://h/r.git"}}, id="workspace-and-repo"
        ),
        pytest.param({"repo": {"url": ""}}, id="empty-repo-url"),
        pytest.param({"repo": {"url": "https://h/r.git", "ref": ""}}, id="empty-ref"),
        pytest.param({"repo": {"url": "https://h/r.git", "depth": 1}}, id="unknown-repo-field"),
    ],
)
def test_session_create_rejects_invalid(params: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SessionCreateCommand.model_validate(params)


def test_session_create_with_a_repo_instead_of_a_workspace() -> None:
    command = SessionCreateCommand.model_validate(
        {"repo": {"url": "https://github.com/octocat/Hello-World.git", "ref": "v1"}}
    )
    assert command.workspace is None
    assert command.repo is not None
    assert (command.repo.url, command.repo.ref) == (
        "https://github.com/octocat/Hello-World.git",
        "v1",
    )
    # The rules of what may be cloned are hare-core's (core.workspaces), not the schema's.
    assert SessionCreateCommand.model_validate({"repo": {"url": "file:///etc"}}).repo


@pytest.mark.parametrize(
    "model",
    [SessionSubscribeCommand, SessionUnsubscribeCommand, SessionCloseCommand, TurnCancelCommand],
)
def test_session_id_commands(model: type[BaseModel]) -> None:
    assert model.model_validate({"session_id": "s-1"}).session_id == "s-1"  # type: ignore[attr-defined]
    for bad in ({}, {"session_id": ""}, {"session_id": 1}):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


def test_session_subscribe_sends_only_new_events_by_default() -> None:
    command = SessionSubscribeCommand.model_validate({"session_id": "s-1"})
    assert command.model_dump() == {"session_id": "s-1", "since_seq": None}


@pytest.mark.parametrize("since_seq", [0, 12])
def test_session_subscribe_accepts_since_seq(since_seq: int) -> None:
    command = SessionSubscribeCommand(session_id="s-1", since_seq=since_seq)
    assert command.since_seq == since_seq


@pytest.mark.parametrize("since_seq", [-1, "3", 1.5])
def test_session_subscribe_rejects_invalid_since_seq(since_seq: object) -> None:
    with pytest.raises(ValidationError):
        SessionSubscribeCommand.model_validate({"session_id": "s-1", "since_seq": since_seq})


@pytest.mark.parametrize("model", [CoreSubscribeCommand, CoreUnsubscribeCommand])
def test_core_subscription_commands_take_no_params(model: type[BaseModel]) -> None:
    assert model.model_validate({}).model_dump() == {}
    with pytest.raises(ValidationError):
        model.model_validate({"session_id": "s-1"})


def test_turn_start_keeps_the_text_as_typed() -> None:
    command = TurnStartCommand(session_id="s-1", text="  README?\n")
    assert command.text == "  README?\n"


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_turn_start_rejects_blank_text(text: str) -> None:
    with pytest.raises(ValidationError):
        TurnStartCommand(session_id="s-1", text=text)


@pytest.mark.parametrize(
    ("model", "result"),
    [
        (
            SessionCreatedResult,
            {
                "session_id": "s-1",
                "workspace": "/work",
                "llm_name": "fake LLM",
                "session_file": None,
                "opened_seq": 1,
            },
        ),
        (SubscribedResult, {"last_seq": 0, "turn_running": False, "replay_from": None}),
        (SubscribedResult, {"last_seq": 12, "turn_running": True, "replay_from": 1}),
        (SubscribedResult, {"last_seq": 12, "turn_running": True, "replay_from": 12}),
        (CoreSubscribedResult, {"last_seq": 0, "sessions": []}),
        (CoreSubscribedResult, {"last_seq": 5, "sessions": [SUMMARY]}),
        (EmptyResult, {}),
        (TurnStartResult, {"turn": 1}),
        (TurnCancelResult, {"cancelled": True}),
    ],
)
def test_s2_result_round_trip(model: type[BaseModel], result: dict[str, object]) -> None:
    assert model.model_validate(result).model_dump(mode="json") == result


@pytest.mark.parametrize(
    ("model", "result"),
    [
        (SubscribedResult, {"last_seq": -1, "turn_running": False, "replay_from": None}),
        (SubscribedResult, {"last_seq": 0, "turn_running": False}),  # replay_from is required
        (SubscribedResult, {"last_seq": 3, "turn_running": False, "replay_from": 0}),
        (SubscribedResult, {"last_seq": 3, "turn_running": False, "replay_from": 4}),
        (CoreSubscribedResult, {"last_seq": -1, "sessions": []}),
        (CoreSubscribedResult, {"last_seq": 5, "sessions": [SUMMARY, SUMMARY]}),
        (CoreSubscribedResult, {"last_seq": 5, "sessions": [SUMMARY | {"turns": 0}]}),
        (TurnStartResult, {"turn": 0}),
        (TurnCancelResult, {"cancelled": "yes"}),
        (EmptyResult, {"ok": True}),
    ],
)
def test_s2_result_rejects_invalid(model: type[BaseModel], result: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(result)


def test_session_compact_focus_is_optional_and_bounded() -> None:
    assert SessionCompactCommand(session_id="s-1").focus is None
    assert SessionCompactCommand(session_id="s-1", focus="the API").focus == "the API"
    with pytest.raises(ValidationError):
        SessionCompactCommand(session_id="s-1", focus="x" * 2001)
    with pytest.raises(ValidationError):
        SessionCompactResult(turns_summarized=0)

"""What a connection over WebSocket may not ask SessionRegistry for
(docs/adr/0010-remote-connections-have-a-permission-cap.md).

Connection.remote stands for the listener: True for WebSocket. The cloner here only makes
the directory a clone would be, so no git runs.
"""

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.events import Record, SessionResumed, SessionStarted
from hare_code.agent.recorder import read_records
from hare_code.config import Config
from hare_code.core.dispatch import RpcError
from hare_code.core.sessions import SessionRegistry
from hare_code.core.workspaces import Cloned, GitCloner, RepoSpec
from hare_code.protocol.commands import (
    EmptyResult,
    SessionCloseCommand,
    SessionCreateCommand,
    SessionCreatedResult,
    SessionResumeCommand,
)
from hare_code.protocol.envelope import INVALID_PARAMS
from hare_code.protocol.events import EventParams

REPO = {"url": "https://example.com/r.git"}


class Connection:
    name = "c1"

    def __init__(self, remote: bool) -> None:
        self.remote = remote

    def follow(self, session_id: str) -> Callable[[Record], None]:
        return lambda record: None

    def send_event(self, params: EventParams) -> None:
        pass

    def add_subscription(self, key: str, unsubscribe: Callable[[], None]) -> None:
        pass

    def drop_subscription(self, key: str) -> bool:
        return False


OVER_WS, OVER_TCP = Connection(remote=True), Connection(remote=False)


class DirectoryCloner(GitCloner):
    """Makes <root>/<session id>/repo and nothing else."""

    async def clone(self, session_id: str, repo: RepoSpec) -> Cloned:
        path = self.home(session_id) / "repo"
        path.mkdir(parents=True)
        return Cloned(path, "0" * 40)


@pytest.fixture
def make_registry(tmp_path: Path) -> Callable[..., SessionRegistry]:
    def make(**settings: Any) -> SessionRegistry:
        config = Config(
            session_dir=tmp_path / "sessions",
            log_dir=None,
            task_dir=None,
            clone_dir=tmp_path / "clones",
            **settings,
        )
        return SessionRegistry(config, cloner=DirectoryCloner(tmp_path / "clones", 5.0))

    return make


@pytest.fixture
async def registry(make_registry: Callable[..., SessionRegistry]) -> AsyncIterator[SessionRegistry]:
    registry = make_registry(bash="allow", write="allow")  # hare-core's own defaults: allow
    yield registry
    await registry.aclose()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


def create(**fields: Any) -> SessionCreateCommand:
    return SessionCreateCommand.model_validate(fields)


def modes(created: SessionCreatedResult) -> tuple[str, str]:
    """bash and write as the session file's last opening records them."""
    assert created.session_file is not None
    openings = [
        r.event
        for r in read_records(Path(created.session_file))
        if isinstance(r.event, SessionStarted | SessionResumed)
    ]
    return openings[-1].bash, openings[-1].write


async def refused(call: Any) -> dict[str, Any]:
    with pytest.raises(RpcError) as caught:
        await call
    assert caught.value.code == INVALID_PARAMS
    assert isinstance(caught.value.data, dict)
    return caught.value.data


async def close(registry: SessionRegistry, session_id: str) -> None:
    result = await registry.close(SessionCloseCommand(session_id=session_id), OVER_TCP)
    assert result == EmptyResult()


# ---- session.create ----


async def test_over_websocket_a_workspace_path_is_refused(
    registry: SessionRegistry, workspace: Path
) -> None:
    data = await refused(registry.create(create(workspace=str(workspace)), OVER_WS))

    assert data["workspace"] == str(workspace)
    assert "give repo, not a path" in data["error"]


async def test_over_tcp_a_workspace_path_is_fine(
    registry: SessionRegistry, workspace: Path
) -> None:
    created = await registry.create(create(workspace=str(workspace)), OVER_TCP)

    assert created.workspace == str(workspace)
    assert modes(created) == ("allow", "allow")  # not capped: hare-core's defaults


@pytest.mark.parametrize("tool", ["bash", "write"])
async def test_asking_for_more_than_the_cap_is_refused(
    registry: SessionRegistry, tmp_path: Path, tool: str
) -> None:
    data = await refused(registry.create(create(repo=REPO, **{tool: "allow"}), OVER_WS))

    assert data[tool] == "allow"
    assert f"HARE_REMOTE_{tool.upper()}_MAX" in data["error"]
    assert not (tmp_path / "clones").exists()  # refused before anything was cloned


async def test_a_default_above_the_cap_is_lowered_to_it(registry: SessionRegistry) -> None:
    created = await registry.create(create(repo=REPO), OVER_WS)

    assert modes(created) == ("ask", "ask")  # HARE_BASH=allow, HARE_WRITE=allow, capped


async def test_less_than_the_cap_is_kept(registry: SessionRegistry) -> None:
    created = await registry.create(create(repo=REPO, bash="off"), OVER_WS)

    assert modes(created) == ("off", "ask")


async def test_a_higher_cap_lets_allow_through(
    make_registry: Callable[..., SessionRegistry],
) -> None:
    registry = make_registry(remote_bash_max="allow")
    try:
        created = await registry.create(create(repo=REPO, bash="allow"), OVER_WS)
    finally:
        await registry.aclose()

    assert modes(created) == ("allow", "ask")


async def test_a_cap_of_off_takes_the_tool_away(
    make_registry: Callable[..., SessionRegistry],
) -> None:
    registry = make_registry(remote_write_max="off")
    try:
        data = await refused(registry.create(create(repo=REPO, write="ask"), OVER_WS))
        created = await registry.create(create(repo=REPO), OVER_WS)
    finally:
        await registry.aclose()

    assert data["write"] == "ask"
    assert modes(created) == ("ask", "off")


# ---- session.resume ----


async def test_a_session_with_a_workspace_path_is_not_resumed_over_websocket(
    registry: SessionRegistry, workspace: Path
) -> None:
    session_id = (await registry.create(create(workspace=str(workspace)), OVER_TCP)).session_id
    await close(registry, session_id)

    data = await refused(registry.resume(SessionResumeCommand(session_id=session_id), OVER_WS))
    resumed = await registry.resume(SessionResumeCommand(session_id=session_id), OVER_TCP)

    assert data["session_id"] == session_id
    assert "resume this one over TCP" in data["error"]
    assert resumed.workspace == str(workspace)


async def test_a_recorded_allow_is_lowered_when_resumed_over_websocket(
    registry: SessionRegistry,
) -> None:
    # Created over TCP with allow, in a clone: a WebSocket client may resume it, capped.
    created = await registry.create(create(repo=REPO, bash="allow", write="allow"), OVER_TCP)
    assert modes(created) == ("allow", "allow")
    await close(registry, created.session_id)

    resumed = await registry.resume(SessionResumeCommand(session_id=created.session_id), OVER_WS)

    assert resumed.workspace == created.workspace
    assert modes(resumed) == ("ask", "ask")


async def test_asking_for_more_on_resume_is_refused(registry: SessionRegistry) -> None:
    session_id = (await registry.create(create(repo=REPO), OVER_WS)).session_id
    await close(registry, session_id)

    data = await refused(
        registry.resume(SessionResumeCommand(session_id=session_id, bash="allow"), OVER_WS)
    )

    assert data["bash"] == "allow"


async def test_a_workspace_that_escapes_the_clone_dir_is_not_resumed(
    registry: SessionRegistry, tmp_path: Path
) -> None:
    created = await registry.create(create(repo=REPO), OVER_WS)
    await close(registry, created.session_id)
    # The clone replaced by a link to somewhere else.
    workspace = Path(created.workspace)
    workspace.rmdir()
    (tmp_path / "elsewhere").mkdir()
    workspace.symlink_to(tmp_path / "elsewhere")

    data = await refused(
        registry.resume(SessionResumeCommand(session_id=created.session_id), OVER_WS)
    )

    assert "resume this one over TCP" in data["error"]

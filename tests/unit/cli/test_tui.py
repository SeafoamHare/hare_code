"""`hare tui` as a command: its flags, and what it does with the app's outcome.

The app itself is tested against a real hare-core in tests/integration/test_tui_*.py.
"""

from pathlib import Path

import pytest

from hare_code.cli.commands import tui
from hare_code.cli.main import main
from hare_code.protocol.commands import RepoSource, SessionCreateCommand
from hare_code.protocol.transport import WsEndpoint


class FakeApp:
    """Stands in for ScrollbackTui: remembers how it was made, ends as told."""

    made: list["FakeApp"]
    ending: tuple[int, str | None] = (0, None)

    def __init__(
        self,
        host: str,
        port: int,
        new_session: SessionCreateCommand,
        *,
        timeout: float,
        ws: WsEndpoint | None = None,
        create_timeout: float | None = None,
    ) -> None:
        self.host, self.port, self.new_session, self.timeout = host, port, new_session, timeout
        self.ws = ws
        self.create_timeout = create_timeout
        self.return_code: int | None = None
        self.failure: str | None = None
        FakeApp.made.append(self)

    def run(self) -> None:
        self.return_code, self.failure = FakeApp.ending


@pytest.fixture
def app(home: Path, monkeypatch: pytest.MonkeyPatch) -> type[FakeApp]:
    FakeApp.made, FakeApp.ending = [], (0, None)
    monkeypatch.setattr(tui, "ScrollbackTui", FakeApp)
    return FakeApp


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["tui", "--max-steps", "0"], "--max-steps 0: must be at least 1"),
        (["tui", "--port", "0"], "the port the agent listens on, not 0"),
        (["tui", "--timeout", "0"], "--timeout 0"),
        (["tui", "--url", "ws://127.0.0.1:7438", "--port", "7500"], "not both"),
        (["tui", "--url", "ws://10.0.0.5:7438"], "only reach a loopback address"),
        (["tui", "--url", "http://127.0.0.1:7438"], "must start with ws://"),
        (["tui", "--token-file", "token"], "--token-file: only with --url"),
        (["tui", "--ca-file", "ca.pem"], "--ca-file: only with --url"),
        (["tui", "--url", "ws://127.0.0.1:7438", "--ca-file", "ca.pem"], "only with a wss://"),
        (["tui", "--url", "wss://hare.local", "--ca-file", "missing.pem"], "no such file"),
        (["tui", "--url", "wss://hare.local", "--token-file", "missing"], "cannot read it"),
        (["tui", "--ref", "v1"], "--ref picks what --repo checks out: give --repo too"),
        (["tui", "--repo", "https://example.com/r.git", "--workspace", "."], "drop --workspace"),
    ],
)
def test_bad_flags(
    app: type[FakeApp], capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    assert main(argv) == 2
    assert message in capsys.readouterr().err
    assert app.made == []


def test_the_flags_reach_the_app(app: type[FakeApp], home: Path) -> None:
    (home / "sub").mkdir()
    argv = ["tui", "--port", "7500", "--timeout", "2", "--workspace", "sub"]

    assert main([*argv, "--llm", "nim", "--model", "m/x", "--max-steps", "3", "--no-record"]) == 0

    (made,) = app.made
    assert (made.host, made.port, made.timeout) == ("127.0.0.1", 7500, 2.0)
    assert made.new_session == SessionCreateCommand(
        workspace=str(home / "sub"), llm="nim", model="m/x", max_steps=3, record=False
    )
    assert made.ws is None
    assert made.create_timeout is None


def test_a_repo_reaches_the_app_with_time_to_clone(
    app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARE_CLONE_TIMEOUT", "30")
    url = "https://github.com/octocat/Hello-World.git"

    argv = ["tui", "--url", "wss://hare.local:8443", "--repo", url, "--ref", "v1"]
    assert main([*argv, "--timeout", "2"]) == 0

    (made,) = app.made
    assert made.new_session == SessionCreateCommand(repo=RepoSource(url=url, ref="v1"))
    assert made.create_timeout == 32.0  # HARE_CLONE_TIMEOUT + --timeout


def test_the_url_reaches_the_app(app: type[FakeApp]) -> None:
    assert main(["tui", "--url", "ws://localhost:7438"]) == 0

    (made,) = app.made
    assert made.ws == WsEndpoint("ws://localhost:7438")


def test_a_failure_is_printed_after_the_screen_is_gone(
    app: type[FakeApp], capsys: pytest.CaptureFixture[str]
) -> None:
    app.ending = (1, "hare: lost the connection to hare-core: it was closed by the agent")

    assert main(["tui"]) == 1

    assert capsys.readouterr().err == (
        "hare: lost the connection to hare-core: it was closed by the agent\n"
    )


def test_the_token_comes_from_hare_token(
    app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARE_TOKEN", "from-the-environment")

    assert main(["tui", "--url", "wss://hare.local:8443"]) == 0

    (made,) = app.made
    assert made.ws == WsEndpoint("wss://hare.local:8443", token="from-the-environment")


def test_token_file_and_ca_file_reach_the_app_and_beat_hare_token(
    app: type[FakeApp], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARE_TOKEN", "from-the-environment")
    (home / "token").write_text("from-the-file\n")
    (home / "ca.pem").write_text("-----BEGIN CERTIFICATE-----\n")
    argv = ["tui", "--url", "wss://hare.local:8443", "--token-file", "token", "--ca-file", "ca.pem"]

    assert main(argv) == 0

    (made,) = app.made
    assert made.ws == WsEndpoint(
        "wss://hare.local:8443", token="from-the-file", ca_file=Path("ca.pem")
    )


@pytest.mark.parametrize("content", ["", "\n", "two words\n"])
def test_a_token_file_must_hold_one_token_and_is_never_repeated(
    app: type[FakeApp], home: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    (home / "token").write_text(content)

    assert main(["tui", "--url", "wss://hare.local", "--token-file", "token"]) == 2

    err = capsys.readouterr().err
    assert "must hold one token" in err
    assert "two words" not in err


def test_the_token_is_never_in_the_endpoint_repr() -> None:
    assert "s3cret" not in repr(WsEndpoint("wss://hare.local", token="s3cret"))

"""`hare tui` as a command: its flags, and what it does with the app's outcome.

The app itself is tested against a real hare-core in tests/integration/test_tui_*.py.
"""

from pathlib import Path

import pytest

from hare_code.cli.commands import tui
from hare_code.cli.main import main
from hare_code.protocol.commands import SessionCreateCommand


class FakeApp:
    """Stands in for ScrollbackTui: remembers how it was made, ends as told."""

    made: list["FakeApp"]
    ending: tuple[int, str | None] = (0, None)

    def __init__(
        self, host: str, port: int, new_session: SessionCreateCommand, *, timeout: float
    ) -> None:
        self.host, self.port, self.new_session, self.timeout = host, port, new_session, timeout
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


def test_a_failure_is_printed_after_the_screen_is_gone(
    app: type[FakeApp], capsys: pytest.CaptureFixture[str]
) -> None:
    app.ending = (1, "hare: lost the connection to hare-core: it was closed by the agent")

    assert main(["tui"]) == 1

    assert capsys.readouterr().err == (
        "hare: lost the connection to hare-core: it was closed by the agent\n"
    )

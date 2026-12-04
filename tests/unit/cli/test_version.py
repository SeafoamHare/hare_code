"""`hare --version` prints the installed package version."""

from importlib.metadata import version
from pathlib import Path

import pytest

from hare_code.cli.main import main

# clean_env: main() reads the config first, so a bad HARE_* in the developer's shell
# would otherwise fail these tests on that machine only.


def test_version_prints_package_version(
    clean_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == version("hare-code")


def test_unknown_command_is_rejected(clean_env: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["nope"])
    assert exc.value.code == 2


def test_version_works_with_a_broken_config(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Checking the version is what you do first when something is wrong; it must not
    # need a valid config.
    monkeypatch.setenv("HARE_PORT", "not-a-port")

    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == version("hare-code")


def test_help_works_with_a_broken_config(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_PORT", "not-a-port")

    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "usage: hare" in capsys.readouterr().out


def test_command_still_reports_a_broken_config(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_PORT", "not-a-port")

    assert main(["ping"]) == 2
    assert "hare: invalid config: HARE_PORT='not-a-port'" in capsys.readouterr().err

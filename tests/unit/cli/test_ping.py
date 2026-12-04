"""`hare ping` flag handling. Every case here fails before any socket is opened."""

from pathlib import Path

import pytest

from hare_code.cli.main import main


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        pytest.param(["ping", "--port", "99999"], "--port 99999", id="port-too-big"),
        pytest.param(["ping", "--port", "-1"], "--port -1", id="port-negative"),
        pytest.param(["ping", "--host", ""], "--host ''", id="host-empty"),
        # 0 means "any free port" to hare-core; hare needs the port the agent listens on.
        pytest.param(["ping", "--port", "0"], "--port 0", id="port-zero"),
        pytest.param(["ping", "--timeout", "0"], "--timeout 0", id="timeout-zero"),
        pytest.param(["ping", "--timeout", "-1"], "--timeout -1", id="timeout-negative"),
        pytest.param(["ping", "--timeout", "nan"], "--timeout nan", id="timeout-nan"),
        pytest.param(["ping", "--timeout", "inf"], "--timeout inf", id="timeout-inf"),
    ],
)
def test_bad_connection_flag_is_a_config_error(
    clean_env: Path, capsys: pytest.CaptureFixture[str], argv: list[str], flag: str
) -> None:
    assert main(argv) == 2

    err = capsys.readouterr().err
    assert err.startswith("hare: invalid config: ")
    assert flag in err


def test_flag_error_names_the_flag_even_when_env_is_valid(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_PORT", "7500")

    assert main(["ping", "--port", "70000"]) == 2
    assert "--port 70000" in capsys.readouterr().err


def test_port_zero_from_env_names_the_variable(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HARE_PORT", "0")

    assert main(["ping"]) == 2
    assert "HARE_PORT='0'" in capsys.readouterr().err

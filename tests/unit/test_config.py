from collections.abc import Iterator
from pathlib import Path

import pytest

from hare_code.config import Config, ConfigError, get_config, load_config
from hare_code.protocol.transport import DEFAULT_HOST, DEFAULT_PORT


def test_defaults_when_nothing_is_set() -> None:
    assert load_config({}) == Config(host=DEFAULT_HOST, port=DEFAULT_PORT)


def test_environment_overrides_defaults() -> None:
    config = load_config({"HARE_HOST": "0.0.0.0", "HARE_PORT": "7500"})

    assert config.host == "0.0.0.0"
    assert config.port == 7500  # environment values are strings; coerced to int


def test_unrelated_variables_are_ignored() -> None:
    assert load_config({"PATH": "/bin", "HARE_OTHER": "x"}) == Config()


@pytest.mark.parametrize(
    ("environ", "variable"),
    [
        pytest.param({"HARE_PORT": "abc"}, "HARE_PORT", id="port-not-int"),
        pytest.param({"HARE_PORT": "70000"}, "HARE_PORT", id="port-too-big"),
        pytest.param({"HARE_PORT": "-1"}, "HARE_PORT", id="port-negative"),
        pytest.param({"HARE_HOST": ""}, "HARE_HOST", id="host-empty"),
    ],
)
def test_bad_value_names_the_variable(environ: dict[str, str], variable: str) -> None:
    with pytest.raises(ConfigError, match=variable):
        load_config(environ)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """No HARE_* variables, cwd in an empty dir, and a fresh get_config cache.

    delenv records the variables as absent, so whatever load_dotenv writes into
    os.environ is removed again on teardown.
    """
    monkeypatch.delenv("HARE_HOST", raising=False)
    monkeypatch.delenv("HARE_PORT", raising=False)
    monkeypatch.chdir(tmp_path)
    get_config.cache_clear()
    yield tmp_path
    get_config.cache_clear()


def test_get_config_reads_the_environment(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARE_PORT", "7501")

    assert get_config().port == 7501


def test_get_config_reads_dotenv_in_cwd(clean_env: Path) -> None:
    (clean_env / ".env").write_text("HARE_PORT=7502\n")

    assert get_config().port == 7502


def test_real_environment_beats_dotenv(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (clean_env / ".env").write_text("HARE_PORT=7502\n")
    monkeypatch.setenv("HARE_PORT", "7503")

    assert get_config().port == 7503


def test_get_config_is_read_once(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_config()
    monkeypatch.setenv("HARE_PORT", "7504")

    assert get_config() is first

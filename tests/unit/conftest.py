"""Fixtures for unit tests."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from hare_code.config import ENV_VARS, find_env_file, get_config


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """No HARE_* variables, cwd in an empty dir, and a fresh get_config cache.

    delenv records the variables as absent, so whatever load_dotenv writes into
    os.environ is removed again on teardown.
    """
    for variable in ENV_VARS.values():
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.chdir(tmp_path)
    get_config.cache_clear()
    find_env_file.cache_clear()
    yield tmp_path
    get_config.cache_clear()
    find_env_file.cache_clear()

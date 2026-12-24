"""scripts/new_token.py: whose tokens a new one replaces."""

import subprocess
import sys
from pathlib import Path

import pytest

from hare_code.core.auth import TokenSet, hash_token

SCRIPT = Path(__file__).parents[2] / "scripts" / "new_token.py"
OLD, AMYS, UNNAMED = (hash_token(t) for t in ("old", "amys", "unnamed"))
CURRENT = f"{UNNAMED}\n{OLD} default\n{AMYS} amy\n"


def run(directory: Path, name: str, current: str | None) -> subprocess.CompletedProcess[str]:
    args = [name, str(directory / "token"), str(directory / "hashes")]
    if current is not None:
        (directory / "current").write_text(current)
        args.append(str(directory / "current"))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize(
    ("name", "current", "kept"),
    [
        pytest.param("default", None, {}, id="the-first"),
        pytest.param("default", "", {}, id="no-secret-yet"),
        pytest.param("default", CURRENT, {AMYS: "amy"}, id="default-replaces-unnamed-too"),
        pytest.param("amy", CURRENT, {UNNAMED: None, OLD: "default"}, id="amy-replaces-hers"),
        pytest.param("bob", CURRENT, {UNNAMED: None, OLD: "default", AMYS: "amy"}, id="new-name"),
    ],
)
def test_it_replaces_the_tokens_of_that_name_only(
    tmp_path: Path, name: str, current: str | None, kept: dict[str, str | None]
) -> None:
    result = run(tmp_path, name, current)

    assert result.returncode == 0, result.stderr
    token = (tmp_path / "token").read_text().strip()
    assert TokenSet.load(tmp_path / "hashes").names == {**kept, hash_token(token): name}
    assert token not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("name", "current", "says"),
    [
        pytest.param("Amy", "", "TOKEN_NAME='Amy'", id="bad-name"),
        pytest.param("../x", "", "TOKEN_NAME='../x'", id="path"),
        pytest.param("amy", "garbage\n", "line 1", id="bad-hashes"),
    ],
)
def test_what_it_cannot_use_leaves_the_files_alone(
    tmp_path: Path, name: str, current: str, says: str
) -> None:
    (tmp_path / "token").write_text("mine")

    result = run(tmp_path, name, current)

    assert result.returncode == 1
    assert says in result.stderr
    assert "Traceback" not in result.stderr
    assert (tmp_path / "token").read_text() == "mine"
    assert not (tmp_path / "hashes").exists()

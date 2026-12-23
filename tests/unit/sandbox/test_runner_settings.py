"""What hare-sandbox reads from its environment."""

from pathlib import Path

import pytest

from hare_code.sandbox.runner import Settings


def environ(tmp_path: Path, **more: str) -> dict[str, str]:
    return {
        "HARE_SANDBOX_TOKEN": "secret",
        "HARE_SANDBOX_WORKSPACE": str(tmp_path),
        "HARE_SANDBOX_NETWORK_PROBE": "10.0.0.1:443",
        **more,
    }


def test_the_defaults(tmp_path: Path) -> None:
    settings = Settings.from_environ(environ(tmp_path))
    assert settings.probe == ("10.0.0.1", 443)
    assert (settings.host, settings.port, settings.start_timeout_s) == ("0.0.0.0", 7439, 60.0)
    assert (settings.session, settings.bash_env) == ("sandbox", ())
    assert "secret" not in repr(settings)


def test_what_can_be_set(tmp_path: Path) -> None:
    given = {"HARE_SANDBOX_PORT": "9", "HARE_SANDBOX_SESSION": "s-1", "HARE_BASH_ENV": "A, B,"}
    settings = Settings.from_environ(environ(tmp_path, **given))
    assert (settings.port, settings.session, settings.bash_env) == (9, "s-1", ("A", "B"))


@pytest.mark.parametrize(
    ("name", "value", "why"),
    [
        ("HARE_SANDBOX_TOKEN", " ", "HARE_SANDBOX_TOKEN is not set"),
        ("HARE_SANDBOX_WORKSPACE", "/no/such/dir", "is not a directory"),
        ("HARE_SANDBOX_NETWORK_PROBE", "", "HARE_SANDBOX_NETWORK_PROBE is not set"),
        ("HARE_SANDBOX_NETWORK_PROBE", "nowhere", "HARE_SANDBOX_NETWORK_PROBE: not host:port"),
        ("HARE_SANDBOX_START_TIMEOUT", "soon", "is not a number"),
    ],
)
def test_what_is_missing_or_wrong_is_named(tmp_path: Path, name: str, value: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        Settings.from_environ(environ(tmp_path, **{name: value}))

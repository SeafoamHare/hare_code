"""mcp.toml: parse_servers and agent_setup.load_mcp_config (docs/design/mcp.md 3).

What a server may say, what each mistake is called, ${VAR} in env, and that no error
message repeats a value of env.
"""

import os
import re
from pathlib import Path
from typing import Any

import pytest

from hare_code.agent.mcp.adapter import ToolOverride
from hare_code.agent.mcp.servers import DEFAULT_TIMEOUT_S, ServerConfig, parse_servers
from hare_code.agent.tools import Effect
from hare_code.agent_setup import load_mcp_config
from hare_code.config import Config, ConfigError, load_config

SECRET = "ghp-very-secret"
ENVIRON = {"GITHUB_TOKEN": SECRET, "HOME": "/home/someone"}


def servers(**tables: Any) -> dict[str, Any]:
    return {"servers": tables}


# ---- what a server may say ----


def test_the_least_a_server_needs_is_a_command() -> None:
    assert parse_servers(servers(fetch={"command": "uvx"}), ENVIRON) == (
        ServerConfig(name="fetch", command="uvx"),
    )


def test_every_key_a_server_may_have() -> None:
    table = {
        "command": "npx",
        "args": ["-y", "server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}", "MODE": "ro"},
        "cwd": "~/work",
        "timeout_s": 5,
        "trust_annotations": True,
        "tools": {
            "search_code": {"effect": "read", "idempotent": True},
            "create_issue": {"effect": "system"},
            "delete_repository": {"enabled": False},
        },
    }

    (server,) = parse_servers(servers(github=table), ENVIRON)

    assert server == ServerConfig(
        name="github",
        command="npx",
        args=("-y", "server-github"),
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": SECRET, "MODE": "ro"},
        cwd=Path("~/work").expanduser(),
        timeout_s=5.0,
        trust_annotations=True,
        tools={
            "search_code": ToolOverride(effect=Effect.READ, idempotent=True),
            "create_issue": ToolOverride(effect=Effect.SYSTEM),
            "delete_repository": ToolOverride(enabled=False),
        },
    )
    assert SECRET not in repr(server)


def test_servers_keep_the_files_order() -> None:
    parsed = parse_servers(servers(b={"command": "b"}, a={"command": "a"}), ENVIRON)
    assert [server.name for server in parsed] == ["b", "a"]


def test_no_servers_is_no_servers() -> None:
    assert parse_servers({}, ENVIRON) == ()
    assert parse_servers(servers(), ENVIRON) == ()


def test_the_default_timeout() -> None:
    (server,) = parse_servers(servers(a={"command": "a"}), ENVIRON)
    assert server.timeout_s == DEFAULT_TIMEOUT_S == 60


# ---- ${VAR} ----


def test_references_are_replaced_and_the_rest_is_left_as_it_is() -> None:
    env = {"A": "Bearer ${GITHUB_TOKEN}", "B": "$HOME and ${HOME}", "C": "${ not one }"}
    (server,) = parse_servers(servers(a={"command": "a", "env": env}), ENVIRON)
    assert server.env == {
        "A": f"Bearer {SECRET}",
        "B": "$HOME and /home/someone",
        "C": "${ not one }",
    }
    assert server.error is None


def test_a_variable_that_is_not_set_keeps_that_server_from_starting_only() -> None:
    parsed = parse_servers(
        servers(
            a={"command": "a", "env": {"TOKEN": "${NOT_SET}", "OTHER": "${ALSO_NOT}"}},
            b={"command": "b"},
        ),
        ENVIRON,
    )
    assert parsed[0].error == (
        "env TOKEN uses ${NOT_SET}, OTHER uses ${ALSO_NOT}, which is not set"
    )
    assert parsed[1].error is None


# ---- mistakes ----


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"server": {}}, "unknown keys ['server']; only servers is read"),
        ({"servers": []}, "servers must be a table, with one table for each server"),
        (servers(GitHub={"command": "x"}), "servers.GitHub: a server name is lower-case"),
        (servers(my_server={"command": "x"}), "servers.my_server: a server name is lower-case"),
        (servers(**{"a" * 25: {"command": "x"}}), f"servers.{'a' * 25}: a server name is"),
        (servers(a="npx"), "servers.a must be a table"),
        (servers(a={"comand": "x"}), "servers.a: unknown keys ['comand']"),
        (servers(a={}), "servers.a: command is missing"),
        (servers(a={"command": " "}), "servers.a: command must be a string"),
        (servers(a={"command": ["npx"]}), "servers.a: command must be a string"),
        (servers(a={"command": "x", "args": "-y"}), "servers.a: args must be a list of strings"),
        (servers(a={"command": "x", "args": [1]}), "servers.a: args must be a list of strings"),
        (servers(a={"command": "x", "env": {"A": 1}}), "servers.a: env must be a table of strings"),
        (servers(a={"command": "x", "env": "A=1"}), "servers.a: env must be a table of strings"),
        (
            servers(a={"command": "x", "env": {"A-B": ""}}),
            "servers.a: env: 'A-B' is not a variable name",
        ),
        (servers(a={"command": "x", "cwd": "work"}), "servers.a: cwd must be an absolute path"),
        (servers(a={"command": "x", "cwd": 3}), "servers.a: cwd must be a string"),
        (servers(a={"command": "x", "timeout_s": 0}), "servers.a: timeout_s must be a number"),
        (servers(a={"command": "x", "timeout_s": True}), "servers.a: timeout_s must be a number"),
        (servers(a={"command": "x", "timeout_s": "60"}), "servers.a: timeout_s must be a number"),
        (
            servers(a={"command": "x", "timeout_s": float("inf")}),
            "servers.a: timeout_s must be a number",
        ),
        (
            servers(a={"command": "x", "trust_annotations": "yes"}),
            "servers.a: trust_annotations must be true or false",
        ),
        (servers(a={"command": "x", "tools": []}), "servers.a: tools must be a table"),
        (servers(a={"command": "x", "tools": {"t": True}}), "servers.a.tools.t must be a table"),
        (
            servers(a={"command": "x", "tools": {"t": {"effect": "write"}}}),
            'servers.a.tools.t: effect must be "read" or "system"',
        ),
        (
            servers(a={"command": "x", "tools": {"t": {"effect": "workspace"}}}),
            'servers.a.tools.t: effect must be "read" or "system"',
        ),
        (
            servers(a={"command": "x", "tools": {"t": {"idempotent": 1}}}),
            "servers.a.tools.t: idempotent must be true or false",
        ),
        (
            servers(a={"command": "x", "tools": {"t": {"enabled": "no"}}}),
            "servers.a.tools.t: enabled must be true or false",
        ),
        (
            servers(a={"command": "x", "tools": {"t": {"allow": True}}}),
            "servers.a.tools.t: unknown keys ['allow']",
        ),
    ],
)
def test_a_mistake_says_where_it_is(data: dict[str, Any], error: str) -> None:
    with pytest.raises(ValueError, match="^" + re.escape(error)):
        parse_servers(data, ENVIRON)


def test_no_mistake_repeats_a_value_of_env() -> None:
    table = {"command": "x", "env": {"TOKEN": SECRET, "N": 3}}
    with pytest.raises(ValueError) as caught:
        parse_servers(servers(a=table), ENVIRON)
    assert SECRET not in str(caught.value)


# ---- the file ----


def test_the_setting_defaults_to_the_home_file_and_empty_turns_it_off() -> None:
    assert Config().mcp_config == Path.home() / ".hare" / "mcp.toml"
    assert load_config({"HARE_MCP_CONFIG": ""}).mcp_config is None
    assert load_config({"HARE_MCP_CONFIG": "~/m.toml"}).mcp_config == Path.home() / "m.toml"


def test_off_or_missing_means_no_servers(tmp_path: Path) -> None:
    assert load_mcp_config(Config(mcp_config=None)) == ()
    assert load_mcp_config(Config(mcp_config=tmp_path / "none.toml")) == ()


def test_the_file_is_read_with_the_environment_given(tmp_path: Path) -> None:
    path = tmp_path / "mcp.toml"
    path.write_text(
        '[servers.github]\ncommand = "npx"\nenv = { T = "${GITHUB_TOKEN}" }\n', encoding="utf-8"
    )
    (server,) = load_mcp_config(Config(mcp_config=path), ENVIRON)
    assert server.env == {"T": SECRET}


def test_the_environment_is_hares_own_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARE_TEST_MCP_TOKEN", "from-the-environment")
    path = tmp_path / "mcp.toml"
    path.write_text(
        '[servers.a]\ncommand = "a"\nenv = { T = "${HARE_TEST_MCP_TOKEN}" }\n', encoding="utf-8"
    )
    (server,) = load_mcp_config(Config(mcp_config=path))
    assert server.env == {"T": os.environ["HARE_TEST_MCP_TOKEN"]}


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("[servers.a\n", "not valid TOML"),
        ('[servers.a]\ncomand = "x"\n', "servers.a: unknown keys ['comand']"),
    ],
)
def test_a_wrong_file_is_named(tmp_path: Path, text: str, error: str) -> None:
    path = tmp_path / "mcp.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=re.escape(f"HARE_MCP_CONFIG={path}: {error}")):
        load_mcp_config(Config(mcp_config=path))


def test_a_file_that_cannot_be_read_is_named(tmp_path: Path) -> None:
    path = tmp_path / "mcp.toml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="cannot read it"):
        load_mcp_config(Config(mcp_config=path))

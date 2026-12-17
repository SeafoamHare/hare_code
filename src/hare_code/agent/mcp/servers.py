"""The MCP servers the user set up: ServerConfig, from the parsed mcp.toml (docs/design/mcp.md 3).

    servers = parse_servers(tomllib.loads(text), os.environ)   # ValueError: what is wrong

    [servers.github]
    command = "npx"
    args = ["-y", "@modelcontextprotocol/server-github"]
    env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
    timeout_s = 60
    trust_annotations = false
    cwd = "~/work"

    [servers.github.tools.search_code]
    effect = "read"        # or "system"
    idempotent = true
    enabled = true

Reading the file, and saying which file is wrong, is agent_setup.load_mcp_config's: this
module reads no environment of its own and knows no Config.

- A mistake in the file is a ValueError naming where: `servers.github: unknown keys
  ['comand']`. It never repeats a value of `env`, which holds secrets.
- `${VAR}` in a value of `env` is VAR from hare's environment. A VAR that is not set is
  not a mistake in the file: that server gets an `error`, is not started, and the others
  are (docs/design/mcp.md 2).
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hare_code.agent.mcp.adapter import ToolOverride
from hare_code.agent.tools.base import Effect

DEFAULT_TIMEOUT_S = 60.0
# No `_`, so mcp__<server>__<tool> splits one way; short, to leave room for the tool.
SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_EFFECTS = {"read": Effect.READ, "system": Effect.SYSTEM}

_TOP_KEYS = frozenset({"servers"})
_SERVER_KEYS = frozenset(
    {"command", "args", "env", "cwd", "timeout_s", "trust_annotations", "tools"}
)
_TOOL_KEYS = frozenset({"effect", "idempotent", "enabled"})


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """One server of the user's mcp.toml.

    env: what it gets on top of bash's allowlist, with ${VAR} already replaced; never in
    repr. tools: by the server's own name for each tool. error: why it is not to be
    started (a ${VAR} that is not set); None: start it.
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    cwd: Path | None = None
    timeout_s: float = DEFAULT_TIMEOUT_S
    trust_annotations: bool = False
    tools: Mapping[str, ToolOverride] = field(default_factory=dict)
    error: str | None = None


def parse_servers(data: Mapping[str, Any], environ: Mapping[str, str]) -> tuple[ServerConfig, ...]:
    """The servers of a parsed mcp.toml, in the file's order. ValueError: what is wrong."""
    _known(data, _TOP_KEYS, "", "only servers is read")
    servers = data.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("servers must be a table, with one table for each server")
    return tuple(_server(name, value, environ) for name, value in servers.items())


def _server(name: str, data: Any, environ: Mapping[str, str]) -> ServerConfig:
    where = f"servers.{name}"
    if not SERVER_NAME.fullmatch(name):
        raise ValueError(
            f"{where}: a server name is lower-case letters, digits and -, at most 24, "
            "such as github"
        )
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be a table")
    _known(data, _SERVER_KEYS, where)

    command = data.get("command")
    if command is None:
        raise ValueError(f"{where}: command is missing")
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"{where}: command must be a string, the program to run")

    args = data.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError(f"{where}: args must be a list of strings")

    env, error = _env(where, data.get("env", {}), environ)

    cwd: Path | None = None
    if "cwd" in data:
        text = data["cwd"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{where}: cwd must be a string")
        cwd = Path(text.strip()).expanduser()
        if not cwd.is_absolute():
            raise ValueError(f"{where}: cwd must be an absolute path, or start with ~")

    timeout_s = data.get("timeout_s", DEFAULT_TIMEOUT_S)
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, int | float)
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        raise ValueError(f"{where}: timeout_s must be a number of seconds above 0")

    trust = data.get("trust_annotations", False)
    if not isinstance(trust, bool):
        raise ValueError(f"{where}: trust_annotations must be true or false")

    tools = data.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError(f"{where}: tools must be a table, with one table for each tool")

    return ServerConfig(
        name=name,
        command=command,
        args=tuple(args),
        env=env,
        cwd=cwd,
        timeout_s=float(timeout_s),
        trust_annotations=trust,
        tools={tool: _override(f"{where}.tools.{tool}", value) for tool, value in tools.items()},
        error=error,
    )


def _env(where: str, data: Any, environ: Mapping[str, str]) -> tuple[dict[str, str], str | None]:
    """The env, with ${VAR} replaced; and why the server cannot start, if a VAR is unset.

    Errors name keys and variables, never values.
    """
    if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
        raise ValueError(f"{where}: env must be a table of strings")
    for key in data:
        if not _VARIABLE.fullmatch(key):
            raise ValueError(f"{where}: env: {key!r} is not a variable name")
    env: dict[str, str] = {}
    unset: list[str] = []
    for key, value in data.items():

        def replace(match: re.Match[str], key: str = key) -> str:
            variable = match.group(1)
            if variable not in environ:
                unset.append(f"{key} uses ${{{variable}}}")
                return ""
            return environ[variable]

        env[key] = _REFERENCE.sub(replace, value)
    error = f"env {', '.join(unset)}, which is not set" if unset else None
    return env, error


def _override(where: str, data: Any) -> ToolOverride:
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be a table")
    _known(data, _TOOL_KEYS, where)
    effect = data.get("effect")
    if effect is not None and effect not in _EFFECTS:
        raise ValueError(f'{where}: effect must be "read" or "system"')
    idempotent = data.get("idempotent")
    if idempotent is not None and not isinstance(idempotent, bool):
        raise ValueError(f"{where}: idempotent must be true or false")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{where}: enabled must be true or false")
    return ToolOverride(
        effect=_EFFECTS[effect] if effect is not None else None,
        idempotent=idempotent,
        enabled=enabled,
    )


def _known(data: Mapping[str, Any], known: frozenset[str], where: str, hint: str = "") -> None:
    unknown = sorted(set(data) - known)
    if unknown:
        prefix = f"{where}: " if where else ""
        suffix = f"; {hint}" if hint else ""
        raise ValueError(f"{prefix}unknown keys {unknown}{suffix}")

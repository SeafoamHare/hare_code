"""Runtime settings shared by `hare` and `hare-core`.

Precedence, highest first: command-line flag > environment variable > the nearest
`.env` in the current directory or a parent > the defaults below and in `protocol.transport`.
Flags are applied by the callers (`with_overrides`), so loading only knows the last three.

Lives at the package top level, not in protocol: reading the environment is I/O.
"""

import functools
import os
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, get_args

from dotenv import find_dotenv, load_dotenv
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from hare_code.protocol.transport import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_WS_PORT,
    is_loopback_host,
)
from hare_code.sandbox.probe import parse_address

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["text", "json"]
# Whether a session has a tool that changes things, and who decides each call: bash
# (docs/design/bash.md 4.1) and write_file (docs/design/files.md 5.1; edit_file goes by it)
# each have one.
ToolMode = Literal["ask", "allow", "off"]
TOOL_MODES: tuple[str, ...] = get_args(ToolMode)
LOG_LEVELS: tuple[str, ...] = get_args(LogLevel)
LOG_FORMATS: tuple[str, ...] = get_args(LogFormat)

# field name -> environment variable
ENV_VARS = {
    "host": "HARE_HOST",
    "port": "HARE_PORT",
    "ws_host": "HARE_WS_HOST",
    "ws_port": "HARE_WS_PORT",
    "tokens_file": "HARE_TOKENS_FILE",
    "ws_origins": "HARE_WS_ORIGINS",
    "token": "HARE_TOKEN",
    "log_level": "HARE_LOG_LEVEL",
    "log_format": "HARE_LOG_FORMAT",
    "log_dir": "HARE_LOG_DIR",
    "log_max_bytes": "HARE_LOG_MAX_BYTES",
    "log_backup_count": "HARE_LOG_BACKUP_COUNT",
    "session_dir": "HARE_SESSION_DIR",
    "session_idle_hours": "HARE_SESSION_IDLE_HOURS",
    "trace_dir": "HARE_TRACE_DIR",
    "task_dir": "HARE_TASK_DIR",
    "bash": "HARE_BASH",
    "bash_env": "HARE_BASH_ENV",
    "write": "HARE_WRITE",
    "remote_bash_max": "HARE_REMOTE_BASH_MAX",
    "remote_write_max": "HARE_REMOTE_WRITE_MAX",
    "clone_dir": "HARE_CLONE_DIR",
    "clone_timeout_s": "HARE_CLONE_TIMEOUT",
    "sandbox_template": "HARE_SANDBOX_TEMPLATE",
    "sandbox_network_probe": "HARE_SANDBOX_NETWORK_PROBE",
    "sandbox_max": "HARE_SANDBOX_MAX",
    "sandbox_start_timeout_s": "HARE_SANDBOX_START_TIMEOUT",
    "sandbox_idle_minutes": "HARE_SANDBOX_IDLE_MINUTES",
    "sandbox": "HARE_SANDBOX",
    "rules": "HARE_RULES",
    "instructions": "HARE_INSTRUCTIONS",
    "memory_dir": "HARE_MEMORY_DIR",
    "skills_dir": "HARE_SKILLS_DIR",
    "mcp_config": "HARE_MCP_CONFIG",
    "approval_timeout_s": "HARE_APPROVAL_TIMEOUT",
    "max_steps": "HARE_MAX_STEPS",
    "subagents": "HARE_SUBAGENTS",
    # The provider's own variable name, so a key already exported for other tools works.
    "nim_api_key": "NVIDIA_API_KEY",
    "nim_model": "HARE_NIM_MODEL",
    "nim_base_url": "HARE_NIM_BASE_URL",
    "nim_max_tokens": "HARE_NIM_MAX_TOKENS",
    "context_tokens": "HARE_CONTEXT_TOKENS",
}


class ConfigError(ValueError):
    """A setting is present but unusable; the message names the variable or flag."""


class Config(BaseModel):
    """Every setting. The startup log prints all of it.

    A future secret (an API key) must be typed `SecretStr`: model_dump(mode="json")
    then shows '**********' instead of the value, so the startup log never leaks it.
    """

    # Not strict: environment values are always strings, "7437" must become 7437.
    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str = Field(default=DEFAULT_HOST, min_length=1)
    port: int = Field(default=DEFAULT_PORT, ge=0, le=65535)
    # WebSocket (docs/adr/0008-websocket-and-token-auth.md). tokens_file: the hashes of the
    # tokens that may connect, one per line, and whose each is (core.auth), read when
    # hare-core starts. None (the default, or set to empty): no token is asked for, allowed
    # on loopback only. Before ws_host, whose check reads it.
    tokens_file: Path | None = None
    # The Origin values a WebSocket handshake may carry, comma-separated: browsers send one,
    # command-line clients do not. Empty (the default): a handshake with an Origin is refused.
    ws_origins: tuple[str, ...] = ()
    # hare-core also listens for WebSocket here (protocol.transport_ws). None (the default,
    # or set to empty): it does not. Beyond loopback it needs tokens_file.
    ws_host: str | None = None
    ws_port: int = Field(default=DEFAULT_WS_PORT, ge=0, le=65535)
    # What `hare --url` shows hare-core's WebSocket (the Authorization header). Only in the
    # environment or .env, never a flag: flags show in `ps` and the shell's history.
    token: SecretStr | None = None

    log_level: LogLevel = "INFO"
    log_format: LogFormat = "text"
    # Where rotating log files go. None (HARE_LOG_DIR set to empty): stderr only.
    log_dir: Path | None = Path("~/.hare/logs").expanduser()
    log_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    log_backup_count: int = Field(default=5, ge=0)
    # Where sessions are recorded for replay and resume. None (set to empty): no recording.
    session_dir: Path | None = Path("~/.hare/sessions").expanduser()
    # hare-core closes a session nobody has used for this long (core/sessions.py). 0: never.
    session_idle_hours: float = Field(default=24, ge=0, allow_inf_nan=False)
    # hare-core's trace (docs/design/trace.md): each run gets a directory in here. None
    # (the default, or set to empty): no trace.
    trace_dir: Path | None = None
    # Each session's task list (docs/design/tasks.md): a directory per session in here. None
    # (set to empty): no task list, and no task tools.
    task_dir: Path | None = Path("~/.hare/tasks").expanduser()
    # bash (docs/design/bash.md): ask before every command, allow all, or no bash at all.
    bash: ToolMode = "ask"
    # Variable names a command gets from hare's environment, on top of the allowlist
    # (agent/tools/shell.py). Comma-separated in HARE_BASH_ENV; exact names only.
    bash_env: tuple[str, ...] = ()
    write: ToolMode = "ask"
    # The most a WebSocket session gets for bash and for write_file and edit_file
    # (ADR 0010).
    remote_bash_max: ToolMode = "ask"
    remote_write_max: ToolMode = "ask"
    # Where session repos are cloned (ADR 0009); None refuses `repo`.
    clone_dir: Path | None = None
    clone_timeout_s: float = Field(default=120, gt=0, allow_inf_nan=False)
    # hare-core's sandboxes (docs/adr/0013-run-commands-in-a-sandbox-pod.md). sandbox: "off"
    # runs the tools in hare-core's own process; "k8s" gives each session a Pod of its own,
    # made from sandbox_template, and then hare-core takes repos only, no workspace paths.
    # After the others, whose values its check reads. `hare chat --local` has none.
    sandbox_template: Path | None = None
    # host:port that only the network rules keep a sandbox from (sandbox/probe.py).
    sandbox_network_probe: str | None = None
    sandbox_max: int = Field(default=3, ge=1)
    sandbox_start_timeout_s: float = Field(default=60, gt=0, allow_inf_nan=False)
    sandbox_idle_minutes: float = Field(default=15, gt=0, allow_inf_nan=False)
    sandbox: Literal["off", "k8s"] = "off"
    # The user's allow and deny rules for tool calls (docs/design/tool-policy.md 3.4), a
    # TOML file read when hare-core or `hare chat --local` starts. None (set to empty): only
    # the built-in rules; a file that does not exist is the same.
    rules: Path | None = Path("~/.hare/rules.toml").expanduser()
    # The user's own instructions for every session (docs/design/memory.md 4.1), read when
    # each session starts or is resumed. None (set to empty): only the workspace's HARE.md.
    instructions: Path | None = Path("~/.hare/HARE.md").expanduser()
    # The notes the model keeps between sessions (docs/design/memory.md 5): global/ and one
    # directory per project in here. None (set to empty): no memory, and no memory tools.
    memory_dir: Path | None = Path("~/.hare/memory").expanduser()
    # The user's own skills (docs/design/skills.md 3.1): one folder each, with a SKILL.md.
    # None (set to empty): no skills at all, the project's .hare/skills included.
    skills_dir: Path | None = Path("~/.hare/skills").expanduser()
    # The MCP servers whose tools sessions get (docs/design/mcp.md 3), a TOML file read when
    # hare-core or `hare chat --local` starts. None (set to empty): no MCP at all; a file
    # that does not exist is the same. Only the path is here: servers' env holds secrets,
    # and the startup log prints all of Config.
    mcp_config: Path | None = Path("~/.hare/mcp.toml").expanduser()
    # hare-core denies a command nobody approved within this many seconds.
    approval_timeout_s: float = Field(default=600, gt=0, allow_inf_nan=False)
    # LLM calls a turn may make, where the session runs (hare-core, or --local); --max-steps
    # and session.create's max_steps beat it. Planning takes calls too: each task_create
    # and task_update is one unless the model asks for several at once. The default is
    # agent/loop.py's DEFAULT_MAX_STEPS.
    max_steps: int = Field(default=20, ge=1)
    # Whether a new session may hand work to subagents, its agent and agent_result tools
    # (docs/design/subagents.md). A resumed session keeps what it was started with.
    subagents: bool = True

    # Real model on NVIDIA NIM (agent/openai_chat.py), for hare-core and `hare chat --local`.
    nim_api_key: SecretStr | None = None
    nim_model: str = Field(default="z-ai/glm-5.3-flash", min_length=1)
    nim_base_url: str = Field(default="https://integrate.api.nvidia.com/v1", min_length=1)
    # The longest reply, in tokens; a tool call cut off by it is not run (agent/loop.py).
    # The default is agent/openai_chat.py's DEFAULT_MAX_TOKENS.
    nim_max_tokens: int = Field(default=4096, ge=256, le=65536)
    # The model's context window, in tokens: hare cannot tell it for every model. Nearing
    # it, old tool results are cleared to make room (agent/compact.py); 0 turns that off.
    # After nim_max_tokens, so its check can read it.
    context_tokens: int = Field(default=128_000, ge=0)

    @field_validator("context_tokens")
    @classmethod
    def _room_for_the_reply(cls, value: int, info: ValidationInfo) -> int:
        reply = info.data.get("nim_max_tokens")
        if value and reply is not None and value <= reply:
            raise ValueError(
                f"must be larger than HARE_NIM_MAX_TOKENS ({reply}), the room kept for the "
                "reply; 0 turns compaction off"
            )
        return value

    @field_validator("sandbox", mode="before")
    @classmethod
    def _lower_sandbox(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("sandbox")
    @classmethod
    def _sandbox_needs(cls, value: str, info: ValidationInfo) -> str:
        if value == "k8s":
            for name in ("clone_dir", "sandbox_template", "sandbox_network_probe"):
                if name in info.data and info.data[name] is None:
                    raise ValueError(f"needs {ENV_VARS[name]}")
        return value

    @field_validator("sandbox_network_probe")
    @classmethod
    def _an_address(cls, value: str | None) -> str | None:
        if value is not None:
            parse_address(value)
        return value

    @field_validator("ws_host", mode="before")
    @classmethod
    def _blank_is_off(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("ws_host")
    @classmethod
    def _token_beyond_loopback(cls, value: str | None, info: ValidationInfo) -> str | None:
        if (
            value is not None
            and not is_loopback_host(value)
            and info.data.get("tokens_file") is None
        ):
            raise ValueError(
                "beyond a loopback address (127.0.0.1, ::1, localhost) WebSocket needs "
                "HARE_TOKENS_FILE: without it anyone who can reach the port could run commands"
            )
        return value

    @field_validator("ws_origins", mode="before")
    @classmethod
    def _origin_list(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(origin.strip() for origin in value.split(",") if origin.strip())
        return value

    @field_validator("ws_origins")
    @classmethod
    def _origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        checked = []
        for origin in origins:
            parts = urllib.parse.urlsplit(origin)
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.path
                or parts.query
                or parts.fragment
                or parts.username is not None
            ):
                raise ValueError(
                    f"{origin!r} is not an origin: scheme://host[:port], e.g. https://hare.example"
                )
            checked.append(origin.lower())
        return tuple(checked)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("bash", "write", "remote_bash_max", "remote_write_max", mode="before")
    @classmethod
    def _lower_mode(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("bash_env", mode="before")
    @classmethod
    def _names(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(name.strip() for name in value.split(",") if name.strip())
        return value

    @field_validator("bash_env")
    @classmethod
    def _exact_names(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        for name in names:
            if not name.replace("_", "").isalnum() or name[0].isdigit():
                raise ValueError(f"{name!r} is not a variable name (no wildcards)")
        return names

    @field_validator("log_format", mode="before")
    @classmethod
    def _lower(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @field_validator("nim_api_key", "token", "sandbox_network_probe", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "tokens_file",
        "clone_dir",
        "sandbox_template",
        "log_dir",
        "session_dir",
        "trace_dir",
        "task_dir",
        "rules",
        "instructions",
        "memory_dir",
        "skills_dir",
        "mcp_config",
        mode="before",
    )
    @classmethod
    def _expand_or_disable(cls, value: object) -> object:
        if isinstance(value, str | Path):
            text = str(value).strip()
            return Path(text).expanduser() if text else None
        return value


SECRET_FIELDS = frozenset({"nim_api_key", "token"})


def _shown(field: str, value: object) -> str:
    """A value for an error message; a secret is never repeated."""
    return "'***'" if field in SECRET_FIELDS else repr(value)


def _first_error(exc: ValidationError) -> tuple[str, str]:
    error = exc.errors()[0]
    return str(error["loc"][0]), error["msg"]


def load_config(environ: Mapping[str, str]) -> Config:
    """Build a Config from an environment mapping. Pure: no files, no os.environ."""
    values = {field: environ[var] for field, var in ENV_VARS.items() if var in environ}
    try:
        return Config.model_validate(values)
    except ValidationError as exc:
        field, msg = _first_error(exc)
        raise ConfigError(f"{ENV_VARS[field]}={_shown(field, values[field])}: {msg}") from exc


def with_overrides(config: Config, **flags: object) -> Config:
    """Apply command-line flags on top of `config`. A flag left as None was not given.

    Validated again, so a bad flag fails the same way a bad environment variable does.
    """
    given = {field: value for field, value in flags.items() if value is not None}
    try:
        return Config.model_validate({**config.model_dump(), **given})
    except ValidationError as exc:
        field, msg = _first_error(exc)
        flag = "--" + field.replace("_", "-")
        raise ConfigError(f"{flag} {_shown(field, given[field])}: {msg}") from exc


@functools.cache
def find_env_file() -> str:
    """Path of the `.env` get_config reads, or "" when there is none."""
    return find_dotenv(usecwd=True)


@functools.cache
def get_config() -> Config:
    """The process-wide config, read once.

    `.env` never overrides a variable already set in the real environment.
    Tests that change the environment or cwd must clear both caches:
    `get_config.cache_clear()` and `find_env_file.cache_clear()`.
    """
    load_dotenv(find_env_file())
    return load_config(os.environ)

from pathlib import Path

import pytest

from hare_code.agent.loop import DEFAULT_MAX_STEPS
from hare_code.agent.openai_chat import DEFAULT_MAX_TOKENS
from hare_code.config import (
    Config,
    ConfigError,
    find_env_file,
    get_config,
    load_config,
    with_overrides,
)
from hare_code.protocol.transport import DEFAULT_HOST, DEFAULT_PORT


def test_defaults_when_nothing_is_set() -> None:
    assert load_config({}) == Config(host=DEFAULT_HOST, port=DEFAULT_PORT)


def test_environment_overrides_defaults() -> None:
    config = load_config({"HARE_HOST": "0.0.0.0", "HARE_PORT": "7500"})

    assert config.host == "0.0.0.0"
    assert config.port == 7500  # environment values are strings; coerced to int


def test_websocket_is_off_unless_its_host_is_set() -> None:
    assert load_config({}).ws_host is None
    assert load_config({"HARE_WS_HOST": "  "}).ws_host is None

    config = load_config({"HARE_WS_HOST": "127.0.0.1", "HARE_WS_PORT": "7500"})

    assert (config.ws_host, config.ws_port) == ("127.0.0.1", 7500)


def test_websocket_beyond_loopback_needs_a_tokens_file(tmp_path: Path) -> None:
    tokens = tmp_path / "tokens"

    config = load_config({"HARE_WS_HOST": "0.0.0.0", "HARE_TOKENS_FILE": str(tokens)})

    assert (config.ws_host, config.tokens_file) == ("0.0.0.0", tokens)
    with pytest.raises(ConfigError, match=r"HARE_WS_HOST=.*needs HARE_TOKENS_FILE"):
        load_config({"HARE_WS_HOST": "0.0.0.0", "HARE_TOKENS_FILE": " "})


def test_websocket_origins_are_a_lowercase_list() -> None:
    config = load_config({"HARE_WS_ORIGINS": " https://Hare.example , http://localhost:3000,"})

    assert config.ws_origins == ("https://hare.example", "http://localhost:3000")
    assert load_config({}).ws_origins == ()


def test_the_client_token_is_a_secret() -> None:
    config = load_config({"HARE_TOKEN": "s3cret"})

    assert config.token is not None
    assert config.token.get_secret_value() == "s3cret"
    assert "s3cret" not in str(config.model_dump(mode="json"))
    assert load_config({"HARE_TOKEN": " "}).token is None


def test_unrelated_variables_are_ignored() -> None:
    assert load_config({"PATH": "/bin", "HARE_OTHER": "x"}) == Config()


@pytest.mark.parametrize(
    ("environ", "variable"),
    [
        pytest.param({"HARE_PORT": "abc"}, "HARE_PORT", id="port-not-int"),
        pytest.param({"HARE_PORT": "70000"}, "HARE_PORT", id="port-too-big"),
        pytest.param({"HARE_PORT": "-1"}, "HARE_PORT", id="port-negative"),
        pytest.param({"HARE_HOST": ""}, "HARE_HOST", id="host-empty"),
        pytest.param({"HARE_LOG_LEVEL": "LOUD"}, "HARE_LOG_LEVEL", id="level-unknown"),
        pytest.param({"HARE_LOG_FORMAT": "xml"}, "HARE_LOG_FORMAT", id="format-unknown"),
        pytest.param({"HARE_LOG_MAX_BYTES": "10"}, "HARE_LOG_MAX_BYTES", id="max-bytes-tiny"),
        pytest.param(
            {"HARE_LOG_BACKUP_COUNT": "-1"}, "HARE_LOG_BACKUP_COUNT", id="backups-negative"
        ),
        pytest.param(
            {"HARE_SESSION_IDLE_HOURS": "-1"}, "HARE_SESSION_IDLE_HOURS", id="idle-negative"
        ),
        pytest.param(
            {"HARE_SESSION_IDLE_HOURS": "nan"}, "HARE_SESSION_IDLE_HOURS", id="idle-not-a-number"
        ),
        pytest.param({"HARE_BASH": "maybe"}, "HARE_BASH", id="bash-unknown"),
        pytest.param({"HARE_WRITE": "yes"}, "HARE_WRITE", id="write-unknown"),
        pytest.param({"HARE_NIM_MAX_TOKENS": "100"}, "HARE_NIM_MAX_TOKENS", id="max-tokens-tiny"),
        pytest.param({"HARE_BASH_ENV": "JAVA_*"}, "HARE_BASH_ENV", id="bash-env-wildcard"),
        pytest.param({"HARE_BASH_ENV": "A B"}, "HARE_BASH_ENV", id="bash-env-space"),
        pytest.param({"HARE_APPROVAL_TIMEOUT": "0"}, "HARE_APPROVAL_TIMEOUT", id="approval-zero"),
        pytest.param({"HARE_MAX_STEPS": "0"}, "HARE_MAX_STEPS", id="max-steps-zero"),
        pytest.param({"HARE_WS_HOST": "0.0.0.0"}, "HARE_WS_HOST", id="ws-host-not-loopback"),
        pytest.param({"HARE_WS_HOST": "hare.local"}, "HARE_WS_HOST", id="ws-host-a-name"),
        pytest.param({"HARE_WS_PORT": "70000"}, "HARE_WS_PORT", id="ws-port-too-big"),
        pytest.param(
            {"HARE_WS_ORIGINS": "hare.example"}, "HARE_WS_ORIGINS", id="ws-origin-no-scheme"
        ),
        pytest.param(
            {"HARE_WS_ORIGINS": "https://hare.example/app"}, "HARE_WS_ORIGINS", id="ws-origin-path"
        ),
    ],
)
def test_bad_value_names_the_variable(environ: dict[str, str], variable: str) -> None:
    with pytest.raises(ConfigError, match=variable):
        load_config(environ)


SANDBOXED = {
    "HARE_SANDBOX": "k8s",
    "HARE_CLONE_DIR": "/workspace",
    "HARE_SANDBOX_TEMPLATE": "/etc/hare/sandbox.json",
    "HARE_SANDBOX_NETWORK_PROBE": "10.96.0.1:443",
}


def test_sandboxes_are_off_unless_asked_for() -> None:
    assert load_config({}).sandbox == "off"
    config = load_config({**SANDBOXED, "HARE_SANDBOX": " K8S "})
    assert (config.sandbox, config.sandbox_max) == ("k8s", 3)
    assert (config.sandbox_start_timeout_s, config.sandbox_idle_minutes) == (60, 15)


@pytest.mark.parametrize("name", sorted(SANDBOXED.keys() - {"HARE_SANDBOX"}))
def test_sandboxes_need_their_settings(name: str) -> None:
    with pytest.raises(ConfigError, match=f"HARE_SANDBOX=.*needs {name}"):
        load_config({**SANDBOXED, name: ""})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HARE_SANDBOX", "docker"),
        ("HARE_SANDBOX_NETWORK_PROBE", "10.96.0.1"),
        ("HARE_SANDBOX_MAX", "0"),
        ("HARE_SANDBOX_START_TIMEOUT", "0"),
        ("HARE_SANDBOX_IDLE_MINUTES", "nan"),
    ],
)
def test_a_bad_sandbox_setting_is_named(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_config({**SANDBOXED, name: value})


# clean_env comes from tests/unit/conftest.py (shared with tests/unit/cli/test_ping.py).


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


def test_get_config_reports_which_dotenv_it_read(clean_env: Path) -> None:
    (clean_env / ".env").write_text("HARE_PORT=7505\n")

    get_config()

    assert Path(find_env_file()) == clean_env / ".env"


# ---------------------------------------------------------------- logging settings


def test_log_defaults() -> None:
    config = Config()

    assert config.log_level == "INFO"
    assert config.log_format == "text"
    assert config.log_dir == Path.home() / ".hare" / "logs"


def test_session_dir_default_empty_and_home() -> None:
    assert Config().session_dir == Path.home() / ".hare" / "sessions"
    assert load_config({"HARE_SESSION_DIR": ""}).session_dir is None
    assert load_config({"HARE_SESSION_DIR": "~/s"}).session_dir == Path.home() / "s"


def test_rules_default_empty_and_home() -> None:
    assert Config().rules == Path.home() / ".hare" / "rules.toml"
    assert load_config({"HARE_RULES": ""}).rules is None
    assert load_config({"HARE_RULES": "~/r.toml"}).rules == Path.home() / "r.toml"


def test_instructions_default_empty_and_home() -> None:
    assert Config().instructions == Path.home() / ".hare" / "HARE.md"
    assert load_config({"HARE_INSTRUCTIONS": ""}).instructions is None
    assert load_config({"HARE_INSTRUCTIONS": "~/me.md"}).instructions == Path.home() / "me.md"


def test_memory_dir_default_empty_and_home() -> None:
    assert Config().memory_dir == Path.home() / ".hare" / "memory"
    assert load_config({"HARE_MEMORY_DIR": ""}).memory_dir is None
    assert load_config({"HARE_MEMORY_DIR": "~/m"}).memory_dir == Path.home() / "m"


def test_skills_dir_default_empty_and_home() -> None:
    assert Config().skills_dir == Path.home() / ".hare" / "skills"
    assert load_config({"HARE_SKILLS_DIR": ""}).skills_dir is None
    assert load_config({"HARE_SKILLS_DIR": "~/s"}).skills_dir == Path.home() / "s"


def test_task_dir_default_empty_and_home() -> None:
    assert Config().task_dir == Path.home() / ".hare" / "tasks"
    assert load_config({"HARE_TASK_DIR": ""}).task_dir is None
    assert load_config({"HARE_TASK_DIR": "~/t"}).task_dir == Path.home() / "t"


def test_log_level_and_format_ignore_case() -> None:
    config = load_config({"HARE_LOG_LEVEL": "debug", "HARE_LOG_FORMAT": "JSON"})

    assert config.log_level == "DEBUG"
    assert config.log_format == "json"


def test_empty_log_dir_disables_the_file() -> None:
    assert load_config({"HARE_LOG_DIR": ""}).log_dir is None


def test_trace_is_off_unless_a_directory_is_given() -> None:
    assert Config().trace_dir is None
    assert load_config({"HARE_TRACE_DIR": ""}).trace_dir is None
    assert load_config({"HARE_TRACE_DIR": "~/t"}).trace_dir == Path.home() / "t"
    assert with_overrides(load_config({"HARE_TRACE_DIR": "/x"}), trace_dir="").trace_dir is None


def test_log_dir_expands_home() -> None:
    assert load_config({"HARE_LOG_DIR": "~/x"}).log_dir == Path.home() / "x"


# ---------------------------------------------------------------- command-line flags


def test_flags_override_and_none_means_not_given() -> None:
    base = load_config({"HARE_PORT": "7500", "HARE_LOG_FORMAT": "json"})

    config = with_overrides(base, port=7600, log_format=None)

    assert config.port == 7600
    assert config.log_format == "json"


def test_flag_can_disable_the_log_file() -> None:
    assert with_overrides(Config(), log_dir="").log_dir is None


def test_bad_flag_names_the_flag() -> None:
    with pytest.raises(ConfigError, match="--log-level"):
        with_overrides(Config(), log_level="LOUD")


# ---- the step limit


def test_max_steps_defaults_to_the_loops_own() -> None:
    assert Config().max_steps == DEFAULT_MAX_STEPS


def test_max_steps_is_read() -> None:
    assert load_config({"HARE_MAX_STEPS": "60"}).max_steps == 60


# ---- NVIDIA NIM


def test_nim_defaults() -> None:
    config = Config()
    assert config.nim_api_key is None
    assert config.nim_model == "z-ai/glm-5.3-flash"
    assert config.nim_base_url == "https://integrate.api.nvidia.com/v1"
    assert config.nim_max_tokens == DEFAULT_MAX_TOKENS  # the client's own default


def test_nim_max_tokens_is_read() -> None:
    assert load_config({"HARE_NIM_MAX_TOKENS": "16384"}).nim_max_tokens == 16384


def test_nim_api_key_is_read_from_its_provider_variable_and_never_shown() -> None:
    config = load_config({"NVIDIA_API_KEY": "nvapi-secret", "HARE_NIM_MODEL": "a/b"})
    assert config.nim_api_key is not None
    assert config.nim_api_key.get_secret_value() == "nvapi-secret"
    assert config.nim_model == "a/b"
    # The startup log prints model_dump(mode="json"); repr shows up in tracebacks.
    assert "nvapi-secret" not in str(config.model_dump(mode="json"))
    assert "nvapi-secret" not in repr(config)


def test_a_blank_nim_api_key_is_no_key() -> None:
    assert load_config({"NVIDIA_API_KEY": "  "}).nim_api_key is None


def test_an_error_about_a_secret_does_not_repeat_it() -> None:
    with pytest.raises(ConfigError) as error:
        with_overrides(Config(), nim_api_key=123)  # not a string: fails validation
    assert "123" not in str(error.value)
    assert "'***'" in str(error.value)


def test_bash_defaults_to_asking() -> None:
    config = load_config({})
    assert (config.bash, config.bash_env, config.approval_timeout_s) == ("ask", (), 600)


def test_bash_settings_are_read() -> None:
    config = load_config(
        {
            "HARE_BASH": "OFF",
            "HARE_WRITE": " Allow ",
            "HARE_BASH_ENV": " JAVA_HOME, GOPATH ,",
            "HARE_APPROVAL_TIMEOUT": "1.5",
        }
    )
    assert (config.bash, config.write, config.bash_env, config.approval_timeout_s) == (
        "off",
        "allow",
        ("JAVA_HOME", "GOPATH"),
        1.5,
    )


def test_bad_bash_env_says_what_is_wrong() -> None:
    with pytest.raises(ConfigError, match="no wildcards"):
        load_config({"HARE_BASH_ENV": "JAVA_*"})


def test_context_tokens_default_and_off() -> None:
    assert load_config({}).context_tokens == 128_000
    assert load_config({"HARE_CONTEXT_TOKENS": "0"}).context_tokens == 0
    assert load_config({"HARE_CONTEXT_TOKENS": "32000"}).context_tokens == 32_000


@pytest.mark.parametrize("tokens", ["4096", "1000"])
def test_the_context_must_leave_room_for_the_reply(tokens: str) -> None:
    with pytest.raises(ConfigError, match=r"HARE_CONTEXT_TOKENS.*HARE_NIM_MAX_TOKENS"):
        load_config({"HARE_CONTEXT_TOKENS": tokens, "HARE_NIM_MAX_TOKENS": "4096"})


def test_a_negative_context_is_refused() -> None:
    with pytest.raises(ConfigError, match="HARE_CONTEXT_TOKENS"):
        load_config({"HARE_CONTEXT_TOKENS": "-1"})

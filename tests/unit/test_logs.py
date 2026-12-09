"""Log formats (text / json) and destinations (stream + rotating file)."""

import io
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from hare_code.config import Config
from hare_code.logs import JsonFormatter, TextFormatter, configure_logging


def make_record(**extra: object) -> logging.LogRecord:
    record = logging.makeLogRecord(
        {"name": "hare.test", "levelno": logging.INFO, "levelname": "INFO", "msg": "hello %s"}
    )
    record.args = ("world",)
    record.__dict__.update(extra)
    return record


def test_text_has_timestamp_level_logger_and_message() -> None:
    line = TextFormatter().format(make_record())

    timestamp, rest = line.split(" ", 1)
    assert timestamp[:4].isdigit() and "T" in timestamp  # ISO 8601
    assert rest == "INFO hare.test: hello world"


def test_text_appends_extras_as_key_value() -> None:
    line = TextFormatter().format(make_record(port=7437, config={"host": "127.0.0.1"}))

    assert line.endswith(' port=7437 config={"host": "127.0.0.1"}')


@pytest.mark.parametrize(
    ("value", "rendered"),
    [
        pytest.param("plain", "plain", id="plain-stays-bare"),
        pytest.param("/tmp/檔案.log", "/tmp/檔案.log", id="non-ascii-stays-bare"),
        pytest.param("/a b", '"/a b"', id="space"),
        pytest.param("x\nERROR fake: injected", '"x\\nERROR fake: injected"', id="newline"),
        pytest.param("a=b", '"a=b"', id="equals"),
        pytest.param('say"hi"', '"say\\"hi\\""', id="quote"),
        pytest.param("", '""', id="empty"),
    ],
)
def test_text_quotes_string_extras_only_when_bare_would_be_ambiguous(
    value: str, rendered: str
) -> None:
    line = TextFormatter().format(make_record(path=value))

    assert line.endswith(f" path={rendered}")
    assert "\n" not in line  # one record, one line: an extra cannot forge another entry


def test_json_is_one_object_with_fixed_keys_and_extras() -> None:
    entry = json.loads(JsonFormatter().format(make_record(port=7437)))

    assert entry["level"] == "INFO"
    assert entry["logger"] == "hare.test"
    assert entry["msg"] == "hello world"
    assert entry["port"] == 7437
    assert "ts" in entry


def test_json_extras_cannot_overwrite_fixed_keys() -> None:
    entry = json.loads(JsonFormatter().format(make_record(level="spoofed")))

    assert entry["level"] == "INFO"


def test_json_keeps_a_traceback_on_one_line() -> None:
    record = make_record()
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record.exc_info = sys.exc_info()

    line = JsonFormatter().format(record)

    assert "\n" not in line
    assert "RuntimeError: boom" in json.loads(line)["exc"]


@pytest.fixture
def root_logger() -> Iterator[logging.Logger]:
    """Restore the root logger's handlers and level after configure_logging."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield root
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def test_logs_go_to_stream_and_file(root_logger: logging.Logger, tmp_path: Path) -> None:
    stream = io.StringIO()
    config = Config(log_dir=tmp_path / "logs", log_format="json")

    log_file = configure_logging(config, "agent.log", stream)
    logging.getLogger("hare.test").info("hi", extra={"n": 1})

    assert log_file == tmp_path / "logs" / "agent.log"
    from_stream = json.loads(stream.getvalue())
    from_file = json.loads(log_file.read_text())
    assert from_stream["msg"] == from_file["msg"] == "hi"
    assert from_file["n"] == 1


def test_no_log_dir_means_stream_only(root_logger: logging.Logger) -> None:
    stream = io.StringIO()

    assert configure_logging(Config(log_dir=None), "agent.log", stream) is None
    logging.getLogger("hare.test").info("hi")

    assert "hi" in stream.getvalue()


def test_without_the_stream_logs_go_to_the_file_only(
    root_logger: logging.Logger, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(Config(log_dir=tmp_path), "chat.log", to_stream=False)
    logging.getLogger("hare.test").warning("to the file")

    assert "to the file" in (tmp_path / "chat.log").read_text()
    assert capsys.readouterr().err == ""


def test_without_stream_or_file_records_are_dropped_not_printed(
    root_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    assert configure_logging(Config(log_dir=None), "chat.log", to_stream=False) is None
    logging.getLogger("hare.test").error("nowhere")

    assert capsys.readouterr().err == ""  # not logging's last-resort stderr handler


def test_level_filters_records(root_logger: logging.Logger) -> None:
    stream = io.StringIO()
    configure_logging(Config(log_dir=None, log_level="WARNING"), "agent.log", stream)

    logging.getLogger("hare.test").info("quiet")
    logging.getLogger("hare.test").warning("loud")

    assert "quiet" not in stream.getvalue()
    assert "loud" in stream.getvalue()


def test_file_rotates_at_max_bytes(root_logger: logging.Logger, tmp_path: Path) -> None:
    config = Config(log_dir=tmp_path, log_max_bytes=1024, log_backup_count=2)
    configure_logging(config, "agent.log", io.StringIO())

    for i in range(100):
        logging.getLogger("hare.test").info("line %d %s", i, "x" * 50)

    files = sorted(tmp_path.iterdir())
    assert [p.name for p in files] == ["agent.log", "agent.log.1", "agent.log.2"]
    assert all(p.stat().st_size <= 1024 for p in files)


def test_configuring_again_replaces_handlers(root_logger: logging.Logger) -> None:
    first, second = io.StringIO(), io.StringIO()
    configure_logging(Config(log_dir=None), "agent.log", first)
    configure_logging(Config(log_dir=None), "agent.log", second)

    logging.getLogger("hare.test").info("once")

    assert first.getvalue() == ""
    assert second.getvalue().count("once") == 1

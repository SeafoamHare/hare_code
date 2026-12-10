"""Logging setup for long-running processes (`hare-core`, `hare chat`, `hare tui`).

Two formats, chosen by `HARE_LOG_FORMAT` / `--log-format`, applied to every destination:

    text  2026-12-04T18:10:00.123+08:00 INFO hare_code.core.app: listening port=7437
    json  {"port": 7437, "ts": "2026-12-04T18:10:00.123+08:00", "level": "INFO", ...}

Fields passed with `extra=` appear as `key=value` in text and as top-level keys in json,
so `log.info("listening", extra={"port": 7437})` stays greppable and machine-readable.

Destinations: stderr always (stdout stays free in case a transport ever needs it), plus a
size-rotated file under `log_dir` unless that is disabled.
"""

import json
import logging
import logging.handlers
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from hare_code.config import Config

# Every attribute a bare LogRecord has; anything else on a record came from `extra=`.
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


def _timestamp(record: logging.LogRecord) -> str:
    """Local time with UTC offset and milliseconds: sortable and unambiguous."""
    return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in vars(record).items() if k not in _RECORD_ATTRS}


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _text_value(value: Any) -> str:
    """An extra's value for `key=value`: bare when unambiguous, otherwise JSON.

    A bare string with a space, '=', a quote or a newline would make the line
    unparseable, or let the value forge a second log entry; JSON quotes and escapes it.
    """
    if isinstance(value, bool | int | float):
        return str(value)
    if isinstance(value, str) and value and not any(_needs_quoting(c) for c in value):
        return value
    return _to_json(value)


def _needs_quoting(char: str) -> bool:
    return char.isspace() or char in '="\\' or not char.isprintable()


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = f"{_timestamp(record)} {record.levelname} {record.name}: {record.getMessage()}"
        for key, value in _extras(record).items():
            line += f" {key}={_text_value(value)}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Extras cannot overwrite the fixed keys."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            **_extras(record),
            "ts": _timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return _to_json(entry)


def make_formatter(log_format: str) -> logging.Formatter:
    return JsonFormatter() if log_format == "json" else TextFormatter()


class _Owned:
    """Marks handlers installed here, so configure_logging can run again (tests) cleanly."""


class _StreamHandler(logging.StreamHandler[TextIO], _Owned):
    pass


class _NullHandler(logging.NullHandler, _Owned):
    pass


class _RotatingFileHandler(logging.handlers.RotatingFileHandler, _Owned):
    pass


def configure_logging(
    config: Config, file_name: str, stream: TextIO | None = None, *, to_stream: bool = True
) -> Path | None:
    """Send the root logger to `stream` (stderr) and, if config.log_dir is set, a rotating file.

    to_stream=False skips the stream, for commands whose stdout and stderr belong to the
    user (`hare chat`); with no log_dir either, records are dropped, not printed.

    Returns the log file's path, or None when file logging is off. Raises OSError when
    the directory or file cannot be created; the caller reports it and exits.
    """
    formatter = make_formatter(config.log_format)
    handlers: list[logging.Handler] = [_StreamHandler(stream or sys.stderr)] if to_stream else []

    log_file: Path | None = None
    if config.log_dir is not None:
        config.log_dir.mkdir(parents=True, exist_ok=True)
        log_file = config.log_dir / file_name
        handlers.append(
            _RotatingFileHandler(
                log_file,
                maxBytes=config.log_max_bytes,
                backupCount=config.log_backup_count,
                encoding="utf-8",
            )
        )

    if not handlers:
        # With no handler at all, logging falls back to printing warnings on stderr.
        handlers.append(_NullHandler())

    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _Owned)]:
        root.removeHandler(old)
        old.close()
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(config.log_level)
    return log_file

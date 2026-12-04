"""Runtime settings shared by `hare` and `hare-core`.

Precedence, highest first: command-line flag > environment variable > the nearest
`.env` in the current directory or a parent > the defaults in `protocol.transport`.
Flags are applied by the callers (argparse defaults come from here), so this module
only knows the last three.

Lives at the package top level, not in protocol: reading the environment is I/O.
"""

import functools
import os
from collections.abc import Mapping

from dotenv import find_dotenv, load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hare_code.protocol.transport import DEFAULT_HOST, DEFAULT_PORT

# field name -> environment variable
_ENV_VARS = {"host": "HARE_HOST", "port": "HARE_PORT"}


class ConfigError(ValueError):
    """A setting is present but unusable; the message names the variable."""


class Config(BaseModel):
    # Not strict: environment values are always strings, "7437" must become 7437.
    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str = Field(default=DEFAULT_HOST, min_length=1)
    port: int = Field(default=DEFAULT_PORT, ge=0, le=65535)


def load_config(environ: Mapping[str, str]) -> Config:
    """Build a Config from an environment mapping. Pure: no files, no os.environ."""
    values = {field: environ[var] for field, var in _ENV_VARS.items() if var in environ}
    try:
        return Config.model_validate(values)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = str(error["loc"][0])
        raise ConfigError(f"{_ENV_VARS[field]}={values[field]!r}: {error['msg']}") from exc


@functools.cache
def get_config() -> Config:
    """The process-wide config, read once.

    `.env` never overrides a variable already set in the real environment.
    Tests that change the environment must call `get_config.cache_clear()`.
    """
    load_dotenv(find_dotenv(usecwd=True))
    return load_config(os.environ)

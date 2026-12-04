"""Where messages travel: the agent's default address (docs/adr/0002-tcp-ndjson-transport.md).

Lives in protocol because both sides must agree on it; the CLI must not import core.
"""

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7437

"""Where messages travel and how big one may be (docs/adr/0002-tcp-ndjson-transport.md).

Lives in protocol because both sides must agree on it; the CLI must not import core.
"""

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7437

# The longest line either side will read, as the asyncio StreamReader `limit`. A line up
# to this many bytes, newline included, always fits. Past it the reader cannot find where
# the message ends, so it drops the connection. Raise it here, and both sides follow.
MAX_LINE_BYTES = 64 * 1024

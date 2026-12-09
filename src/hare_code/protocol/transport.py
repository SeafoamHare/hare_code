"""Where messages travel and how big one may be (docs/adr/0002-tcp-ndjson-transport.md).

Lives in protocol because both sides must agree on it; the CLI must not import core.
"""

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7437

# The longest line either side will read, as the asyncio StreamReader `limit`. A line up
# to this many bytes, newline included, always fits. Past it the reader cannot find where
# the message ends, so it drops the connection. Raise it here, and both sides follow.
#
# 1 MiB since S2: events carry the model's replies and the user's text, which a pasted
# file can push past the old 64 KiB. Tool results never travel whole (see
# events.PREVIEW_MAX_CHARS), so this is headroom, not a size anyone should aim for.
MAX_LINE_BYTES = 1024 * 1024

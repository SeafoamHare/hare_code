"""Who may open a WebSocket connection (docs/adr/0008-websocket-and-token-auth.md).

hare-core checks every WebSocket handshake before the connection is upgraded, so a
refused one never reaches the Dispatcher. Two checks, in this order:

    Origin          a browser always sends one: present and not in HARE_WS_ORIGINS -> 403
    Authorization   with HARE_TOKENS_FILE set: no `Bearer <token>`, or a token whose
                    hash is not in the file -> 401

Origin goes first, so a web page cannot even learn whether a token is right.

hare-core knows only the tokens' SHA-256 hashes, one per line in HARE_TOKENS_FILE. A
connection that gets in is known by its principal: the first 8 hex digits of its token's
hash. Logs and the trace name that, never the token.

Nothing here knows about websockets or HTTP: core.server asks WsGate and answers with the
status it gets.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

TOKEN_BYTES = 32  # secrets.token_urlsafe(32): 256 bits, too many to guess
PRINCIPAL_LENGTH = 8
_HASH = re.compile(r"[0-9a-f]{64}")
_BEARER = re.compile(r"bearer[ \t]+(\S+)[ \t]*", re.IGNORECASE)


class TokenFileError(Exception):
    """HARE_TOKENS_FILE cannot be used; the message says why, never what the line held."""


def new_token() -> str:
    """A fresh token for a client. Store only hash_token() of it."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    """What HARE_TOKENS_FILE holds for `token`: its SHA-256, 64 lowercase hex digits."""
    return hashlib.sha256(token.encode()).hexdigest()


def principal_of(digest: str) -> str:
    """How logs and the trace name a token: enough of its hash to tell tokens apart."""
    return digest[:PRINCIPAL_LENGTH]


class TokenSet:
    """The hashes of the tokens that may connect. Several, so a token can be rotated."""

    def __init__(self, digests: Iterable[str]) -> None:
        self._digests = tuple(dict.fromkeys(digests))  # without repeats, in order
        for digest in self._digests:
            if not _HASH.fullmatch(digest):
                raise ValueError("a token hash is 64 lowercase hex digits (SHA-256)")

    @classmethod
    def load(cls, path: Path) -> "TokenSet":
        """Read HARE_TOKENS_FILE: one hash per line; blank lines and # comments are skipped.

        Raises TokenFileError. A bad line is named by its number only: if someone put a
        token there by mistake, repeating it would put it in the log.
        """
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
            raise TokenFileError(f"cannot read {path}: {reason}") from None
        digests: list[str] = []
        for number, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if not _HASH.fullmatch(line):
                raise TokenFileError(
                    f"{path} line {number}: not a token hash (64 lowercase hex digits, the "
                    "SHA-256 of the token; the file must never hold the token itself)"
                )
            digests.append(line)
        return cls(digests)

    def __len__(self) -> int:
        return len(self._digests)

    def principal(self, token: str) -> str | None:
        """The principal for `token`, or None when it is not one of ours.

        Compares against every hash, with compare_digest, without stopping at a match:
        how long it takes says nothing about which hash, or how much of one, matched.
        """
        digest = hash_token(token).encode()
        found: str | None = None
        for known in self._digests:
            if hmac.compare_digest(known.encode(), digest):
                found = known
        return principal_of(found) if found is not None else None


@dataclass(frozen=True)
class Verdict:
    """What WsGate says about one handshake.

    status None: let it in, as `principal` (None when no token is required).
    Otherwise refuse it with that status; `reason` is for the log and the response body,
    and never holds the token.
    """

    status: HTTPStatus | None
    principal: str | None = None
    reason: str = ""

    @property
    def admitted(self) -> bool:
        return self.status is None


class WsGate:
    """The WebSocket handshake's checks (module docstring).

    tokens None: no token is asked for, which hare-core allows only on loopback (config).
    origins: the Origin values allowed, as given in HARE_WS_ORIGINS; empty refuses all.
    """

    def __init__(self, tokens: TokenSet | None = None, origins: Iterable[str] = ()) -> None:
        self._tokens = tokens
        self._origins = frozenset(origin.lower() for origin in origins)

    @property
    def needs_token(self) -> bool:
        return self._tokens is not None

    def check(self, origin: str | None, authorization: str | None) -> Verdict:
        if origin is not None and origin.strip().lower() not in self._origins:
            # Only the browser's Origin goes in the reason: it is not a secret.
            return Verdict(HTTPStatus.FORBIDDEN, reason=f"Origin {origin!r} is not allowed")
        if self._tokens is None:
            return Verdict(None)
        if authorization is None:
            return Verdict(HTTPStatus.UNAUTHORIZED, reason="no Authorization header")
        match = _BEARER.fullmatch(authorization)
        if match is None:
            return Verdict(HTTPStatus.UNAUTHORIZED, reason="Authorization is not a Bearer token")
        principal = self._tokens.principal(match.group(1))
        if principal is None:
            return Verdict(HTTPStatus.UNAUTHORIZED, reason="unknown token")
        return Verdict(None, principal=principal)

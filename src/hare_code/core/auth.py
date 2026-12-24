"""Who may open a WebSocket connection (docs/adr/0008-websocket-and-token-auth.md).

hare-core checks every WebSocket handshake before the connection is upgraded, so a
refused one never reaches the Dispatcher. Two checks, in this order:

    Origin          a browser always sends one: present and not in HARE_WS_ORIGINS -> 403
    Authorization   with HARE_TOKENS_FILE set: no `Bearer <token>`, or a token whose
                    hash is not in the file -> 401

Origin goes first, so a web page cannot even learn whether a token is right.

hare-core knows only the tokens' SHA-256 hashes, one per line in HARE_TOKENS_FILE, each
with the name of whose it is: `<hash> <name>`. A connection that gets in has an Identity:

    principal   which token: the first 8 hex digits of its hash. Logs and the trace name
                that, never the token.
    owner       whose token: the name. Its sessions are that owner's (docs/adr/0014), and
                stay so when the token is replaced by another with the same name. A line
                without a name is from before names: the principal stands in for it.

Nothing here knows about websockets or HTTP: core.server asks WsGate and answers with the
status it gets.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

TOKEN_BYTES = 32  # secrets.token_urlsafe(32): 256 bits, too many to guess
PRINCIPAL_LENGTH = 8
_HASH = re.compile(r"[0-9a-f]{64}")
# Also a directory name (the owner's memory), on file systems that ignore case too.
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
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


def is_name(text: str) -> bool:
    """Whether HARE_TOKENS_FILE may give `text` as a token's name."""
    return _NAME.fullmatch(text) is not None


@dataclass(frozen=True, slots=True)
class Identity:
    """Who a token lets in: which token it was, and whose (module docstring)."""

    principal: str
    owner: str


class TokenSet:
    """The hashes of the tokens that may connect, and whose each is. One name may have
    several, so a token can be rotated."""

    def __init__(self, tokens: Iterable[str] | Mapping[str, str | None]) -> None:
        """tokens: hash -> name, or hashes alone, which have no names."""
        self._names: dict[str, str | None] = (
            dict(tokens) if isinstance(tokens, Mapping) else dict.fromkeys(tokens)
        )
        for digest, name in self._names.items():
            if not _HASH.fullmatch(digest):
                raise ValueError("a token hash is 64 lowercase hex digits (SHA-256)")
            if name is not None and not is_name(name):
                raise ValueError("a token's name is lowercase letters, digits, '.', '_', '-'")

    @classmethod
    def load(cls, path: Path) -> "TokenSet":
        """Read HARE_TOKENS_FILE: a hash per line, and a name after it; blank lines and
        # comments are skipped.

        Raises TokenFileError. A bad line is named by its number only: if someone put a
        token there by mistake, repeating it would put it in the log.
        """
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
            raise TokenFileError(f"cannot read {path}: {reason}") from None
        names: dict[str, str | None] = {}
        for number, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            digest, *rest = line.split()
            if not _HASH.fullmatch(digest):
                raise TokenFileError(
                    f"{path} line {number}: not a token hash (64 lowercase hex digits, the "
                    "SHA-256 of the token; the file must never hold the token itself)"
                )
            if len(rest) > 1 or not all(map(is_name, rest)):
                raise TokenFileError(
                    f"{path} line {number}: after the hash comes one name at most, of up to 63 "
                    "lowercase letters, digits, '.', '_' and '-', the first a letter or digit"
                )
            name = rest[0] if rest else None
            if names.setdefault(digest, name) != name:
                raise TokenFileError(
                    f"{path} line {number}: an earlier line names this token's owner differently"
                )
            names[digest] = name
        return cls(names)

    def __len__(self) -> int:
        return len(self._names)

    @property
    def names(self) -> Mapping[str, str | None]:
        """hash -> name; None for one from before names."""
        return self._names

    def identify(self, token: str) -> Identity | None:
        """Whom `token` lets in, or None when it is not one of ours.

        Compares against every hash, with compare_digest, without stopping at a match:
        how long it takes says nothing about which hash, or how much of one, matched.
        """
        digest = hash_token(token).encode()
        found: str | None = None
        for known in self._names:
            if hmac.compare_digest(known.encode(), digest):
                found = known
        if found is None:
            return None
        principal = principal_of(found)
        return Identity(principal, self._names[found] or principal)


@dataclass(frozen=True)
class Verdict:
    """What WsGate says about one handshake.

    status None: let it in, as `identity` (None when no token is required).
    Otherwise refuse it with that status; `reason` is for the log and the response body,
    and never holds the token.
    """

    status: HTTPStatus | None
    identity: Identity | None = None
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
        identity = self._tokens.identify(match.group(1))
        if identity is None:
            return Verdict(HTTPStatus.UNAUTHORIZED, reason="unknown token")
        return Verdict(None, identity)

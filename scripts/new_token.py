"""Make a hare-core token: `new_token.py NAME TOKEN_FILE HASH_FILE [CURRENT_HASH_FILE]`.

Used by k8s-token.sh and cloud-token.sh. One process makes the token and its hash, so the
token is never passed to another. The caller sets the umask.

HASH_FILE gets the hashes hare-core is to know from now on: the new one, and what
CURRENT_HASH_FILE has of other people. NAME's earlier tokens are left out, so they stop
working. A hash without a name is from before names (docs/adr/0014), when there was one
user: the token of `default` replaces those too, and anyone else's leaves them alone.
"""

import sys
from pathlib import Path

from hare_code.core.auth import TokenFileError, TokenSet, hash_token, is_name, new_token

DEFAULT_NAME = "default"


def main(argv: list[str]) -> str | None:
    """What went wrong, or None."""
    if len(argv) not in (3, 4):
        return "usage: new_token.py NAME TOKEN_FILE HASH_FILE [CURRENT_HASH_FILE]"
    name, token_file, hash_file = argv[0], Path(argv[1]), Path(argv[2])
    if not is_name(name):
        return (
            f"TOKEN_NAME={name!r}: a name is up to 63 lowercase letters, digits, '.', '_' and "
            "'-', the first a letter or digit"
        )
    kept: dict[str, str | None] = {}
    if len(argv) == 4:
        try:
            current = TokenSet.load(Path(argv[3]))
        except TokenFileError as exc:
            return f"the hashes hare-core has now: {exc}"
        replaced = {name, None} if name == DEFAULT_NAME else {name}
        kept = {digest: who for digest, who in current.names.items() if who not in replaced}
    token = new_token()
    lines = [f"{digest} {who}" if who else digest for digest, who in kept.items()]
    lines.append(f"{hash_token(token)} {name}")
    token_file.write_text(token + "\n")
    hash_file.write_text("\n".join(lines) + "\n")
    others = sorted({who or "(no name)" for who in kept.values()})
    if others:
        print(f"Tokens of others still work: {', '.join(others)}.", file=sys.stderr)
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

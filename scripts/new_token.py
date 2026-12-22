"""Make a hare-core token: `new_token.py TOKEN_FILE HASH_FILE`.

Used by k8s-token.sh and cloud-token.sh. One process makes the token and its hash, so the
token is never passed to another. The caller sets the umask.
"""

import sys
from pathlib import Path

from hare_code.core.auth import hash_token, new_token

token = new_token()
Path(sys.argv[1]).write_text(token + "\n")
Path(sys.argv[2]).write_text(hash_token(token) + "\n")

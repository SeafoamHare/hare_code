#!/usr/bin/env bash
# Make a new token for hare-core on AKS (docs/design/cloud-native-phase4.md 3.7), run by
# `make cloud-token` and, when the Key Vault has none, by `make cloud-up`.
#
# The token is shown once: printed, or written to TOKEN_OUT (mode 600) when that is set.
# Only its SHA-256 goes to Key Vault, next to the name TOKEN_NAME (default: default), whose
# sessions it reaches (docs/adr/0014). That name's earlier tokens stop working once hare-core
# has restarted, other names' stay. A hare-core from before names does not start with one:
# bring the new image online first (docs/design/cloud-native-phase5.md 3.9).
#
# Needs: CONTEXT, `az login`, and a cluster from `make cloud-up` on this machine. The token
# never appears in argv or a log.
set -euo pipefail

: "${CONTEXT:?}"
cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

use_subscription
vault="$(tf_output "$AKS" key_vault_name)"
need_cluster

tmp="$(mktemp -d "${TMPDIR:-/tmp}/hare-token.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
umask 077
# Key Vault has none yet when `make cloud-up` runs this.
: >"$tmp/current"
secrets="$(vault_secret list --vault-name "$vault" --query '[].name' --output tsv)"
if grep -qx hare-auth-tokens <<<"$secrets"; then
    rm "$tmp/current" # `download` does not write over a file
    vault_secret download --vault-name "$vault" --name hare-auth-tokens \
        --file "$tmp/current" --output none
fi
uv run --frozen python scripts/new_token.py \
    "${TOKEN_NAME:-default}" "$tmp/token" "$tmp/tokens" "$tmp/current"

vault_secret set --vault-name "$vault" --name hare-auth-tokens --file "$tmp/tokens" --output none

# Handed over only now, so a failed upload leaves the file with the old token alone, and
# before the restart, so a failure there does not lose the new one.
if [[ -n "${TOKEN_OUT:-}" ]]; then
    mkdir -p "$(dirname "$TOKEN_OUT")"
    mv -f "$tmp/token" "$TOKEN_OUT"
    echo "Token written to $TOKEN_OUT (shown nowhere else)." >&2
else
    echo "New token (shown only now; keep it, e.g. in ~/.hare/token, and export HARE_TOKEN):" >&2
    cat "$tmp/token"
fi

roll_out hare-auth tokens "$tmp/tokens"

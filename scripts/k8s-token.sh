#!/usr/bin/env bash
# Make a new hare-core token (docs/design/cloud-native-phase3.md 3.3), run by
# `make k8s-token` and, when the Secret is missing, by `make k8s-up`.
#
# The token is shown once: printed, or written to TOKEN_OUT (mode 600) when that is set.
# Only its SHA-256 goes into the Secret, written with kubectl so Helm never holds it. The
# Secret holds this one hash, so earlier tokens stop working; hare-core reads it only at
# start, so the StatefulSet is restarted when it exists.
#
# Needs: CONTEXT, NAMESPACE, RELEASE, SECRET. The token never appears in argv or a log.
set -euo pipefail

: "${CONTEXT:?}" "${NAMESPACE:?}" "${RELEASE:?}" "${SECRET:?}"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/hare-token.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
chmod 700 "$tmp"

# One process makes the token and its hash, so the token is never passed to another.
token_file="${TOKEN_OUT:-$tmp/token}"
[[ -z "${TOKEN_OUT:-}" ]] || mkdir -p "$(dirname "$TOKEN_OUT")"
(umask 077 && uv run --frozen python -c '
import sys
from pathlib import Path
from hare_code.core.auth import hash_token, new_token
token = new_token()
Path(sys.argv[1]).write_text(token + "\n")
Path(sys.argv[2]).write_text(hash_token(token) + "\n")
' "$token_file" "$tmp/tokens")

kubectl --context "$CONTEXT" -n "$NAMESPACE" create secret generic "$SECRET" \
    --from-file=tokens="$tmp/tokens" --dry-run=client -o yaml \
    | kubectl --context "$CONTEXT" -n "$NAMESPACE" apply -f - >/dev/null
kubectl --context "$CONTEXT" -n "$NAMESPACE" label secret "$SECRET" \
    app.kubernetes.io/managed-by=make-k8s-token --overwrite >/dev/null

if kubectl --context "$CONTEXT" -n "$NAMESPACE" get statefulset "$RELEASE" >/dev/null 2>&1; then
    kubectl --context "$CONTEXT" -n "$NAMESPACE" rollout restart "statefulset/$RELEASE" >/dev/null
    echo "hare-core is restarting to read the new hash; earlier tokens no longer work." >&2
fi

if [[ -n "${TOKEN_OUT:-}" ]]; then
    echo "Token written to $TOKEN_OUT (shown nowhere else)." >&2
else
    echo "New token (shown only now; keep it, e.g. in ~/.hare/token, and export HARE_TOKEN):" >&2
    cat "$token_file"
fi

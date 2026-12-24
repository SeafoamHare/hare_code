#!/usr/bin/env bash
# Make a new hare-core token (docs/design/cloud-native-phase3.md 3.3), run by
# `make k8s-token` and, when the Secret is missing, by `make k8s-up`.
#
# The token is shown once: printed, or written to TOKEN_OUT (mode 600) when that is set.
# Only its SHA-256 goes into the Secret, written with kubectl so Helm never holds it, next to
# the name TOKEN_NAME (default: default), whose sessions it reaches (docs/adr/0014). That
# name's earlier tokens stop working, other names' stay; hare-core reads the Secret only at
# start, so the StatefulSet is restarted when it exists. A hare-core from before names does
# not start with one: upgrade it first.
#
# Needs: CONTEXT, NAMESPACE, RELEASE, SECRET. The token never appears in argv or a log.
set -euo pipefail

: "${CONTEXT:?}" "${NAMESPACE:?}" "${RELEASE:?}" "${SECRET:?}"

name="${TOKEN_NAME:-default}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/hare-token.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
chmod 700 "$tmp"

token_file="${TOKEN_OUT:-$tmp/token}"
[[ -z "${TOKEN_OUT:-}" ]] || mkdir -p "$(dirname "$TOKEN_OUT")"
# Empty when there is no Secret yet.
kubectl --context "$CONTEXT" -n "$NAMESPACE" get secret "$SECRET" --ignore-not-found \
    -o jsonpath='{.data.tokens}' | base64 -d >"$tmp/current"
(umask 077 && uv run --frozen python scripts/new_token.py \
    "$name" "$token_file" "$tmp/tokens" "$tmp/current")

kubectl --context "$CONTEXT" -n "$NAMESPACE" create secret generic "$SECRET" \
    --from-file=tokens="$tmp/tokens" --dry-run=client -o yaml \
    | kubectl --context "$CONTEXT" -n "$NAMESPACE" apply -f - >/dev/null
kubectl --context "$CONTEXT" -n "$NAMESPACE" label secret "$SECRET" \
    app.kubernetes.io/managed-by=make-k8s-token --overwrite >/dev/null

if kubectl --context "$CONTEXT" -n "$NAMESPACE" get statefulset "$RELEASE" >/dev/null 2>&1; then
    kubectl --context "$CONTEXT" -n "$NAMESPACE" rollout restart "statefulset/$RELEASE" >/dev/null
    echo "hare-core is restarting to read the new hash; earlier tokens of '$name' no longer work." >&2
fi

if [[ -n "${TOKEN_OUT:-}" ]]; then
    echo "Token written to $TOKEN_OUT (shown nowhere else)." >&2
else
    echo "New token (shown only now; keep it, e.g. in ~/.hare/token, and export HARE_TOKEN):" >&2
    cat "$token_file"
fi

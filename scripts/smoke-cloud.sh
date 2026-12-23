#!/usr/bin/env bash
# End-to-end smoke test for hare-core on AKS, from this machine over the public domain
# (docs/design/cloud-native-phase4.md 5.7), run by `make cloud-smoke`. It never runs in CI:
# CI holds no cluster credentials, and its IP addresses are not on the allow list.
#
# It restarts the live hare-core once, which disconnects whoever is using it. The session and
# clone it makes are deleted when it passes.
#
#   1. The Pod runs the image digest that is on main.
#   2. `hare ping` over wss:// with no --ca-file, so with the real certificate.
#   3. One `hare chat --repo` turn, with the fake LLM.
#   4. No token -> 401.
#   5. The Pod cannot reach Azure's IMDS and WireServer. Step 3 has shown that it does reach
#      the internet, so a timeout here is the NetworkPolicy.
#   6. `kubectl rollout restart`, then `--resume`: the session and its clone are still there.
#
# Needs: CONTEXT, this machine's address in infra/bootstrap/allowed-ips, and the token in
# TOKEN_FILE (~/.hare/token).
set -euo pipefail

: "${CONTEXT:?}"
cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

VALUES=deploy/envs/aks/hare-core.yaml
POD=hare-core-0
TOKEN_FILE="${TOKEN_FILE:-$HOME/.hare/token}"
REPO_URL=https://github.com/octocat/Hello-World.git
TOTAL_STEPS=6

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hare-cloud-smoke.XXXXXX")"
CLUSTER_OK=""

step() {
    printf '[cloud-smoke] %s\n' "$*"
}

fail() {
    printf '[cloud-smoke] FAIL: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    local rc=$?
    set +e
    if [[ "$rc" -ne 0 && -n "$CLUSTER_OK" ]]; then
        printf '\n[cloud-smoke] --- applications, pods, events, log ---\n' >&2
        kctl -n argocd get applications >&2
        kctl -n hare get pods -o wide >&2
        kctl -n hare get events --sort-by=.lastTimestamp 2>&1 | tail -n 15 >&2
        kctl -n hare logs "$POD" --tail=50 >&2
    fi
    rm -rf "$TMP_DIR"
    exit "$rc"
}
trap cleanup EXIT

kexec() {
    kctl -n hare exec "$POD" -- "$@"
}

# HARE_TOKEN would win over, or stand in for, what each step passes.
hare_cli() {
    env -u HARE_TOKEN HARE_LOG_DIR="" uv run --frozen hare "$@"
}

remote() {
    local command="$1"
    shift
    hare_cli "$command" --url "$URL" --token-file "$TOKEN_FILE" "$@"
}

[[ -f "$TOKEN_FILE" ]] || fail "no token in $TOKEN_FILE; name another file with TOKEN_FILE"
need_cluster
CLUSTER_OK=yes

# What Argo CD deploys is main on GitHub, not this checkout.
git fetch -q origin main
values="$(git show "FETCH_HEAD:$VALUES")"
host="$(sed -nE 's/^  hostname: ([a-z0-9.-]+)$/\1/p' <<<"$values")"
digest="$(sed -nE 's/^  digest: (sha256:[0-9a-f]{64})( .*)?$/\1/p' <<<"$values")"
[[ -n "$host" && -n "$digest" ]] || fail "no hostname or digest in $VALUES on main"
URL="wss://$host"

step "1/$TOTAL_STEPS The Pod runs the digest on main"
image_id="$(kctl -n hare get pod "$POD" -o jsonpath='{.status.containerStatuses[0].imageID}')"
[[ "${image_id##*@}" == "$digest" ]] \
    || fail "main has $digest, the Pod runs $image_id (Argo CD takes up to 3 minutes)"
step "    $image_id"

step "2/$TOTAL_STEPS ping $URL"
[[ "$(remote ping --timeout 10)" == pong ]] || fail "no pong"

step "3/$TOTAL_STEPS chat --repo $REPO_URL"
printf 'ls\n' | remote chat --llm echo --repo "$REPO_URL" \
    >"$TMP_DIR/turn1.out" 2>"$TMP_DIR/turn1.err" || fail "$(cat "$TMP_DIR/turn1.err")"
grep -qF README "$TMP_DIR/turn1.out" || fail "the clone has no README: $(cat "$TMP_DIR/turn1.out")"
session_file="$(sed -nE 's/^hare: hare-core is recording to (.*)$/\1/p' "$TMP_DIR/turn1.err")"
session_id="$(sed -nE 's/^\/data\/sessions\/[0-9-]+-(s-[0-9a-f]+)\.jsonl$/\1/p' <<<"$session_file")"
[[ -n "$session_id" ]] || fail "no session id in: $(cat "$TMP_DIR/turn1.err")"
step "    $session_id"

step "4/$TOTAL_STEPS No token"
if hare_cli ping --url "$URL" --timeout 10 >/dev/null 2>"$TMP_DIR/no-token.err"; then
    fail "connected without a token"
fi
grep -qF 'HTTP 401' "$TMP_DIR/no-token.err" || fail "expected 401: $(cat "$TMP_DIR/no-token.err")"

step "5/$TOTAL_STEPS IMDS and WireServer from the Pod"
probe='
import socket
for address in ("169.254.169.254", "168.63.129.16"):
    try:
        socket.create_connection((address, 80), timeout=4).close()
        print(address, "connected")
    except OSError as exc:
        print(address, type(exc).__name__)
'
blocked="$(kexec python3 -c "$probe")"
[[ "$(grep -c 'TimeoutError$' <<<"$blocked")" == 2 ]] || fail "expected two timeouts: $blocked"

step "6/$TOTAL_STEPS rollout restart, then --resume $session_id"
old_uid="$(kctl -n hare get pod "$POD" -o jsonpath='{.metadata.uid}')"
kctl -n hare rollout restart statefulset/hare-core >/dev/null
kctl -n hare rollout status statefulset/hare-core --timeout=180s >/dev/null
[[ "$(kctl -n hare get pod "$POD" -o jsonpath='{.metadata.uid}')" != "$old_uid" ]] \
    || fail "the Pod was not replaced"
# Envoy needs a moment to learn the new Pod's address.
for attempt in $(seq 1 30); do
    if [[ "$(remote ping --timeout 5 2>"$TMP_DIR/ping.err")" == pong ]]; then
        break
    fi
    [[ "$attempt" -lt 30 ]] || fail "no pong after the restart: $(cat "$TMP_DIR/ping.err")"
    sleep 1
done
printf 'ls\n' | remote chat --resume "$session_id" \
    >"$TMP_DIR/turn2.out" 2>"$TMP_DIR/turn2.err" || fail "$(cat "$TMP_DIR/turn2.err")"
grep -qF "hare: resumed $session_id" "$TMP_DIR/turn2.err" || fail "not resumed: $(cat "$TMP_DIR/turn2.err")"
grep -qF README "$TMP_DIR/turn2.out" || fail "the clone is gone: $(cat "$TMP_DIR/turn2.out")"

kexec rm -rf -- "/workspace/$session_id" "$session_file"
step "PASS"

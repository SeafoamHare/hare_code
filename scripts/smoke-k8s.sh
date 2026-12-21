#!/usr/bin/env bash
# End-to-end smoke test for hare-core on local Kubernetes (Phase 2.5.4).
#
# Uses its own isolated kind cluster (`hare-smoke` by default) so it never touches the
# developer's `hare` cluster or PVCs. Every kubectl/helm invocation pins the context
# explicitly. On failure, dumps Pod status, events, logs, and port-forward output before
# deleting the cluster.
#
# Verifies all 7 acceptance items in docs/design/cloud-native-phase2.md 5.4:
#   1. Install Helm chart into a `restricted` namespace until Ready; confirm root
#      filesystem is read-only and no ServiceAccount token is mounted.
#   2. Through `kubectl port-forward`, run `hare ping` -> pong and one round of
#      `hare chat`, recording the session id.
#   3. From another Pod in the same cluster, connecting to hare-core's Pod IP must fail.
#   4. `kubectl rollout restart`, wait for the new Pod Ready, then `hare chat --resume`
#      and confirm the same session file contains both turns.
#   5. Crash simulation: send SIGKILL to hare-core inside the container, wait for kubelet
#      to restart it, then `--resume` again.
#   6. Restart the Pod while a command (ignoring SIGTERM) is running: old Pod terminates
#      within 30s and the interrupted turn is recorded as `turn.cancelled`.
#   7. Background grandchild reclamation: confirm `tini` is PID 1, a backgrounded bash
#      child completes in < 1000ms, and `/proc` leaves 0 zombies.
#
# Set SMOKE_NO_BUILD=1 in CI to test a pre-built `hare-core:local` image without building
# a second time. Set K8S_SMOKE_KEEP_CLUSTER=1 when debugging locally to keep the cluster.

set -euo pipefail

CLUSTER="${K8S_SMOKE_CLUSTER:-hare-smoke}"
CONTEXT="kind-${CLUSTER}"
NAMESPACE="${K8S_SMOKE_NAMESPACE:-hare}"
RELEASE="${K8S_SMOKE_RELEASE:-hare-core}"
POD="${RELEASE}-0"
CHART="deploy/charts/hare-core"
KIND_CONFIG="deploy/kind/cluster-smoke.yaml"
IMAGE_REPO="${K8S_SMOKE_IMAGE_REPO:-hare-core}"
PEER_POD="smoke-peer-probe"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hare-k8s-smoke.XXXXXX")"
export KUBECONFIG="${TMP_DIR}/kubeconfig"
PF_LOG="${TMP_DIR}/port-forward.log"
PF_PID=""
BG_CHAT_PID=""
CLUSTER_CREATED=0

step() {
    printf '[k8s-smoke] %s\n' "$*"
}

fail() {
    printf '[k8s-smoke] FAIL: %s\n' "$*" >&2
    exit 1
}

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || fail "required command not found: $1"
}

kctl() {
    kubectl --context "$CONTEXT" "$@"
}

kctl_ns() {
    kubectl --context "$CONTEXT" -n "$NAMESPACE" "$@"
}

kexec() {
    kctl_ns exec "$POD" -- "$@"
}

kexec_in() {
    kctl_ns exec -i "$POD" -- "$@"
}

hare_cli() {
    HARE_LOG_DIR="" uv run --frozen hare "$@"
}

pick_free_port() {
    python3 -c '
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
'
}

stop_port_forward() {
    if [[ -n "$PF_PID" ]]; then
        kill "$PF_PID" >/dev/null 2>&1 || true
        wait "$PF_PID" >/dev/null 2>&1 || true
        PF_PID=""
    fi
}

start_port_forward() {
    stop_port_forward
    : >"$PF_LOG"
    kctl_ns port-forward "pod/${POD}" "${LOCAL_PORT}:7437" >"$PF_LOG" 2>&1 &
    PF_PID=$!

    local attempt
    for attempt in $(seq 1 100); do
        if ! kill -0 "$PF_PID" >/dev/null 2>&1; then
            printf '[k8s-smoke] port-forward exited unexpectedly:\n' >&2
            cat "$PF_LOG" >&2 || true
            fail "kubectl port-forward died before becoming ready"
        fi
        if python3 -c '
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.5)
try:
    s.connect(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
' "$LOCAL_PORT" >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.2
    done

    printf '[k8s-smoke] port-forward log:\n' >&2
    cat "$PF_LOG" >&2 || true
    fail "timed out waiting for port-forward on 127.0.0.1:${LOCAL_PORT}"
}

dump_diagnostics() {
    printf '\n[k8s-smoke] --- kubectl get pods,pvc,sts ---\n' >&2
    kctl_ns get pods,pvc,sts -o wide >&2 || true
    printf '\n[k8s-smoke] --- namespace events ---\n' >&2
    kctl_ns get events --sort-by=.lastTimestamp >&2 || true
    printf '\n[k8s-smoke] --- pod describe ---\n' >&2
    kctl_ns describe pod "$POD" >&2 || true
    printf '\n[k8s-smoke] --- pod logs (current) ---\n' >&2
    kctl_ns logs "$POD" --all-containers --tail=200 >&2 || true
    printf '\n[k8s-smoke] --- pod logs (previous) ---\n' >&2
    kctl_ns logs "$POD" --all-containers --previous --tail=200 >&2 || true
    if [[ -s "$PF_LOG" ]]; then
        printf '\n[k8s-smoke] --- port-forward log ---\n' >&2
        cat "$PF_LOG" >&2 || true
    fi
}

cleanup() {
    local rc=$?
    set +e
    if [[ -n "$BG_CHAT_PID" ]]; then
        kill "$BG_CHAT_PID" >/dev/null 2>&1 || true
        wait "$BG_CHAT_PID" >/dev/null 2>&1 || true
        BG_CHAT_PID=""
    fi
    stop_port_forward
    if [[ "$rc" -ne 0 && "$CLUSTER_CREATED" -eq 1 ]]; then
        dump_diagnostics
    fi
    rm -rf "$TMP_DIR"
    if [[ "${K8S_SMOKE_KEEP_CLUSTER:-0}" != "1" && "$CLUSTER_CREATED" -eq 1 ]]; then
        step "Cleaning up kind cluster '${CLUSTER}'"
        kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
    fi
    exit "$rc"
}
trap cleanup EXIT

for cmd in docker kind kubectl helm uv python3; do
    require_cmd "$cmd"
done

LOCAL_PORT="${K8S_SMOKE_PORT:-$(pick_free_port)}"

# 0. Prepare image and isolated kind cluster.
if [[ "${SMOKE_NO_BUILD:-0}" == "1" ]]; then
    step "0/7 Using pre-built hare-core:local image (SMOKE_NO_BUILD=1)"
    docker image inspect hare-core:local >/dev/null 2>&1 \
        || fail "SMOKE_NO_BUILD=1 set, but hare-core:local image does not exist"
else
    step "0/7 Building hare-core:local image"
    docker build -t hare-core:local .
fi

IMAGE_TAG="local-$(docker image inspect --format '{{.Id}}' hare-core:local | sed 's/^sha256://' | cut -c1-12)"
docker tag hare-core:local "${IMAGE_REPO}:${IMAGE_TAG}"

if kind get clusters | grep -qx "$CLUSTER"; then
    step "    Removing leftover kind cluster '${CLUSTER}'"
    kind delete cluster --name "$CLUSTER"
fi
step "    Creating isolated kind cluster '${CLUSTER}' and loading ${IMAGE_REPO}:${IMAGE_TAG}"
kind create cluster --name "$CLUSTER" --config "$KIND_CONFIG"
CLUSTER_CREATED=1
kind load docker-image "${IMAGE_REPO}:${IMAGE_TAG}" --name "$CLUSTER"

# 1. Install chart into restricted namespace; verify Ready, read-only rootfs, no SA token.
step "1/7 Installing chart into restricted namespace and checking Pod security baseline"
kctl create namespace "$NAMESPACE" --dry-run=client -o yaml | kctl apply -f -
kctl label namespace "$NAMESPACE" pod-security.kubernetes.io/enforce=restricted --overwrite

# The Pod mounts the token Secret, so it comes first; the token itself stays in TMP_DIR.
# No Gateway here yet, so no HTTPRoute (gateway.enabled=false).
CONTEXT="$CONTEXT" NAMESPACE="$NAMESPACE" RELEASE="$RELEASE" SECRET=hare-auth \
    TOKEN_OUT="${TMP_DIR}/token" bash scripts/k8s-token.sh

helm --kube-context "$CONTEXT" upgrade --install "$RELEASE" "$CHART" \
    --namespace "$NAMESPACE" \
    --set gateway.enabled=false \
    --set-string "image.repository=${IMAGE_REPO}" \
    --set-string "image.tag=${IMAGE_TAG}" \
    --wait --timeout 3m

kctl_ns wait --for=condition=Ready "pod/${POD}" --timeout=60s

pod_uid_num="$(kexec id -u)"
[[ "$pod_uid_num" == "10001" ]] || fail "expected container UID 10001, got '${pod_uid_num}'"

if kexec sh -c 'touch /ro-smoke-test' >/dev/null 2>&1; then
    fail "root filesystem is writable inside ${POD}"
fi
if kexec sh -c 'touch /etc/hare/ro-smoke-test' >/dev/null 2>&1; then
    fail "/etc/hare is writable inside ${POD}"
fi
kexec sh -c '[ ! -e /var/run/secrets/kubernetes.io/serviceaccount ]' \
    || fail "ServiceAccount token directory exists inside ${POD}"
step "    Pod Ready, UID 10001, read-only rootfs & /etc/hare, no ServiceAccount token"

# 2. Through port-forward, run hare ping and one round of hare chat; record session id.
step "2/7 Verifying hare ping and first hare chat turn over port-forward (127.0.0.1:${LOCAL_PORT})"
start_port_forward

ping_out="$(hare_cli ping --host 127.0.0.1 --port "$LOCAL_PORT" --timeout 3)"
[[ "$ping_out" == "pong" ]] || fail "expected 'pong' from hare ping, got '${ping_out}'"

TURN1_TEXT="k8s-smoke-turn-1"
printf '%s\n' "$TURN1_TEXT" \
    | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --llm echo --workspace /workspace \
    >"${TMP_DIR}/turn1.out" 2>"${TMP_DIR}/turn1.err"
cat "${TMP_DIR}/turn1.out"

grep -qF "(fake LLM) You said: ${TURN1_TEXT}" "${TMP_DIR}/turn1.out" \
    || fail "turn 1 output did not contain expected fake LLM reply"

SESSION_FILE="$(
    sed -nE 's/^hare: hare-core is recording to (.*)$/\1/p' "${TMP_DIR}/turn1.err" | head -n 1
)"
[[ -n "$SESSION_FILE" ]] \
    || fail "could not parse session file path from stderr: $(cat "${TMP_DIR}/turn1.err")"

SESSION_ID="$(printf '%s\n' "$SESSION_FILE" | sed -nE 's/.*-(s-[0-9a-f]+)\.jsonl$/\1/p')"
[[ -n "$SESSION_ID" ]] || fail "could not parse session_id from '${SESSION_FILE}'"

kexec test -f "$SESSION_FILE" || fail "session file '${SESSION_FILE}' not found inside Pod"
step "    Recorded session_id=${SESSION_ID} (${SESSION_FILE})"

# 3. Connecting from another Pod to hare-core's Pod IP must fail.
step "3/7 Verifying another Pod cannot connect to hare-core via Pod IP"
POD_IP="$(kctl_ns get pod "$POD" -o jsonpath='{.status.podIP}')"
[[ -n "$POD_IP" ]] || fail "could not determine Pod IP for ${POD}"

kctl_ns delete pod "$PEER_POD" --ignore-not-found --wait=true >/dev/null 2>&1 || true
kctl_ns apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: ${PEER_POD}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: probe
      image: ${IMAGE_REPO}:${IMAGE_TAG}
      imagePullPolicy: Never
      command:
        - python3
        - -c
        - |
          import socket, sys
          ip, port = sys.argv[1], int(sys.argv[2])
          try:
              with socket.create_connection((ip, port), timeout=3):
                  print(f"UNEXPECTED_CONNECT {ip}:{port}")
                  sys.exit(0)
          except OSError as exc:
              print(f"BLOCKED_AS_EXPECTED {ip}:{port} -> {type(exc).__name__}: {exc}")
              sys.exit(1)
        - ${POD_IP}
        - "7437"
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop:
            - ALL
EOF

peer_phase=""
for _ in $(seq 1 120); do
    peer_phase="$(kctl_ns get pod "$PEER_POD" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    if [[ "$peer_phase" == "Succeeded" || "$peer_phase" == "Failed" ]]; then
        break
    fi
    sleep 0.5
done

peer_log="$(kctl_ns logs "$PEER_POD" 2>/dev/null || true)"
kctl_ns delete pod "$PEER_POD" --ignore-not-found >/dev/null 2>&1 || true

if [[ "$peer_phase" == "Succeeded" ]]; then
    fail "peer Pod connected to hare-core Pod IP ${POD_IP}:7437: ${peer_log}"
fi
[[ "$peer_phase" == "Failed" ]] \
    || fail "peer probe Pod did not finish cleanly (phase='${peer_phase}'): ${peer_log}"
printf '%s\n' "$peer_log" | grep -qF "BLOCKED_AS_EXPECTED" \
    || fail "peer probe Pod failed for an unexpected reason: ${peer_log}"
step "    Peer probe blocked: ${peer_log}"

# 4. kubectl rollout restart -> wait for new Pod Ready -> --resume -> verify both turns in file.
step "4/7 Verifying rollout restart and --resume persistence (${SESSION_ID})"
OLD_POD_UID="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}')"
stop_port_forward

kctl_ns rollout restart "statefulset/${RELEASE}"
kctl_ns rollout status "statefulset/${RELEASE}" --timeout=180s
kctl_ns wait --for=condition=Ready "pod/${POD}" --timeout=60s

NEW_POD_UID="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}')"
[[ "$NEW_POD_UID" != "$OLD_POD_UID" ]] \
    || fail "Pod UID did not change after rollout restart (${OLD_POD_UID})"

start_port_forward

TURN2_TEXT="k8s-smoke-turn-2-after-rollout"
printf '%s\n' "$TURN2_TEXT" \
    | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --resume "$SESSION_ID" \
    >"${TMP_DIR}/turn2.out" 2>"${TMP_DIR}/turn2.err"
cat "${TMP_DIR}/turn2.out"

grep -qF "(fake LLM) You said: ${TURN2_TEXT}" "${TMP_DIR}/turn2.out" \
    || fail "turn 2 output did not contain expected fake LLM reply"
grep -qF "hare: resumed ${SESSION_ID}" "${TMP_DIR}/turn2.err" \
    || fail "stderr did not report resuming ${SESSION_ID}: $(cat "${TMP_DIR}/turn2.err")"
grep -qF "hare: hare-core is recording to ${SESSION_FILE}" "${TMP_DIR}/turn2.err" \
    || fail "resumed session did not append to ${SESSION_FILE}: $(cat "${TMP_DIR}/turn2.err")"

kexec_in python3 - "$SESSION_FILE" "$SESSION_ID" "$TURN1_TEXT" "$TURN2_TEXT" <<'PY'
import json
import sys

path, expected_sid, t1, t2 = sys.argv[1:5]
with open(path, encoding="utf-8") as f:
    events = [json.loads(line)["event"] for line in f if line.strip()]

started = [e for e in events if e.get("type") == "session.started"]
resumed = [e for e in events if e.get("type") == "session.resumed"]
assert len(started) == 1 and started[0]["session_id"] == expected_sid, started
assert len(resumed) >= 1 and resumed[-1]["session_id"] == expected_sid, resumed

turns_started = {e["turn"]: e["text"] for e in events if e.get("type") == "turn.started" and e.get("agent") is None}
turns_finished = {e["turn"] for e in events if e.get("type") == "turn.finished" and e.get("agent") is None}
assert turns_started.get(1) == t1, turns_started
assert turns_started.get(2) == t2, turns_started
assert {1, 2}.issubset(turns_finished), turns_finished
PY
step "    Verified both turns recorded in ${SESSION_FILE}"

# 5. Simulate crash: SIGKILL hare-core inside container -> auto restart -> --resume again.
step "5/7 Simulating crash (SIGKILL to hare-core) and verifying --resume after auto-restart"
RESTARTS_BEFORE="$(kctl_ns get pod "$POD" -o jsonpath='{.status.containerStatuses[0].restartCount}')"
stop_port_forward

HARE_PID="$(kexec_in python3 - <<'PY'
import os
import sys

matches = []
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    pid = int(name)
    if pid in (1, os.getpid()):
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().decode("utf-8", errors="replace").replace("\x00", " ")
    except OSError:
        continue
    if "hare-core" in cmdline:
        matches.append(pid)

if len(matches) != 1:
    sys.stderr.write(f"expected 1 hare-core pid, found: {matches}\n")
    sys.exit(1)
print(matches[0])
PY
)"
[[ "$HARE_PID" =~ ^[0-9]+$ ]] || fail "could not find hare-core PID inside Pod"
step "    Sending SIGKILL to hare-core (PID ${HARE_PID}, restarts before=${RESTARTS_BEFORE})"

# Killing hare-core terminates the container immediately, so kubectl exec may exit non-zero.
kexec sh -c "kill -9 ${HARE_PID}" >/dev/null 2>&1 || true

restarted=0
for _ in $(seq 1 240); do
    restarts_now="$(kctl_ns get pod "$POD" -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null || echo 0)"
    ready_now="$(kctl_ns get pod "$POD" -o jsonpath='{.status.containerStatuses[0].ready}' 2>/dev/null || echo false)"
    if [[ "$restarts_now" =~ ^[0-9]+$ ]] && (( restarts_now > RESTARTS_BEFORE )) && [[ "$ready_now" == "true" ]]; then
        restarted=1
        step "    Container auto-restarted (restartCount=${restarts_now}) and became Ready"
        break
    fi
    sleep 0.5
done
[[ "$restarted" -eq 1 ]] || fail "container did not restart and become Ready after SIGKILL"

start_port_forward

TURN3_TEXT="k8s-smoke-turn-3-after-sigkill"
printf '%s\n' "$TURN3_TEXT" \
    | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --resume "$SESSION_ID" \
    >"${TMP_DIR}/turn3.out" 2>"${TMP_DIR}/turn3.err"
cat "${TMP_DIR}/turn3.out"

grep -qF "(fake LLM) You said: ${TURN3_TEXT}" "${TMP_DIR}/turn3.out" \
    || fail "turn 3 output after SIGKILL did not contain expected fake LLM reply"

kexec_in python3 - "$SESSION_FILE" "$TURN3_TEXT" <<'PY'
import json
import sys

path, t3 = sys.argv[1:3]
with open(path, encoding="utf-8") as f:
    events = [json.loads(line)["event"] for line in f if line.strip()]

turns_started = {e["turn"]: e["text"] for e in events if e.get("type") == "turn.started" and e.get("agent") is None}
turns_finished = {e["turn"] for e in events if e.get("type") == "turn.finished" and e.get("agent") is None}
assert turns_started.get(3) == t3, turns_started
assert 3 in turns_finished, turns_finished
PY
step "    Verified --resume succeeded after SIGKILL crash"

# 6. Restart Pod while a command (ignoring SIGTERM) is running: < 30s stop, turn recorded as cancelled.
step "6/7 Restarting Pod mid-command: must terminate in < 30s and record turn as cancelled"
MARKER="/workspace/.smoke-mid-turn-marker"
kexec rm -f "$MARKER"

# Keep the command ignoring SIGTERM (like M5) so we prove SIGTERM->stop_group->SIGKILL
# finishes well inside terminationGracePeriodSeconds (30s) and flushes turn.cancelled.
printf '$ trap "" TERM; touch %s; while true; do sleep 1; done\n' "$MARKER" \
    | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --resume "$SESSION_ID" --bash allow \
    >"${TMP_DIR}/turn4.out" 2>"${TMP_DIR}/turn4.err" &
BG_CHAT_PID=$!

marker_seen=0
for _ in $(seq 1 120); do
    if kexec test -f "$MARKER" >/dev/null 2>&1; then
        marker_seen=1
        break
    fi
    if ! kill -0 "$BG_CHAT_PID" >/dev/null 2>&1; then
        printf '[k8s-smoke] mid-turn chat exited early:\n' >&2
        cat "${TMP_DIR}/turn4.out" "${TMP_DIR}/turn4.err" >&2 || true
        fail "mid-turn hare chat exited before command started"
    fi
    sleep 0.25
done
[[ "$marker_seen" -eq 1 ]] || fail "mid-turn command did not create ${MARKER}"

OLD_POD_UID="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}')"
start_s="$(python3 -c 'import time; print(time.monotonic())')"
kctl_ns rollout restart "statefulset/${RELEASE}"

# Measure time until the old Pod is completely gone (termination finished).
old_gone=0
for _ in $(seq 1 160); do
    cur_uid="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}' 2>/dev/null || true)"
    if [[ "$cur_uid" != "$OLD_POD_UID" ]]; then
        old_gone=1
        break
    fi
    sleep 0.25
done
end_s="$(python3 -c 'import time; print(time.monotonic())')"
[[ "$old_gone" -eq 1 ]] || fail "old Pod (${OLD_POD_UID}) did not terminate during rollout restart"

elapsed_s="$(python3 -c 'import sys; print(f"{float(sys.argv[2]) - float(sys.argv[1]):.2f}")' "$start_s" "$end_s")"
python3 -c 'import sys; sys.exit(0 if (float(sys.argv[2]) - float(sys.argv[1])) < 30.0 else 1)' "$start_s" "$end_s" \
    || fail "Pod took ${elapsed_s}s to terminate while running a command (expected < 30s)"
step "    Old Pod terminated in ${elapsed_s}s (< 30s)"

wait "$BG_CHAT_PID" >/dev/null 2>&1 || true
BG_CHAT_PID=""
stop_port_forward

kctl_ns rollout status "statefulset/${RELEASE}" --timeout=180s
kctl_ns wait --for=condition=Ready "pod/${POD}" --timeout=60s
kexec rm -f "$MARKER"

start_port_forward

TURN5_TEXT="k8s-smoke-turn-5-after-cancel"
printf '%s\n' "$TURN5_TEXT" \
    | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --resume "$SESSION_ID" \
    >"${TMP_DIR}/turn5.out" 2>"${TMP_DIR}/turn5.err"
cat "${TMP_DIR}/turn5.out"
grep -qF "(fake LLM) You said: ${TURN5_TEXT}" "${TMP_DIR}/turn5.out" \
    || fail "turn 5 output after cancelled turn did not contain expected fake LLM reply"

kexec_in python3 - "$SESSION_FILE" "$MARKER" "$TURN5_TEXT" <<'PY'
import json
import sys

path, marker, t5 = sys.argv[1:4]
with open(path, encoding="utf-8") as f:
    events = [json.loads(line)["event"] for line in f if line.strip()]

cancelled_turn = None
for e in events:
    if e.get("type") == "turn.started" and e.get("agent") is None and marker in e.get("text", ""):
        cancelled_turn = e["turn"]
assert cancelled_turn is not None, "could not find interrupted turn.started in session file"

cancelled_events = [
    e for e in events
    if e.get("type") == "turn.cancelled" and e.get("agent") is None and e.get("turn") == cancelled_turn
]
assert len(cancelled_events) == 1, f"expected turn {cancelled_turn} to have turn.cancelled, got: {events[-10:]}"

t5_started = [
    e for e in events
    if e.get("type") == "turn.started" and e.get("agent") is None and e.get("text") == t5
]
assert len(t5_started) == 1, "post-cancel turn not recorded"
PY
step "    Verified interrupted turn recorded as turn.cancelled and session resumed cleanly"

# 7. Background process reclamation: confirm tini is PID 1, < 1000ms bash, 0 zombies.
step "7/7 Verifying tini is PID 1 and background grandchildren are reaped (< 1000ms, 0 zombies)"
pid1_comm="$(kexec cat /proc/1/comm)"
[[ "$pid1_comm" == "tini" ]] || fail "expected PID 1 to be 'tini', got '${pid1_comm}'"

bash_out="$(
    printf '$ sleep 30 >/dev/null 2>&1 & echo ok\n' \
        | hare_cli chat --host 127.0.0.1 --port "$LOCAL_PORT" --workspace /workspace --bash allow
)"
printf '%s\n' "$bash_out"

bash_line="$(
    printf '%s\n' "$bash_out" \
        | grep -E 'ok bash[[:space:]]+[0-9]+ms[[:space:]]+exit code 0' \
        | head -n 1 || true
)"
[[ -n "$bash_line" ]] || fail "bash command did not finish with exit code 0"
printf '%s\n' "$bash_out" | grep -qE '^[[:space:]]*ok$' \
    || fail "bash output did not contain 'ok'"

duration_ms="$(printf '%s\n' "$bash_line" | sed -E 's/.*ok bash[[:space:]]+([0-9]+)ms.*/\1/')"
[[ "$duration_ms" =~ ^[0-9]+$ ]] || fail "could not parse bash duration from: ${bash_line}"
if (( duration_ms >= 1000 )); then
    fail "bash call took ${duration_ms}ms (>= 1000ms); background child may not have been reaped"
fi
step "    PID 1: ${pid1_comm}; bash duration: ${duration_ms}ms (< 1000ms)"

zombies="$(kexec sh -c '
    for f in /proc/[0-9]*/stat; do
        [ -r "$f" ] || continue
        IFS= read -r stat < "$f" 2>/dev/null || continue
        rest="${stat##*) }"
        state="${rest%% *}"
        if [ "$state" = "Z" ]; then
            printf "%s: %s\n" "$f" "$stat"
        fi
    done
')"
if [[ -n "$zombies" ]]; then
    fail "found zombie process(es) inside Pod:\n${zombies}"
fi
step "    zombies in /proc: 0"

step "PASS"

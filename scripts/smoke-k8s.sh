#!/usr/bin/env bash
# End-to-end smoke test for hare-core on local Kubernetes.
#
# Uses its own isolated kind cluster (`hare-smoke` by default) so it never touches the
# developer's `hare` cluster or PVCs. Every kubectl/helm invocation pins the context
# explicitly. On failure, dumps Pod status, events, logs, and port-forward output before
# deleting the cluster.
#
# Verifies all 7 acceptance items in docs/design/cloud-native-phase2.md 5.4, plus the 4
# remote items in docs/design/cloud-native-phase3.md 5.7 and the egress one in
# docs/design/cloud-native-phase4.md 5.6:
#   1. Install Helm chart into a `restricted` namespace until Ready; confirm root
#      filesystem is read-only and no ServiceAccount token is mounted.
#   2. Through `kubectl port-forward`, run `hare ping` -> pong and one round of
#      `hare chat`, recording the session id.
#   3. From another Pod in the same cluster, connecting to hare-core's Pod IP:7437 must fail.
#   4. `kubectl rollout restart`, wait for the new Pod Ready, then `hare chat --resume`
#      and confirm the same session file contains both turns.
#   5. Crash simulation: send SIGKILL to hare-core inside the container, wait for kubelet
#      to restart it, then `--resume` again.
#   6. Restart the Pod while a command (ignoring SIGTERM) is running: old Pod terminates
#      within 30s and the interrupted turn is recorded as `turn.cancelled`.
#   7. Background grandchild reclamation: confirm `tini` is PID 1, a backgrounded bash
#      child completes in < 1000ms, and `/proc` leaves 0 zombies.
#   8. From an external container on the `kind` Docker network (`--add-host hare.local:...`),
#      complete `hare ping` and one `hare chat --repo` turn over `wss://` with token & CA.
#   9. From the same external container: missing token -> 401, disallowed Origin -> 403,
#      and `ws://` to a non-loopback host is rejected by the client.
#  10. From a Pod in another namespace directly to Pod IP:7438: blocked by NetworkPolicy.
#  11. `kubectl rollout restart`, then `hare chat --resume` over `wss://`: uncommitted
#      workspace changes survive the restart without re-cloning.
#  12. The Pod cannot reach the addresses of Azure's IMDS and WireServer, which a Pod
#      without the egress NetworkPolicy can. (Step 8's `git clone` shows that DNS and HTTPS
#      still work.)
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
OTHER_NAMESPACE="${K8S_SMOKE_OTHER_NAMESPACE:-${NAMESPACE}-other}"
SMOKE_REPO_URL="${K8S_SMOKE_REPO_URL:-https://github.com/octocat/Hello-World.git}"
EGRESS_NAMESPACE="${NAMESPACE}-egress"
TOTAL_STEPS=12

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

# Run a command in an isolated container attached to the `kind` Docker network, acting as
# "another machine" outside the cluster. Pass REMOTE_WITH_TOKEN=1 to inject HARE_TOKEN
# via --env-file (never on argv).
remote_run() {
    local -a extra=()
    if [[ "${REMOTE_WITH_TOKEN:-0}" == "1" ]]; then
        extra+=(--env-file "${TMP_DIR}/remote.env")
    fi
    docker run --rm -i \
        --network kind \
        --add-host "hare.local:${KIND_NODE_IP}" \
        -v "${TMP_DIR}/ca.crt:/smoke/ca.crt:ro" \
        --entrypoint "" \
        ${extra[@]+"${extra[@]}"} \
        "${IMAGE_REPO}:${IMAGE_TAG}" \
        "$@"
}

wait_wss_ping() {
    local attempt out=""
    for attempt in $(seq 1 30); do
        if out="$(REMOTE_WITH_TOKEN=1 remote_run hare ping --url wss://hare.local --ca-file /smoke/ca.crt --timeout 5 </dev/null 2>"${TMP_DIR}/wss-ping.err")"; then
            if [[ "$out" == "pong" ]]; then
                return 0
            fi
        fi
        sleep 1
    done
    printf '[k8s-smoke] last wss ping stderr:\n' >&2
    cat "${TMP_DIR}/wss-ping.err" >&2 || true
    fail "timed out waiting for wss://hare.local ping to return pong (last stdout='${out}')"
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
    # Not through kctl_ns: a function in the background runs in a subshell, so the kill in
    # stop_port_forward would leave kubectl behind, still holding the port.
    kubectl --context "$CONTEXT" -n "$NAMESPACE" port-forward "pod/${POD}" "${LOCAL_PORT}:7437" \
        >"$PF_LOG" 2>&1 &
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
    printf '\n[k8s-smoke] --- kubectl get pods,pvc,sts,svc,httproute,networkpolicy ---\n' >&2
    kctl_ns get pods,pvc,sts,svc,httproute,networkpolicy -o wide >&2 || true
    printf '\n[k8s-smoke] --- gateway & certificates ---\n' >&2
    kctl -n gateway get gateway,certificate -o wide >&2 || true
    kctl -n envoy-gateway-system get pods -o wide >&2 || true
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

# 0. Prepare image, isolated kind cluster, and Gateway infrastructure.
if [[ "${SMOKE_NO_BUILD:-0}" == "1" ]]; then
    step "0/${TOTAL_STEPS} Using pre-built hare-core:local image (SMOKE_NO_BUILD=1)"
    docker image inspect hare-core:local >/dev/null 2>&1 \
        || fail "SMOKE_NO_BUILD=1 set, but hare-core:local image does not exist"
else
    step "0/${TOTAL_STEPS} Building hare-core:local image"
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

step "    Installing cert-manager, Envoy Gateway, and deploy/gateway/"
CONTEXT="$CONTEXT" bash scripts/k8s-gateway.sh

kctl -n cert-manager get secret hare-ca -o jsonpath='{.data.ca\.crt}' \
    | base64 -d >"${TMP_DIR}/ca.crt"
chmod 644 "${TMP_DIR}/ca.crt"
[[ -s "${TMP_DIR}/ca.crt" ]] || fail "extracted empty CA certificate from cert-manager/hare-ca"

KIND_NODE_IP="$(docker inspect -f '{{with index .NetworkSettings.Networks "kind"}}{{.IPAddress}}{{end}}' "${CLUSTER}-control-plane")"
[[ -n "$KIND_NODE_IP" ]] || fail "could not determine kind control-plane IP on Docker 'kind' network"
step "    Gateway ready; kind node IP=${KIND_NODE_IP}"

# 1. Install chart into restricted namespace; verify Ready, read-only rootfs, no SA token.
step "1/${TOTAL_STEPS} Installing chart into restricted namespace and checking Pod security baseline"
kctl create namespace "$NAMESPACE" --dry-run=client -o yaml | kctl apply -f -
kctl label namespace "$NAMESPACE" \
    pod-security.kubernetes.io/enforce=restricted \
    hare-code/gateway-routes=allowed \
    --overwrite

# The Pod mounts the token Secret, so it comes first; the token itself stays in TMP_DIR.
CONTEXT="$CONTEXT" NAMESPACE="$NAMESPACE" RELEASE="$RELEASE" SECRET=hare-auth \
    TOKEN_OUT="${TMP_DIR}/token" bash scripts/k8s-token.sh
(umask 077 && { printf 'HARE_TOKEN='; cat "${TMP_DIR}/token"; } >"${TMP_DIR}/remote.env")

helm --kube-context "$CONTEXT" upgrade --install "$RELEASE" "$CHART" \
    --namespace "$NAMESPACE" \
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
step "2/${TOTAL_STEPS} Verifying hare ping and first hare chat turn over port-forward (127.0.0.1:${LOCAL_PORT})"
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
step "3/${TOTAL_STEPS} Verifying another Pod cannot connect to hare-core via Pod IP:7437"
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
step "4/${TOTAL_STEPS} Verifying rollout restart and --resume persistence (${SESSION_ID})"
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
step "5/${TOTAL_STEPS} Simulating crash (SIGKILL to hare-core) and verifying --resume after auto-restart"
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
step "6/${TOTAL_STEPS} Restarting Pod mid-command: must terminate in < 30s and record turn as cancelled"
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
step "7/${TOTAL_STEPS} Verifying tini is PID 1 and background grandchildren are reaped (< 1000ms, 0 zombies)"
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
stop_port_forward

# 8. From an external container on the `kind` Docker network, complete a turn over wss://.
step "8/${TOTAL_STEPS} Verifying remote wss:// ping and hare chat --repo from external container"
wait_wss_ping

printf 'ls\n' \
    | REMOTE_WITH_TOKEN=1 remote_run hare chat \
        --url wss://hare.local \
        --ca-file /smoke/ca.crt \
        --llm echo \
        --repo "$SMOKE_REPO_URL" \
    >"${TMP_DIR}/remote-turn1.out" 2>"${TMP_DIR}/remote-turn1.err"
cat "${TMP_DIR}/remote-turn1.out"

grep -qF "README" "${TMP_DIR}/remote-turn1.out" \
    || fail "remote turn 1 output did not list cloned repo files (expected README): $(cat "${TMP_DIR}/remote-turn1.err")"

REMOTE_SESSION_FILE="$(
    sed -nE 's/^hare: hare-core is recording to (.*)$/\1/p' "${TMP_DIR}/remote-turn1.err" | head -n 1
)"
[[ -n "$REMOTE_SESSION_FILE" ]] \
    || fail "could not parse remote session file path from stderr: $(cat "${TMP_DIR}/remote-turn1.err")"

REMOTE_SESSION_ID="$(printf '%s\n' "$REMOTE_SESSION_FILE" | sed -nE 's/.*-(s-[0-9a-f]+)\.jsonl$/\1/p')"
[[ -n "$REMOTE_SESSION_ID" ]] || fail "could not parse remote session_id from '${REMOTE_SESSION_FILE}'"

REMOTE_REPO_DIR="/workspace/${REMOTE_SESSION_ID}/repo"
kexec test -d "${REMOTE_REPO_DIR}/.git" \
    || fail "expected cloned git repo at ${REMOTE_REPO_DIR}/.git inside Pod"

# Confirm the raw token never appears in Pod logs.
if kctl_ns logs "$POD" --tail=500 | grep -qFf "${TMP_DIR}/token"; then
    fail "raw auth token appeared in Pod logs"
fi
step "    Remote wss:// turn succeeded; session_id=${REMOTE_SESSION_ID}, repo=${REMOTE_REPO_DIR}"

# 9. From the same external container: no token -> 401, bad Origin -> 403, ws:// -> refused by client.
step "9/${TOTAL_STEPS} Verifying remote security rejections (401 no token, 403 bad Origin, ws:// refused)"

set +e
REMOTE_WITH_TOKEN=0 remote_run hare ping \
    --url wss://hare.local --ca-file /smoke/ca.crt --timeout 5 \
    </dev/null >"${TMP_DIR}/no-token.out" 2>"${TMP_DIR}/no-token.err"
no_token_rc=$?
set -e
[[ "$no_token_rc" -ne 0 ]] || fail "wss:// ping without token unexpectedly succeeded"
grep -qF "HTTP 401" "${TMP_DIR}/no-token.err" \
    || fail "expected HTTP 401 without token, got rc=${no_token_rc}: $(cat "${TMP_DIR}/no-token.err")"

REMOTE_WITH_TOKEN=1 remote_run python3 - <<'PY'
import asyncio
import os
import ssl
import sys
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


async def main() -> None:
    tls = ssl.create_default_context(cafile="/smoke/ca.crt")
    headers = {"Authorization": f"Bearer {os.environ['HARE_TOKEN']}"}
    try:
        async with connect(
            "wss://hare.local",
            additional_headers=headers,
            origin="https://evil.example",
            ssl=tls,
            open_timeout=5,
        ):
            print("UNEXPECTED_OPEN_WITH_BAD_ORIGIN", file=sys.stderr)
            sys.exit(1)
    except InvalidStatus as exc:
        if exc.response.status_code != 403:
            print(f"expected HTTP 403, got HTTP {exc.response.status_code}", file=sys.stderr)
            sys.exit(1)
        print("REJECTED_ORIGIN_403")


asyncio.run(main())
PY

set +e
REMOTE_WITH_TOKEN=1 remote_run hare ping --url ws://hare.local --timeout 5 \
    </dev/null >"${TMP_DIR}/plain-ws.out" 2>"${TMP_DIR}/plain-ws.err"
plain_ws_rc=$?
set -e
[[ "$plain_ws_rc" -eq 2 ]] \
    || fail "expected exit code 2 for ws:// to non-loopback host, got rc=${plain_ws_rc}: $(cat "${TMP_DIR}/plain-ws.err")"
grep -qi "loopback" "${TMP_DIR}/plain-ws.err" \
    || fail "expected client-side loopback rejection for ws://hare.local, got: $(cat "${TMP_DIR}/plain-ws.err")"
step "    Verified 401 without token, 403 on disallowed Origin, and client rejection of ws://hare.local"

# 10. From a Pod in another namespace directly to Pod IP:7438: blocked by NetworkPolicy.
step "10/${TOTAL_STEPS} Verifying Pod in another namespace is blocked from Pod IP:7438 by NetworkPolicy"
POD_IP="$(kctl_ns get pod "$POD" -o jsonpath='{.status.podIP}')"
[[ -n "$POD_IP" ]] || fail "could not determine Pod IP for ${POD}"

kctl create namespace "$OTHER_NAMESPACE" --dry-run=client -o yaml | kctl apply -f -
kctl label namespace "$OTHER_NAMESPACE" pod-security.kubernetes.io/enforce=restricted --overwrite
kctl -n "$OTHER_NAMESPACE" delete pod "$PEER_POD" --ignore-not-found --wait=true >/dev/null 2>&1 || true
kctl -n "$OTHER_NAMESPACE" apply -f - <<EOF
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
              print(f"BLOCKED_BY_NETPOL {ip}:{port} -> {type(exc).__name__}: {exc}")
              sys.exit(1)
        - ${POD_IP}
        - "7438"
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop:
            - ALL
EOF

other_phase=""
for _ in $(seq 1 120); do
    other_phase="$(kctl -n "$OTHER_NAMESPACE" get pod "$PEER_POD" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    if [[ "$other_phase" == "Succeeded" || "$other_phase" == "Failed" ]]; then
        break
    fi
    sleep 0.5
done

other_log="$(kctl -n "$OTHER_NAMESPACE" logs "$PEER_POD" 2>/dev/null || true)"
kctl delete namespace "$OTHER_NAMESPACE" --ignore-not-found >/dev/null 2>&1 || true

if [[ "$other_phase" == "Succeeded" ]]; then
    fail "cross-namespace Pod connected directly to hare-core Pod IP ${POD_IP}:7438: ${other_log}"
fi
[[ "$other_phase" == "Failed" ]] \
    || fail "cross-namespace probe Pod did not finish cleanly (phase='${other_phase}'): ${other_log}"
printf '%s\n' "$other_log" | grep -qF "BLOCKED_BY_NETPOL" \
    || fail "cross-namespace probe Pod failed for an unexpected reason: ${other_log}"
step "    Cross-namespace probe blocked: ${other_log}"

# 11. kubectl rollout restart -> resume over wss:// -> uncommitted workspace edits survive.
step "11/${TOTAL_STEPS} Verifying rollout restart and wss:// --resume keeps cloned workspace edits"
NOTE_FILE="smoke-note.txt"
NOTE_CONTENT="persisted-across-wss-rollout"

# Write an uncommitted file inside the cloned repo via wss:// with explicit tool.approve
# (proving remote write_file works under the `ask` cap and lands in the cloned workspace).
REMOTE_WITH_TOKEN=1 remote_run python3 - "$REMOTE_SESSION_ID" "$NOTE_FILE" "$NOTE_CONTENT" <<'PY'
import asyncio
import os
import sys
from pathlib import Path
from hare_code.cli.remote import RemoteSession
from hare_code.protocol.commands import SessionResumeCommand
from hare_code.protocol.transport import WsEndpoint


async def main() -> None:
    sid, note_file, note_content = sys.argv[1:4]
    approved = []

    async def approve(req):
        approved.append(req.tool)
        return "allow", None

    ws = WsEndpoint("wss://hare.local", token=os.environ["HARE_TOKEN"], ca_file=Path("/smoke/ca.crt"))
    session = await RemoteSession.open(
        "127.0.0.1",
        7437,
        SessionResumeCommand(session_id=sid),
        on_event=lambda _: None,
        timeout=10.0,
        ask=approve,
        ws=ws,
    )
    try:
        await session.run_turn(f"> {note_file}: {note_content}")
    finally:
        await session.aclose()

    assert "write_file" in approved, f"expected write_file approval request, got {approved}"


asyncio.run(main())
PY

kexec test -f "${REMOTE_REPO_DIR}/${NOTE_FILE}" \
    || fail "expected ${REMOTE_REPO_DIR}/${NOTE_FILE} to exist before rollout restart"

OLD_POD_UID="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}')"
kctl_ns rollout restart "statefulset/${RELEASE}"
kctl_ns rollout status "statefulset/${RELEASE}" --timeout=180s
kctl_ns wait --for=condition=Ready "pod/${POD}" --timeout=60s

NEW_POD_UID="$(kctl_ns get pod "$POD" -o jsonpath='{.metadata.uid}')"
[[ "$NEW_POD_UID" != "$OLD_POD_UID" ]] \
    || fail "Pod UID did not change after rollout restart (${OLD_POD_UID})"

# Wait for Envoy Gateway to pick up the restarted Pod's endpoint before resuming.
wait_wss_ping

printf 'Read %s\n' "$NOTE_FILE" \
    | REMOTE_WITH_TOKEN=1 remote_run hare chat \
        --url wss://hare.local \
        --ca-file /smoke/ca.crt \
        --resume "$REMOTE_SESSION_ID" \
    >"${TMP_DIR}/remote-resume.out" 2>"${TMP_DIR}/remote-resume.err"
cat "${TMP_DIR}/remote-resume.out"

grep -qF "hare: resumed ${REMOTE_SESSION_ID}" "${TMP_DIR}/remote-resume.err" \
    || fail "stderr did not report resuming ${REMOTE_SESSION_ID}: $(cat "${TMP_DIR}/remote-resume.err")"
grep -qF "(fake LLM) ${NOTE_FILE}: 1 lines" "${TMP_DIR}/remote-resume.out" \
    || fail "resumed wss:// turn could not read ${NOTE_FILE}: $(cat "${TMP_DIR}/remote-resume.out")"

saved_note="$(kexec cat "${REMOTE_REPO_DIR}/${NOTE_FILE}")"
[[ "$saved_note" == "$NOTE_CONTENT" ]] \
    || fail "workspace edit changed after restart: expected '${NOTE_CONTENT}', got '${saved_note}'"
step "    Verified wss:// --resume kept ${REMOTE_REPO_DIR}/${NOTE_FILE} intact after rollout restart"

# 12. The egress NetworkPolicy blocks Azure's IMDS and WireServer.
step "12/${TOTAL_STEPS} Verifying the egress NetworkPolicy blocks IMDS and WireServer"
# kind has neither, so give their addresses to a network namespace on the node. Nothing
# listens there: a packet that arrives is answered "connection refused", and one the policy
# drops times out.
docker exec "${CLUSTER}-control-plane" sh -euc '
    ip netns add fake-azure
    ip link add fake-azure type veth peer name eth0 netns fake-azure
    ip addr add 192.0.2.1/30 dev fake-azure
    ip link set fake-azure up
    ip -n fake-azure addr add 192.0.2.2/30 dev eth0
    ip -n fake-azure link set eth0 up
    ip -n fake-azure link set lo up
    ip -n fake-azure route add default via 192.0.2.1
    for address in 169.254.169.254 168.63.129.16; do
        ip -n fake-azure addr add "$address/32" dev lo
        ip route add "$address/32" via 192.0.2.2
    done
'
AZURE_PROBE='
import socket
for address in ("169.254.169.254", "168.63.129.16"):
    try:
        socket.create_connection((address, 80), timeout=3).close()
        print(address, "connected")
    except OSError as exc:
        print(address, type(exc).__name__)
'
# The control: without the policy the same addresses answer, so a timeout below is the policy.
kctl create namespace "$EGRESS_NAMESPACE" --dry-run=client -o yaml | kctl apply -f -
kctl -n "$EGRESS_NAMESPACE" run "$PEER_POD" --image="${IMAGE_REPO}:${IMAGE_TAG}" \
    --image-pull-policy=Never --restart=Never --command -- sleep 300
kctl -n "$EGRESS_NAMESPACE" wait --for=condition=Ready "pod/${PEER_POD}" --timeout=60s
open_out="$(kctl -n "$EGRESS_NAMESPACE" exec "$PEER_POD" -- python3 -c "$AZURE_PROBE")"
[[ "$(grep -c 'ConnectionRefusedError$' <<<"$open_out")" == "2" ]] \
    || fail "a Pod without the policy should reach the fake addresses, got: ${open_out}"
blocked_out="$(kexec python3 -c "$AZURE_PROBE")"
[[ "$(grep -c 'TimeoutError$' <<<"$blocked_out")" == "2" ]] \
    || fail "hare-core reached an address it must not: ${blocked_out}"
step "    Blocked for hare-core: $(tr '\n' ';' <<<"$blocked_out")"

step "PASS"

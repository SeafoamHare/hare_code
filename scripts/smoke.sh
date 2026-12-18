#!/usr/bin/env bash
# End-to-end smoke test for the containerized hare-core service (Phase 1.5.3).
#
# Verifies what `make verify` (host Python tests) cannot:
#   1. Image builds and passes its container HEALTHCHECK, with .env.example as its env file:
#      what a new user gets from `cp .env.example .env && make up`. Your own .env is not
#      loaded (the file is still visible in the container, under /workspace).
#   2. Host CLI reaches hare-core over 127.0.0.1 port forwarding (`hare ping`).
#   3. Fake LLM reads `/workspace/README.md` via `--workspace /workspace`, and session
#      recording succeeds under `read_only: true` + non-root UID 10001 into `/data`.
#   4. `tini` as PID 1 reaps backgrounded grandchildren from bash commands (B3):
#      bash completes in < 1000ms (not waiting TERM_GRACE_S=2s) and leaves no `Z` zombies.
#   5. `docker compose stop` triggers graceful SIGTERM shutdown with container ExitCode 0.
#
# Uses an isolated Compose project name by default so it never touches the developer's
# real `hare-data` volume. Set SMOKE_NO_BUILD=1 in CI to test the pre-built image that
# was just scanned by Trivy without triggering a second build.

set -euo pipefail

export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-hare-smoke}"
PORT="${HARE_PORT:-7437}"
export HARE_PORT="$PORT"
export HARE_ENV_FILE=".env.example"

step() {
    printf '[smoke] %s\n' "$*"
}

fail() {
    printf '[smoke] FAIL: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    local rc=$?
    if [[ "$rc" -ne 0 ]]; then
        printf '\n[smoke] --- docker compose logs ---\n' >&2
        docker compose logs --no-color >&2 || true
    fi
    docker compose down -v --remove-orphans >/dev/null 2>&1 || true
    exit "$rc"
}
trap cleanup EXIT

hare_cli() {
    HARE_LOG_DIR="" uv run --frozen hare "$@"
}

# 1. Start container and confirm HEALTHCHECK is healthy.
#    env_file is optional in compose.yaml, so a missing template would go unnoticed.
[[ -f "$HARE_ENV_FILE" ]] || fail "$HARE_ENV_FILE not found"
if [[ "${SMOKE_NO_BUILD:-0}" == "1" ]]; then
    step "1/6 docker compose up --no-build (use pre-built image, wait for healthcheck)"
    docker compose up -d --no-build --wait --wait-timeout 30
else
    step "1/6 make up (build, start, wait for healthcheck)"
    make up
fi

cid="$(docker compose ps -q hare-core)"
[[ -n "$cid" ]] || fail "hare-core container id not found"
health="$(docker inspect --format '{{.State.Health.Status}}' "$cid")"
[[ "$health" == "healthy" ]] || fail "expected container health 'healthy', got '$health'"

# Compose reads `KEY=   # note` as the value "# note" (python-dotenv reads it as empty), and
# not every setting fails to start on such a value.
comment_values="$(docker compose exec -T hare-core env | grep -E '^[A-Z_]+=#' || true)"
[[ -z "$comment_values" ]] \
    || fail "$HARE_ENV_FILE: move the comment above the empty value: $comment_values"

# 2. Verify RPC ping through host loopback port forwarding.
step "2/6 hare ping -> pong"
ping_out="$(hare_cli ping --host 127.0.0.1 --port "$PORT")"
[[ "$ping_out" == "pong" ]] || fail "expected 'pong', got '$ping_out'"

# 3. Run a fake-LLM chat reading /workspace/README.md (with recording enabled to prove
#    /data/sessions is writable under read_only: true as UID 10001).
step "3/6 hare chat --workspace /workspace reads /workspace/README.md"
chat_out="$(
    printf 'Read /workspace/README.md\n' \
        | hare_cli chat --host 127.0.0.1 --port "$PORT" --workspace /workspace
)"
printf '%s\n' "$chat_out"
printf '%s\n' "$chat_out" | grep -qE 'ok read_file[[:space:]]+[0-9]+ms' \
    || fail "read_file did not succeed"
printf '%s\n' "$chat_out" | grep -qF '(fake LLM) /workspace/README.md:' \
    || fail "fake LLM did not report /workspace/README.md"
printf '%s\n' "$chat_out" | grep -qF '(fake LLM) /workspace/README.md: error:' \
    && fail "read_file returned an error for /workspace/README.md"

docker compose exec -T hare-core sh -c 'set -- /data/sessions/*.jsonl && [ -f "$1" ]' \
    || fail "no session file recorded in /data/sessions"

# 4. Verify background grandchild reclamation (B3: tini as PID 1).
#    Without tini, `sleep 30` becomes a zombie in the bash process group, forcing
#    shell.stop_group to spin for the full TERM_GRACE_S (2000ms) and leaving a Z process.
step "4/6 bash background process reclamation (< 1000ms, 0 zombies)"
bash_out="$(
    printf '$ sleep 30 >/dev/null 2>&1 & echo ok\n' \
        | hare_cli chat --host 127.0.0.1 --port "$PORT" --workspace /workspace --bash allow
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
[[ "$duration_ms" =~ ^[0-9]+$ ]] || fail "could not parse bash duration from: $bash_line"
if (( duration_ms >= 1000 )); then
    fail "bash call took ${duration_ms}ms (>= 1000ms); background child may not have been reaped"
fi
step "    bash duration: ${duration_ms}ms (< 1000ms)"

# Inspect /proc/[0-9]*/stat without `ps` (absent in python:3.12-slim).
# Strip up to the last ") " so process names containing spaces/parentheses parse cleanly.
zombies="$(docker compose exec -T hare-core sh -c '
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
    fail "found zombie process(es) inside container:\n$zombies"
fi
step "    zombies in /proc: 0"

# 5. Verify graceful SIGTERM shutdown (container ExitCode == 0, not 137 SIGKILL).
step "5/6 docker compose stop -> container exit code 0"
docker compose stop hare-core
exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$cid")"
[[ "$exit_code" == "0" ]] \
    || fail "expected container ExitCode 0 on graceful stop, got '$exit_code'"

# 6. Tear down via Makefile (`down` keeps user volumes; trap cleans smoke's isolated volume).
step "6/6 make down"
make down

step "PASS"

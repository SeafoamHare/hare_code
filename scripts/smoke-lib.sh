# Shared by smoke-k8s.sh and smoke-cloud.sh: sessions that stay open, their sandboxes, and
# what those can connect to. Sourced, not run.
# shellcheck shell=bash
#
# The caller defines TMP_DIR, fail MESSAGE, hare_cli ARGS... and kctl_ns ARGS... (kubectl in
# hare-core's namespace).

# open_chat FD NAME ARGS...: `hare chat ARGS`, reading what `say FD` sends until FD (7, 8 or
# 9) is closed. The session stays open that long, and so does its sandbox. The output is in
# NAME.out and NAME.err.
open_chat() {
    local fd="$1" name="$2"
    shift 2
    rm -f "${TMP_DIR}/${name}.in"
    mkfifo "${TMP_DIR}/${name}.in"
    # Without the other chats' inputs, or closing one here would not end it.
    PYTHONUNBUFFERED=1 hare_cli chat "$@" \
        <"${TMP_DIR}/${name}.in" >"${TMP_DIR}/${name}.out" 2>"${TMP_DIR}/${name}.err" \
        7>&- 8>&- 9>&- &
    eval "exec ${fd}>\"\${TMP_DIR}/\${name}.in\""
}

say() {
    printf '%s\n' "$2" >&"$1"
}

# heard NAME PATTERN [SECONDS]: wait for a line of its output. A command's own output is
# indented by 4 spaces, which tells it from the command, shown after "$ ".
heard() {
    local name="$1" pattern="$2" seconds="${3:-60}"
    local deadline=$((SECONDS + seconds))
    until grep -qE "$pattern" "${TMP_DIR}/${name}.out" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            fail "no '${pattern}' from chat ${name} in ${seconds}s: $(tail -n 20 "${TMP_DIR}/${name}.out" "${TMP_DIR}/${name}.err")"
        fi
        sleep 0.2
    done
}

session_of() {
    sed -nE 's/^hare: hare-core is recording to .*-(s-[0-9a-f]+)\.jsonl$/\1/p' "${TMP_DIR}/$1.err" | head -n 1
}

# sandbox_of SESSION_ID: the name of its Pod; nothing when it has none.
sandbox_of() {
    kctl_ns get pods -l "hare-code/session=$1" -o jsonpath='{.items[*].metadata.name}'
}

pod_ip() {
    kctl_ns get pod "$1" -o jsonpath='{.status.podIP}'
}

# pod_exec POD COMMAND...: in a sandbox, as a command of the model's would run: the same
# user, files and network.
pod_exec() {
    local pod="$1"
    shift
    kctl_ns exec "$pod" -- "$@"
}

CONNECT_PROBE='
import socket, sys
for target in sys.argv[1:]:
    host, _, port = target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=4).close()
        print(target, "connected")
    except OSError as exc:
        print(target, type(exc).__name__)
'

# expect_from POD RESULT WHAT HOST:PORT...: connecting from POD to each ends as RESULT, which
# is "connected" or TimeoutError. Nothing else counts as blocked: a refused connection was
# answered, and a name that does not resolve was never tried.
expect_from() {
    local pod="$1" result="$2" what="$3" out
    shift 3
    out="$(pod_exec "$pod" python3 -c "$CONNECT_PROBE" "$@")" || fail "${what}: the probe did not run"
    [[ "$(grep -c " ${result}\$" <<<"$out")" == "$#" ]] \
        || fail "${what}: expected ${result} for each, got: ${out}"
}

# Shared by the scripts/cloud-*.sh scripts; sourced, not run.
# shellcheck shell=bash

BOOTSTRAP=infra/bootstrap
AKS=infra/aks

# Terraform and `az` must act on the same subscription.
use_subscription() {
    if [[ -z "${ARM_SUBSCRIPTION_ID:-}" ]]; then
        ARM_SUBSCRIPTION_ID="$(az account show --query id -o tsv)" || {
            echo "Not signed in to Azure: run 'az login' first." >&2
            return 1
        }
    fi
    export ARM_SUBSCRIPTION_ID
    local name
    name="$(az account show --subscription "$ARM_SUBSCRIPTION_ID" --query name -o tsv)"
    echo "Subscription: $name" >&2
}

# tf_output DIR NAME. With no outputs, `terraform output -raw` still succeeds and prints a
# warning on stdout, so the value is checked.
tf_output() {
    local value
    if value="$(terraform -chdir="$1" output -no-color -raw "$2" 2>/dev/null)" \
        && [[ "$value" =~ ^[A-Za-z0-9._-]+$ ]]; then
        printf '%s\n' "$value"
        return 0
    fi
    echo "No '$2' in the Terraform state of $1: has 'make cloud-up' finished on this machine?" >&2
    return 1
}

# Point infra/aks at what infra/bootstrap made: the state storage, and the names it passes
# on as variables, which `apply` and `destroy` both need. A new role assignment
# takes up to a few minutes to work, so a permission error is retried; others are not.
init_aks() {
    local account container out attempt
    account="$(tf_output "$BOOTSTRAP" storage_account_name)" || return 1
    container="$(tf_output "$BOOTSTRAP" container_name)" || return 1
    TF_VAR_bootstrap_resource_group_name="$(tf_output "$BOOTSTRAP" resource_group_name)" || return 1
    TF_VAR_external_secrets_identity_name="$(tf_output "$BOOTSTRAP" external_secrets_identity_name)" || return 1
    TF_VAR_key_vault_name="$(tf_output "$BOOTSTRAP" key_vault_name)" || return 1
    export TF_VAR_bootstrap_resource_group_name TF_VAR_external_secrets_identity_name \
        TF_VAR_key_vault_name
    for attempt in $(seq 1 20); do
        if out="$(terraform -chdir="$AKS" init -input=false -reconfigure -no-color \
            -backend-config="storage_account_name=$account" \
            -backend-config="container_name=$container" 2>&1)"; then
            return 0
        fi
        if ! grep -qE 'AuthorizationPermissionMismatch|AuthorizationFailure|403' <<<"$out"; then
            break
        fi
        [[ "$attempt" -lt 20 ]] || break
        echo "Waiting for access to the state storage ($attempt/20)..." >&2
        sleep 15
    done
    echo "$out" >&2
    return 1
}

# vault_secret ARGS...: `az keyvault secret ARGS...`, tried again while a new role assignment
# is not in effect yet. stdout is the caller's, so pass `--output none` to `set`, which
# otherwise prints the value.
vault_secret() {
    local err attempt
    for attempt in $(seq 1 20); do
        if err="$({ az keyvault secret "$@" --subscription "$ARM_SUBSCRIPTION_ID" >&3; } 2>&1)"; then
            return 0
        fi
        if ! grep -q 'Forbidden' <<<"$err"; then
            break
        fi
        [[ "$attempt" -lt 20 ]] || break
        echo "Waiting for access to the Key Vault ($attempt/20)..." >&2
        sleep 15
    done
    echo "$err" >&2
    return 1
} 3>&1

# write_llm_key FILE: NVIDIA_API_KEY from .env, with no newline after it, because Key Vault
# keeps the file as it is and the newline would become part of the key.
write_llm_key() {
    uv run --frozen python -c '
import sys
from pathlib import Path
from dotenv import dotenv_values
key = (dotenv_values(".env").get("NVIDIA_API_KEY") or "").strip()
if not key:
    sys.exit("No NVIDIA_API_KEY in .env.")
Path(sys.argv[1]).write_text(key)
' "$1"
}

# The CIDRs in the list of allowed addresses, as a JSON list. One address or CIDR a line; an
# address alone means only itself, and # starts a comment.
allowed_cidrs() {
    local file="${ALLOWED_IPS:-$BOOTSTRAP/allowed-ips}"
    if [[ ! -f "$file" ]]; then
        cat >&2 <<MSG
Missing $file, the addresses that may reach hare-core. Write your public IP address
in it, one address or CIDR a line. Git ignores the file: this repo is public.
MSG
        return 1
    fi
    python3 -c '
import ipaddress, json, sys
cidrs = []
for number, line in enumerate(open(sys.argv[1], encoding="utf-8"), 1):
    text = line.split("#")[0].strip()
    if not text:
        continue
    try:
        cidrs.append(str(ipaddress.ip_network(text)))
    except ValueError as exc:
        sys.exit(f"{sys.argv[1]}:{number}: {exc}")
print(json.dumps(cidrs))
' "$file"
}

kctl() {
    kubectl --context "$CONTEXT" "$@"
}

# Checked before a secret is changed: without the cluster, hare-core would keep the old one.
need_cluster() {
    kctl get --raw /readyz >/dev/null || {
        echo "Cannot reach the cluster '$CONTEXT': run 'make cloud-kubeconfig' first." >&2
        return 1
    }
}

# roll_out SECRET KEY FILE: after an upload to Key Vault, have External Secrets copy it now,
# wait until KEY of the Secret is what FILE holds, then restart hare-core, which reads its
# secrets only at start. Restarting any earlier would start it with the old value.
roll_out() {
    if ! kctl -n hare get externalsecret "$1" >/dev/null 2>&1; then
        echo "No ExternalSecret $1 in the cluster yet: Argo CD will bring it." >&2
        return 0
    fi
    kctl -n hare annotate externalsecret "$1" force-sync="$(date +%s)" --overwrite >/dev/null
    local synced=""
    for _ in $(seq 1 60); do
        if kctl -n hare get secret "$1" -o jsonpath="{.data.$2}" 2>/dev/null \
            | base64 -d | cmp -s - "$3"; then
            synced=yes
            break
        fi
        sleep 2
    done
    if [[ -z "$synced" ]]; then
        echo "Secret $1 does not have the new value after 2 minutes; hare-core was not restarted." >&2
        echo "See: kubectl --context $CONTEXT -n hare describe externalsecret $1" >&2
        return 1
    fi
    if kctl -n hare get statefulset hare-core >/dev/null 2>&1; then
        kctl -n hare rollout restart statefulset/hare-core >/dev/null
        echo "hare-core is restarting to read the new $1." >&2
    fi
}

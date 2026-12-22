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

# Point infra/aks at the state storage made by infra/bootstrap. A new role assignment
# takes up to a few minutes to work, so a permission error is retried; others are not.
init_aks() {
    local account container out attempt
    account="$(tf_output "$BOOTSTRAP" storage_account_name)" || return 1
    container="$(tf_output "$BOOTSTRAP" container_name)" || return 1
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

#!/usr/bin/env bash
# kind (scripts/k8s-gateway.sh) and AKS (deploy/argocd/apps/) install the same platform
# charts, each with its own copy of the version. Fail when the copies differ
# (docs/design/cloud-native-phase4.md 3.5). Run by `make deploy-check`.
set -euo pipefail

cd "$(dirname "$0")/.."

status=0
# compare NAME VARIABLE: the default of VARIABLE on kind, targetRevision on AKS.
compare() {
    local kind aks
    kind="$(sed -n "s/^$2=\"\${$2:-\(.*\)}\"\$/\1/p" scripts/k8s-gateway.sh)"
    aks="$(awk '$1 == "targetRevision:" { print $2 }' "deploy/argocd/apps/$1.yaml")"
    if [[ -n "$kind" && "$kind" == "$aks" ]]; then
        echo "$1: $kind"
    else
        echo "$1: kind has '$kind', AKS has '$aks'" >&2
        status=1
    fi
}

compare cert-manager CERT_MANAGER_VERSION
compare envoy-gateway ENVOY_GATEWAY_VERSION
exit "$status"

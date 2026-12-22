#!/usr/bin/env bash
# Let the addresses in infra/bootstrap/allowed-ips reach hare-core on AKS
# (docs/design/cloud-native-phase4.md 3.6), run by `make cloud-allow-ip` and at the end of
# `make cloud-up`. Git holds only the rule that refuses everyone (deploy/gateway/aks/),
# because the repo is public. Safe to run again: the file replaces what was allowed before.
#
# Needs: CONTEXT. ALLOWED_IPS names another file.
set -euo pipefail

: "${CONTEXT:?}"
cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

cidrs="$(allowed_cidrs)"
need_cluster

# On a new cluster Argo CD is still bringing Envoy Gateway's CRDs and the namespace.
crd=securitypolicies.gateway.envoyproxy.io
deadline=$((SECONDS + ${WAIT_SECONDS:-900}))
until kctl get crd "$crd" >/dev/null 2>&1 && kctl get namespace hare >/dev/null 2>&1; do
    if ((SECONDS >= deadline)); then
        echo "Envoy Gateway or the namespace hare is not in the cluster; no address was allowed." >&2
        echo "See 'make cloud-argocd', then run 'make cloud-allow-ip'." >&2
        exit 1
    fi
    echo "Waiting for Argo CD to bring Envoy Gateway and the namespace hare..." >&2
    sleep 10
done
kctl wait --for=condition=Established "crd/$crd" --timeout=60s >/dev/null

if [[ "$cidrs" == "[]" ]]; then
    kctl -n hare delete securitypolicy allowed-ips --ignore-not-found >&2
    echo "The list is empty: nobody can reach hare-core." >&2
    exit 0
fi

# It replaces the Gateway's rule for this route, so it has to refuse the others itself.
kctl apply -f - >&2 <<YAML
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: SecurityPolicy
metadata:
  name: allowed-ips
  namespace: hare
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: hare-core
  authorization:
    defaultAction: Deny
    rules:
      - name: allowed-ips
        action: Allow
        principal:
          clientCIDRs: $cidrs
YAML
echo "Only the addresses in the list can reach hare-core." >&2

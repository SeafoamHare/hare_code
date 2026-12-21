#!/usr/bin/env bash
# Install the cluster's entrance (docs/design/cloud-native-phase3.md 3.5), run by
# `make k8s-up`: cert-manager and Envoy Gateway at fixed versions, then the Gateway and
# its certificate from deploy/gateway/. Safe to run again.
#
# Needs: CONTEXT.
set -euo pipefail

: "${CONTEXT:?}"
CERT_MANAGER_VERSION="${CERT_MANAGER_VERSION:-v1.22.0}"
ENVOY_GATEWAY_VERSION="${ENVOY_GATEWAY_VERSION:-v1.10.1}"

kctl() {
    kubectl --context "$CONTEXT" "$@"
}

helm --kube-context "$CONTEXT" upgrade --install cert-manager \
    oci://quay.io/jetstack/charts/cert-manager --version "$CERT_MANAGER_VERSION" \
    --namespace cert-manager --create-namespace --set crds.enabled=true --wait --timeout 5m

helm --kube-context "$CONTEXT" upgrade --install envoy-gateway \
    oci://docker.io/envoyproxy/gateway-helm --version "$ENVOY_GATEWAY_VERSION" \
    --namespace envoy-gateway-system --create-namespace --wait --timeout 5m

# The Gateway first: it makes the `gateway` namespace, and waits for its certificate.
kctl apply -f deploy/gateway/gateway.yaml
# cert-manager's webhook can refuse requests for a few seconds after it reports Ready.
for attempt in $(seq 1 30); do
    if kctl apply -f deploy/gateway/certificates.yaml; then
        break
    fi
    [[ "$attempt" -lt 30 ]] || exit 1
    sleep 2
done

kctl -n gateway wait --for=condition=Ready certificate/hare-tls --timeout=120s
kctl -n gateway wait --for=condition=Programmed gateway/hare --timeout=180s

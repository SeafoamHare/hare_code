#!/usr/bin/env bash
# Install Argo CD and hand the cluster over to Git (docs/design/cloud-native-phase4.md 3.5),
# run by `make cloud-up`. Everything after this comes from deploy/ on main. Safe to run again.
#
# Needs: CONTEXT, and DEPLOY_KEY: the file with the private half of a read-only deploy key.
set -euo pipefail

: "${CONTEXT:?}" "${DEPLOY_KEY:?}"
ARGOCD_CHART_VERSION="${ARGOCD_CHART_VERSION:-10.20.12}"

cd "$(dirname "$0")/.."

kctl() {
    kubectl --context "$CONTEXT" "$@"
}

helm --kube-context "$CONTEXT" upgrade --install argocd \
    oci://ghcr.io/argoproj/argo-helm/argo-cd --version "$ARGOCD_CHART_VERSION" \
    --namespace argocd --create-namespace --values deploy/argocd/values.yaml \
    --wait --timeout 10m

# From a file, so the key is never a command-line argument.
repo_url="$(awk '$1 == "repoURL:" { print $2 }' deploy/argocd/root.yaml)"
kctl -n argocd create secret generic hare-code-repo \
    --from-literal=type=git --from-literal=url="$repo_url" \
    --from-file=sshPrivateKey="$DEPLOY_KEY" --dry-run=client -o yaml \
    | kctl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml \
    | kctl apply --server-side --force-conflicts -f -

kctl apply -f deploy/argocd/root.yaml

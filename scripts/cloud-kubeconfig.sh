#!/usr/bin/env bash
# Add the AKS cluster to $KUBECONFIG (default ~/.kube/config) and make it the current
# context, run by `make cloud-kubeconfig` and cloud-up.sh. The entry holds no credentials:
# kubelogin asks `az` for a token.
#
# Needs: CONTEXT, `az login`, and a cluster from `make cloud-up` on this machine.
set -euo pipefail

: "${CONTEXT:?}"
cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

use_subscription
group="$(tf_output "$AKS" resource_group_name)"
name="$(tf_output "$AKS" cluster_name)"

az aks get-credentials --subscription "$ARM_SUBSCRIPTION_ID" --resource-group "$group" \
    --name "$name" --context "$CONTEXT" --overwrite-existing \
    --file "${KUBECONFIG:-$HOME/.kube/config}"
kubelogin convert-kubeconfig -l azurecli --context "$CONTEXT"

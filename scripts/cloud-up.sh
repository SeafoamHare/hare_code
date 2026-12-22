#!/usr/bin/env bash
# Build the cloud environment (docs/design/cloud-native-phase4.md 3.4, 3.5), run by
# `make cloud-up`: the state storage and budget alert, the AKS cluster, then Argo CD, which
# deploys the rest from main. Safe to run again.
#
# Terraform shows each plan and asks before it changes anything. The cluster costs money
# until `make cloud-down`.
#
# Needs: `az login`, kubelogin, helm, infra/bootstrap/terraform.tfvars, and a deploy key.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

if [[ ! -f "$BOOTSTRAP/terraform.tfvars" ]]; then
    echo "Missing $BOOTSTRAP/terraform.tfvars: copy terraform.tfvars.example and fill it in." >&2
    exit 1
fi

# Checked before anything is built: without it Argo CD cannot read the private repo.
deploy_key="$BOOTSTRAP/argocd-deploy-key"
if [[ ! -f "$deploy_key" ]]; then
    cat >&2 <<MSG
Missing $deploy_key, the key Argo CD reads the repo with. Make one and add it to GitHub
(read-only, this repo only):
  ssh-keygen -t ed25519 -N '' -C argocd-hare-aks -f $deploy_key
  gh repo deploy-key add $deploy_key.pub --title argocd-hare-aks
MSG
    exit 1
fi

use_subscription

terraform -chdir="$BOOTSTRAP" init -input=false
terraform -chdir="$BOOTSTRAP" apply

init_aks
terraform -chdir="$AKS" apply

# A kubeconfig of its own, so the developer's current context stays as it is.
KUBECONFIG="$(mktemp)"
export KUBECONFIG
trap 'rm -f "$KUBECONFIG"' EXIT
CONTEXT=hare-aks bash scripts/cloud-kubeconfig.sh
CONTEXT=hare-aks DEPLOY_KEY="$deploy_key" bash scripts/argocd-install.sh

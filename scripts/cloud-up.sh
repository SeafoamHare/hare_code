#!/usr/bin/env bash
# Build the cloud environment (docs/design/cloud-native-phase4.md 3.4, 3.5), run by
# `make cloud-up`: the state storage and budget alert, the AKS cluster and Key Vault, the
# secrets, then Argo CD, which deploys the rest from main, and last the addresses that may
# reach hare-core. Safe to run again.
#
# Terraform shows each plan and asks before it changes anything. The cluster costs money
# until `make cloud-down`.
#
# A new Key Vault is empty, so this makes a new token, printed once or written to TOKEN_OUT.
#
# Needs: `az login`, kubelogin, helm, infra/bootstrap/terraform.tfvars, a deploy key,
# infra/bootstrap/allowed-ips, and NVIDIA_API_KEY in .env.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

if [[ ! -f "$BOOTSTRAP/terraform.tfvars" ]]; then
    echo "Missing $BOOTSTRAP/terraform.tfvars: copy terraform.tfvars.example and fill it in." >&2
    exit 1
fi

# Checked before anything is built: without it Argo CD cannot read the repo.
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

write_llm_key /dev/null
allowed_cidrs >/dev/null

use_subscription

terraform -chdir="$BOOTSTRAP" init -input=false
terraform -chdir="$BOOTSTRAP" apply

# Git names the identity and the Key Vault. They change only when infra/bootstrap is made
# anew, but then External Secrets would find nothing, so stop before the cluster is built.
client_id="$(tf_output "$BOOTSTRAP" external_secrets_client_id)"
vault="$(tf_output "$BOOTSTRAP" key_vault_name)"
if ! grep -qF "client-id: $client_id" deploy/argocd/apps/external-secrets.yaml \
    || ! grep -qF "vaultUrl: https://$vault.vault.azure.net" deploy/envs/aks/platform/secrets.yaml; then
    cat >&2 <<MSG
deploy/ does not match infra/bootstrap. Set these, merge to main, then run this again:
  deploy/argocd/apps/external-secrets.yaml
    azure.workload.identity/client-id: $client_id
  deploy/envs/aks/platform/secrets.yaml
    vaultUrl: https://$vault.vault.azure.net
MSG
    exit 1
fi

init_aks
terraform -chdir="$AKS" apply

# A kubeconfig of its own, so the developer's current context stays as it is.
KUBECONFIG="$(mktemp)"
export KUBECONFIG
trap 'rm -f "$KUBECONFIG"' EXIT
export CONTEXT=hare-aks
bash scripts/cloud-kubeconfig.sh

# Before Argo CD: with an empty Key Vault the ExternalSecrets fail, `platform` is not
# healthy, and hare-core is not deployed (3.7).
secrets="$(vault_secret list --vault-name "$vault" --query '[].name' --output tsv)"
grep -qx hare-llm-api-key <<<"$secrets" || bash scripts/cloud-llm-key.sh
grep -qx hare-auth-tokens <<<"$secrets" || bash scripts/cloud-token.sh

DEPLOY_KEY="$deploy_key" bash scripts/argocd-install.sh

# Last, because Argo CD has to bring what it needs. Until then everyone is refused (3.6).
bash scripts/cloud-allow-ip.sh

#!/usr/bin/env bash
# Upload NVIDIA_API_KEY from .env to Key Vault (docs/design/cloud-native-phase4.md 3.7), run
# by `make cloud-llm-key` and, when the Key Vault has none, by `make cloud-up`.
#
# Needs: CONTEXT, `az login`, and a cluster from `make cloud-up` on this machine. The key
# never appears in argv or a log.
set -euo pipefail

: "${CONTEXT:?}"
cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

use_subscription
vault="$(tf_output "$AKS" key_vault_name)"
need_cluster

tmp="$(mktemp -d "${TMPDIR:-/tmp}/hare-llm-key.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
umask 077
write_llm_key "$tmp/key"

vault_secret set --vault-name "$vault" --name hare-llm-api-key --file "$tmp/key" --output none
echo "Uploaded NVIDIA_API_KEY to $vault." >&2

roll_out hare-llm NVIDIA_API_KEY "$tmp/key"

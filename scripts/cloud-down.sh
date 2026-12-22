#!/usr/bin/env bash
# Destroy the AKS side (docs/design/cloud-native-phase4.md 3.8), run by `make cloud-down`,
# then fail if anything that may cost money is left. infra/bootstrap stays: the state
# storage and the budget alert.
#
# Terraform lists what it will destroy and asks first. The cluster's disks go with it
# (sessions, tasks, memory, workspace).
#
# Needs: `az login`, and the local state of infra/bootstrap.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

state_group="$(tf_output "$BOOTSTRAP" resource_group_name)"
use_subscription

init_aks
terraform -chdir="$AKS" destroy

# Azure makes NetworkWatcherRG by itself, free of charge, with the first virtual network.
resources="$(az resource list --subscription "$ARM_SUBSCRIPTION_ID" \
    --query '[].[resourceGroup, type, name]' -o tsv)"
left="$(awk -F '\t' -v keep="$state_group" \
    'NF && tolower($1) != tolower(keep) && tolower($1) != "networkwatcherrg"' <<<"$resources")"
if [[ -n "$left" ]]; then
    echo "Still in the subscription (resource group, type, name):" >&2
    echo "$left" >&2
    exit 1
fi
echo "Only $state_group (Terraform state) is left."

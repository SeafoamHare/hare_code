#!/usr/bin/env bash
# Build the Azure side (docs/design/cloud-native-phase4.md 3.4), run by `make cloud-up`:
# the state storage and budget alert, then the AKS cluster. Safe to run again.
#
# Terraform shows each plan and asks before it changes anything. The cluster costs money
# until `make cloud-down`.
#
# Needs: `az login`, and infra/bootstrap/terraform.tfvars.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/cloud-lib.sh
source scripts/cloud-lib.sh

if [[ ! -f "$BOOTSTRAP/terraform.tfvars" ]]; then
    echo "Missing $BOOTSTRAP/terraform.tfvars: copy terraform.tfvars.example and fill it in." >&2
    exit 1
fi

use_subscription

terraform -chdir="$BOOTSTRAP" init -input=false
terraform -chdir="$BOOTSTRAP" apply

init_aks
terraform -chdir="$AKS" apply

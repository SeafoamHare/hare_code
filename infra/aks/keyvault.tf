# Where the token hashes and the LLM key live (docs/design/cloud-native-phase4.md 3.7).
# Terraform never holds the values, or they would be in the state: `make cloud-token` and
# `make cloud-llm-key` upload them, and External Secrets copies them into the cluster.

data "azurerm_user_assigned_identity" "external_secrets" {
  name                = var.external_secrets_identity_name
  resource_group_name = var.bootstrap_resource_group_name
}

# Any source IP, like the API server: Entra ID sign-in only, and both the developer's and the
# cluster's IP change (docs/adr/0012-hare-core-on-the-public-internet.md).
#trivy:ignore:AZU-0013
resource "azurerm_key_vault" "hare" {
  name                = var.key_vault_name
  resource_group_name = azurerm_resource_group.hare.name
  location            = azurerm_resource_group.hare.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  sku_name            = "standard"

  rbac_authorization_enabled = true

  # The next `make cloud-up` uses the same name, so `make cloud-down` must be able to purge.
  purge_protection_enabled   = false
  soft_delete_retention_days = 7
}

# Being Owner of the subscription does not allow writing secrets.
resource "azurerm_role_assignment" "key_vault_write" {
  scope                = azurerm_key_vault.hare.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_role_assignment" "key_vault_read" {
  scope                = azurerm_key_vault.hare.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.external_secrets.principal_id
}

# Only this ServiceAccount of this cluster may use the identity. The issuer is new with every
# cluster, which is why this is not in infra/bootstrap.
resource "azurerm_federated_identity_credential" "external_secrets" {
  name                      = "aks-hare-external-secrets"
  user_assigned_identity_id = data.azurerm_user_assigned_identity.external_secrets.id
  issuer                    = azurerm_kubernetes_cluster.hare.oidc_issuer_url
  subject                   = "system:serviceaccount:external-secrets:external-secrets"
  audience                  = ["api://AzureADTokenExchange"]
}

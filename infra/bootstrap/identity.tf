# Two values that deploy/ on main refers to, so they must be the same after every
# `make cloud-down` and `make cloud-up` (docs/design/cloud-native-phase4.md 3.7): the client
# ID of the identity External Secrets uses, and the name of the Key Vault.

# Free, and may do nothing by itself: infra/aks gives it the Key Vault and says which
# ServiceAccount may use it.
resource "azurerm_user_assigned_identity" "external_secrets" {
  name                = "id-hare-external-secrets"
  resource_group_name = azurerm_resource_group.state.name
  location            = azurerm_resource_group.state.location

  lifecycle {
    prevent_destroy = true
  }
}

# Key Vault names are unique across all of Azure.
resource "random_string" "key_vault" {
  length  = 8
  upper   = false
  special = false

  lifecycle {
    prevent_destroy = true
  }
}

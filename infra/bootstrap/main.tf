# What must outlive `make cloud-down`: the state of infra/aks and the budget alert
# (docs/design/cloud-native-phase4.md 3.4, 3.8).

data "azurerm_client_config" "current" {}

resource "azurerm_resource_group" "state" {
  name     = "rg-hare-tfstate"
  location = var.location
}

# Storage account names are unique across all of Azure.
resource "random_string" "state" {
  length  = 8
  upper   = false
  special = false
}

# No IP rules, for the same reason as the API server in infra/aks: Entra ID sign-in only.
#trivy:ignore:AZU-0012
resource "azurerm_storage_account" "state" {
  name                = "haretfstate${random_string.state.result}"
  resource_group_name = azurerm_resource_group.state.name
  location            = azurerm_resource_group.state.location

  account_tier             = "Standard"
  account_replication_type = "LRS"

  # Entra ID only: no account keys, no anonymous reads.
  shared_access_key_enabled       = false
  allow_nested_items_to_be_public = false
  default_to_oauth_authentication = true
  min_tls_version                 = "TLS1_2"

  # An earlier version brings back a state that was overwritten or deleted.
  blob_properties {
    versioning_enabled = true

    delete_retention_policy {
      days = 30
    }

    container_delete_retention_policy {
      days = 30
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "state" {
  name                  = "tfstate"
  storage_account_id    = azurerm_storage_account.state.id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

# Being Owner of the subscription does not allow reading or writing blobs.
resource "azurerm_role_assignment" "state" {
  scope                = azurerm_storage_account.state.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

terraform {
  required_version = ">= 1.12.0, < 2.0.0"

  # Local state on purpose: this configuration makes the place where infra/aks keeps its
  # state (docs/design/cloud-native-phase4.md 3.4). It is not committed; if it is lost,
  # `terraform import` brings it back.

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}

# The subscription comes from ARM_SUBSCRIPTION_ID, which scripts/cloud-up.sh sets from `az`.
provider "azurerm" {
  features {}

  # The storage account refuses shared keys, which the provider would use by default.
  storage_use_azuread = true
}

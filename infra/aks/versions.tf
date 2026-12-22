terraform {
  required_version = ">= 1.12.0, < 2.0.0"

  # Entra ID only, locked with a blob lease. scripts/cloud-up.sh passes the storage account
  # and container from infra/bootstrap's outputs, because a backend cannot use variables.
  backend "azurerm" {
    key              = "aks.tfstate"
    use_azuread_auth = true
    use_cli          = true
  }

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16"
    }
  }
}

# The subscription comes from ARM_SUBSCRIPTION_ID, which scripts/cloud-up.sh sets from `az`.
provider "azurerm" {
  features {
    # The provider's default, spelled out: a soft-deleted Key Vault keeps its name taken.
    key_vault {
      purge_soft_delete_on_destroy = true
    }
  }
}

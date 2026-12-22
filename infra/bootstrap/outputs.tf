output "resource_group_name" {
  description = "Resource group that stays after `make cloud-down`."
  value       = azurerm_resource_group.state.name
}

output "storage_account_name" {
  description = "Storage account for the infra/aks backend."
  value       = azurerm_storage_account.state.name
}

output "container_name" {
  description = "Blob container for the infra/aks backend."
  value       = azurerm_storage_container.state.name
}

output "external_secrets_identity_name" {
  description = "Identity External Secrets reads Key Vault with."
  value       = azurerm_user_assigned_identity.external_secrets.name
}

output "external_secrets_client_id" {
  description = "Its client ID, for deploy/argocd/apps/external-secrets.yaml. Not a secret."
  value       = azurerm_user_assigned_identity.external_secrets.client_id
}

output "key_vault_name" {
  description = "Name infra/aks gives the Key Vault, for deploy/envs/aks/platform/secrets.yaml."
  value       = "kv-hare-${random_string.key_vault.result}"
}

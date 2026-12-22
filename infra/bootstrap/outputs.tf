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

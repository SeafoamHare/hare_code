output "resource_group_name" {
  description = "Resource group of the cluster."
  value       = azurerm_resource_group.hare.name
}

output "cluster_name" {
  description = "Name of the AKS cluster."
  value       = azurerm_kubernetes_cluster.hare.name
}

output "node_resource_group" {
  description = "The MC_* group AKS makes for the node, disks, load balancer and public IPs."
  value       = azurerm_kubernetes_cluster.hare.node_resource_group
}

output "key_vault_name" {
  description = "Key Vault with the token hashes and the LLM key."
  value       = azurerm_key_vault.hare.name
}

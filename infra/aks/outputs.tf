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

output "oidc_issuer_url" {
  description = "Issuer for the External Secrets federated identity."
  value       = azurerm_kubernetes_cluster.hare.oidc_issuer_url
}

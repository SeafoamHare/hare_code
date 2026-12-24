# The Azure side only; everything inside the cluster belongs to Argo CD
# (docs/design/cloud-native-phase4.md 3.4).

data "azurerm_client_config" "current" {}

resource "azurerm_resource_group" "hare" {
  name     = "rg-hare"
  location = var.location
}

# The API server takes any source IP: it accepts Entra ID sign-in only, and the developer's
# home IP changes, which would lock them out (3.4).
#trivy:ignore:AZU-0041
resource "azurerm_kubernetes_cluster" "hare" {
  name                = "aks-hare"
  resource_group_name = azurerm_resource_group.hare.name
  location            = azurerm_resource_group.hare.location
  dns_prefix          = "hare"
  sku_tier            = "Free"

  kubernetes_version        = var.kubernetes_version
  automatic_upgrade_channel = "patch"
  node_os_upgrade_channel   = "NodeImage"

  # No admin certificate exists, so none can end up in the state. `kubectl` signs in with
  # Entra ID, and Azure RBAC decides what it may do.
  local_account_disabled            = true
  role_based_access_control_enabled = true

  azure_active_directory_role_based_access_control {
    tenant_id          = data.azurerm_client_config.current.tenant_id
    azure_rbac_enabled = true
  }

  # External Secrets reads Key Vault with these instead of a stored client secret (3.7).
  oidc_issuer_enabled       = true
  workload_identity_enabled = true

  default_node_pool {
    name            = "system"
    vm_size         = var.node_vm_size
    node_count      = var.node_count
    os_disk_size_gb = var.os_disk_size_gb
    zones           = ["1"]

    # Lets Terraform replace the pool when the VM or disk size changes.
    temporary_name_for_rotation = "systemtmp"

    # No Pod gets more processes than this, so a fork bomb in one sandbox leaves the others
    # and hare-core alone (docs/design/cloud-native-phase5.md 3.6); AKS sets no limit itself.
    # Changing it replaces the node, about 9 minutes with hare-core down for part of them.
    # Same as on kind (deploy/kind/cluster.yaml).
    kubelet_config {
      pod_max_pid = 1024
    }

    upgrade_settings {
      max_surge = "10%"
    }
  }

  # A fixed node count: no node auto-provisioning.
  node_provisioning_profile {
    mode = "Manual"
  }

  identity {
    type = "SystemAssigned"
  }

  # Cilium enforces the NetworkPolicies, including the one that blocks IMDS (M18, M26).
  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
    network_data_plane  = "cilium"
    network_policy      = "cilium"
  }

  maintenance_window_auto_upgrade {
    frequency   = "Weekly"
    interval    = 1
    day_of_week = "Sunday"
    start_time  = "02:00"
    utc_offset  = "+08:00"
    duration    = 4
  }

  maintenance_window_node_os {
    frequency   = "Weekly"
    interval    = 1
    day_of_week = "Sunday"
    start_time  = "02:00"
    utc_offset  = "+08:00"
    duration    = 4
  }
}

# Being Owner of the subscription does not allow using the Kubernetes API.
resource "azurerm_role_assignment" "cluster_admin" {
  scope                = azurerm_kubernetes_cluster.hare.id
  role_definition_name = "Azure Kubernetes Service RBAC Cluster Admin"
  principal_id         = data.azurerm_client_config.current.object_id
}

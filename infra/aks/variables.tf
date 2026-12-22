# Defaults come from the measurements in docs/design/cloud-native-phase4.md section 1.

variable "location" {
  description = "Azure region (M16)."
  type        = string
  default     = "eastasia"
}

variable "kubernetes_version" {
  description = "Minor version only: AKS picks and upgrades the patch version (M17)."
  type        = string
  default     = "1.36"

  validation {
    condition     = can(regex("^1\\.[0-9]+$", var.kubernetes_version))
    error_message = "Use a minor version such as \"1.36\": a patch version drifts once AKS upgrades itself."
  }
}

variable "node_vm_size" {
  description = "VM size of the node (M16)."
  type        = string
  default     = "Standard_B2as_v2"
}

variable "node_count" {
  description = "Number of nodes."
  type        = number
  default     = 1
}

variable "os_disk_size_gb" {
  description = "OS disk size; 32 GiB is a P4 disk instead of the default 128 GiB P10 (M25)."
  type        = number
  default     = 32
}

# From infra/bootstrap's outputs; scripts/cloud-lib.sh sets them.

variable "bootstrap_resource_group_name" {
  description = "Resource group of infra/bootstrap, where the External Secrets identity is."
  type        = string
}

variable "external_secrets_identity_name" {
  description = "Identity External Secrets reads Key Vault with."
  type        = string
}

variable "key_vault_name" {
  description = "Name of the Key Vault, the same after every rebuild because Git refers to it."
  type        = string
}

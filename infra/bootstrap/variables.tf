variable "location" {
  description = "Azure region of the state storage."
  type        = string
  default     = "eastasia"
}

variable "budget_amount" {
  description = "Monthly budget for the whole subscription, in its billing currency."
  type        = number

  validation {
    condition     = var.budget_amount > 0
    error_message = "budget_amount must be greater than 0."
  }
}

variable "alert_email" {
  description = "Where the budget alerts go. Keep it in terraform.tfvars, which is not committed."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

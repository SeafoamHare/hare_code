# On the subscription, not a resource group: AKS puts the node, disks, load balancer and
# public IPs in its own MC_* group. Here, not in infra/aks, so it still watches for
# leftovers after `make cloud-down`.
resource "azurerm_consumption_budget_subscription" "monthly" {
  name            = "hare-monthly"
  subscription_id = "/subscriptions/${data.azurerm_client_config.current.subscription_id}"

  amount     = var.budget_amount
  time_grain = "Monthly"

  time_period {
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", plantimestamp())
  }

  notification {
    operator       = "GreaterThanOrEqualTo"
    threshold      = 50
    threshold_type = "Actual"
    contact_emails = [var.alert_email]
  }

  notification {
    operator       = "GreaterThanOrEqualTo"
    threshold      = 90
    threshold_type = "Actual"
    contact_emails = [var.alert_email]
  }

  notification {
    operator       = "GreaterThanOrEqualTo"
    threshold      = 100
    threshold_type = "Forecasted"
    contact_emails = [var.alert_email]
  }

  lifecycle {
    # The start date is the month of the first apply; later months must not replace it.
    ignore_changes = [time_period]
  }
}

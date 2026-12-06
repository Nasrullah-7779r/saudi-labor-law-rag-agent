# Early warning on the usage guard's global daily token budget.
# The chat Lambda emits GlobalDailyTokens (the UTC day's running total, read back from the
# usage table after each turn) as an EMF metric; see backend/src/labor_law_agent/chat_metrics.py.
# The total restarts at 0 each UTC day, so Maximum over 5 minutes tracks the day exactly.
# Docs: registry.terraform.io/providers/hashicorp/aws/6.x cloudwatch_metric_alarm, sns_topic_subscription.

locals {
  chat_metrics_namespace = "SaudiLaborLawAgent" # keep in sync with CHAT_METRICS_NAMESPACE
  chat_metrics_service   = "chat"               # POWERTOOLS_SERVICE_NAME on the chat Lambda
}

resource "aws_sns_topic" "owner_alerts" {
  name = "${local.name}-owner-alerts"
}

# AWS emails a confirmation link; alerts are delivered only after it is clicked.
resource "aws_sns_topic_subscription" "owner_alerts_email" {
  topic_arn = aws_sns_topic.owner_alerts.arn
  protocol  = "email"
  endpoint  = var.budget_alert_email
}

resource "aws_cloudwatch_metric_alarm" "global_daily_tokens_80pct" {
  alarm_name          = "${local.name}-global-daily-tokens-80pct"
  alarm_description   = "The demo has used 80% of today's global token budget (usage guard)."
  namespace           = local.chat_metrics_namespace
  metric_name         = "GlobalDailyTokens"
  dimensions          = { service = local.chat_metrics_service }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = floor(var.global_daily_token_budget * 0.8)
  # No traffic means no data point: that is not a breach.
  treat_missing_data = "notBreaching"
  alarm_actions      = [aws_sns_topic.owner_alerts.arn]
}

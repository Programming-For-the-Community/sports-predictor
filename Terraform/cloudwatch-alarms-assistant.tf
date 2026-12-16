# The assistant's own metric, from the agents' per-turn JSON log lines
# (Source/library/assistant/turn_log.py): SportsPredictor/Assistant Turns,
# by agent and outcome (answered, blocked, quota, failed, ...). The
# assistant dashboard charts it and the alarms below watch it -- alarms
# can't use SEARCH(), so they read this metric with known dimensions.

locals {
  assistant_metric_namespace = "SportsPredictor/Assistant"
}

resource "aws_cloudwatch_log_metric_filter" "assistant_turns" {
  for_each = local.assistant_agents

  name           = "${var.project}-assistant-${each.key}-turns"
  log_group_name = local.assistant_runtime_log_groups[each.key]
  pattern        = "{ $.assistant_turn IS TRUE }"

  metric_transformation {
    name      = "Turns"
    namespace = local.assistant_metric_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      agent   = "$.agent"
      outcome = "$.outcome"
    }
  }
}

# Critical: an answer failed outright (model, tool or guardrail error).
resource "aws_cloudwatch_metric_alarm" "assistant_failures" {
  alarm_name          = "${var.project}-assistant-failures"
  alarm_description   = "An assistant turn (either agent) failed in the last 5 minutes -- the user saw 'Something went wrong'."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]

  dynamic "metric_query" {
    for_each = local.assistant_agents
    content {
      id = "failed_${metric_query.key}"
      metric {
        namespace   = local.assistant_metric_namespace
        metric_name = "Turns"
        dimensions  = { agent = metric_query.key, outcome = "failed" }
        period      = 300
        stat        = "Sum"
      }
    }
  }

  metric_query {
    id          = "failed"
    expression  = "SUM([${join(", ", [for agent in keys(local.assistant_agents) : "failed_${agent}"])}])"
    label       = "Failed assistant turns"
    return_data = true
  }

  tags = local.assistant_tags
}

# A signed-in caller reached a runtime without going through CloudFront
# (outcome "origin_rejected" -- Source/library/assistant/origin.py). Only fires
# once var.assistant_require_origin is on.
resource "aws_cloudwatch_metric_alarm" "assistant_origin_rejections" {
  alarm_name          = "${var.project}-assistant-origin-rejections"
  alarm_description   = "An assistant request (either agent) skipped CloudFront in the last 5 minutes and was rejected -- a valid token used against the runtime endpoint directly."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]

  dynamic "metric_query" {
    for_each = local.assistant_agents
    content {
      id = "origin_rejected_${metric_query.key}"
      metric {
        namespace   = local.assistant_metric_namespace
        metric_name = "Turns"
        dimensions  = { agent = metric_query.key, outcome = "origin_rejected" }
        period      = 300
        stat        = "Sum"
      }
    }
  }

  metric_query {
    id          = "origin_rejected"
    expression  = "SUM([${join(", ", [for agent in keys(local.assistant_agents) : "origin_rejected_${agent}"])}])"
    label       = "Assistant requests that skipped CloudFront"
    return_data = true
  }

  tags = local.assistant_tags
}

# 7 alarms: predict / predict-read errors, predict duration, DynamoDB system
# errors, the training orchestrator's failed/timed-out executions and API
# Gateway 5XX (the assistant's own is in cloudwatch-alarms-assistant.tf).
# Each emails var.alert_email through sns-ops-alerts.tf. Signals nobody is
# emailed about are charts on that dashboard (cloudwatch-dashboard-platform.tf),
# not alarms: an alarm is billed per metric, a chart isn't.
#
# The aggregate alarms use explicit per-resource metric_query blocks
# combined by an expression: PutMetricAlarm rejects SEARCH(), and caps the
# array at 10 entries including that expression.
locals {
  alarm_all_sports = ["nfl", "ncaafb", "nba", "ncaambb", "pga", "f1", "nhl"]

  # 80% of the predict Lambdas' 600 s timeout (lambda-*-predict.tf).
  predict_duration_alarm_ms = 480000

  alarm_dynamodb_tables = [
    aws_dynamodb_table.entities.name,
    aws_dynamodb_table.events.name,
    aws_dynamodb_table.player_game_stats.name,
    aws_dynamodb_table.team_game_stats.name,
    aws_dynamodb_table.predictions.name,
    aws_dynamodb_table.sport_registry.name,
  ]
}

# ── Predict / predict-read Lambda Errors (Critical) ────────────────────

resource "aws_cloudwatch_metric_alarm" "predict_errors" {
  alarm_name          = "${var.project}-predict-lambda-errors"
  alarm_description   = "Any predict Lambda (any sport) errored in the last 5 minutes -- the heavier compute path behind a cache miss."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]

  dynamic "metric_query" {
    for_each = local.alarm_all_sports
    content {
      id          = "m${index(local.alarm_all_sports, metric_query.value) + 1}"
      return_data = false
      metric {
        metric_name = "Errors"
        namespace   = "AWS/Lambda"
        period      = 300
        stat        = "Sum"
        dimensions = {
          FunctionName = "${var.project}-${metric_query.value}-predict"
        }
      }
    }
  }

  metric_query {
    id          = "total"
    expression  = join("+", [for i in range(length(local.alarm_all_sports)) : "m${i + 1}"])
    label       = "Total predict Errors"
    return_data = true
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

resource "aws_cloudwatch_metric_alarm" "predict_read_errors" {
  # Plain single-metric alarm, not the dynamic multi-sport metric_query
  # pattern every other Lambda-family alarm here uses -- predict-read
  # consolidated into ONE shared Lambda serving every sport,
  # so there's only one FunctionName dimension left to alarm on. Real
  # trade-off: per-sport error breakdown is no longer available as a
  # CloudWatch metric (dimensions are per-function); it's still visible via
  # Logs Insights, filtering on the "sport" field log_viewer_analytics
  # writes into every log line (cloudwatch-dashboard-application.tf).
  alarm_name          = "${var.project}-predict-read-lambda-errors"
  alarm_description   = "The shared predict-read Lambda (every sport) errored in the last 5 minutes -- the user-facing cache-read path the frontend calls directly."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  period              = 300
  statistic           = "Sum"
  dimensions = {
    FunctionName = aws_lambda_function.predict_read.function_name
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

# ── Predict duration p99 (Critical) ───────────────────────────────────
# MAX() takes no named metrics in an alarm, so each sport's comparison is a
# 0/1 series and the alarm fires on their OR.

resource "aws_cloudwatch_metric_alarm" "predict_duration_p99" {
  alarm_name          = "${var.project}-predict-duration-p99"
  alarm_description   = "p99 duration on at least one predict Lambda exceeded 80% of its 600 s timeout (${local.predict_duration_alarm_ms} ms) in the last 5 minutes."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0 # boolean expression below (0 = no sport over threshold, 1 = at least one is)
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]

  dynamic "metric_query" {
    for_each = local.alarm_all_sports
    content {
      id          = "m${metric_query.key + 1}"
      return_data = false
      metric {
        metric_name = "Duration"
        namespace   = "AWS/Lambda"
        period      = 300
        stat        = "p99"
        dimensions = {
          FunctionName = "${var.project}-${metric_query.value}-predict"
        }
      }
    }
  }

  metric_query {
    id          = "total"
    expression  = join(" OR ", [for i in range(length(local.alarm_all_sports)) : "m${i + 1}>${local.predict_duration_alarm_ms}"])
    label       = "Any predict Lambda over ${local.predict_duration_alarm_ms} ms p99"
    return_data = true
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

# ── DynamoDB SystemErrors, aggregate across 6 tables (Critical) ─────────

resource "aws_cloudwatch_metric_alarm" "dynamodb_system_errors" {
  alarm_name          = "${var.project}-dynamodb-system-errors"
  alarm_description   = "Any of the 6 DynamoDB tables returned a SystemError (AWS-side fault, not a client throttle) in the last 5 minutes."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]

  dynamic "metric_query" {
    for_each = local.alarm_dynamodb_tables
    content {
      id          = "m${metric_query.key + 1}"
      return_data = false
      metric {
        metric_name = "SystemErrors"
        namespace   = "AWS/DynamoDB"
        period      = 300
        stat        = "Sum"
        dimensions = {
          TableName = metric_query.value
        }
      }
    }
  }

  metric_query {
    id          = "total"
    expression  = join("+", [for i in range(length(local.alarm_dynamodb_tables)) : "m${i + 1}"])
    label       = "Total DynamoDB SystemErrors"
    return_data = true
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

# ── Step Functions execution health ───────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "training_orchestrator_failed" {
  alarm_name          = "${var.project}-training-orchestrator-executions-failed"
  alarm_description   = "The monthly training orchestrator's own execution failed (not an individual target -- TrainAllTargets tolerates those; this is the top-level state machine itself)."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  period              = 300
  statistic           = "Sum"
  dimensions = {
    StateMachineArn = aws_sfn_state_machine.training_orchestrator.arn
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

resource "aws_cloudwatch_metric_alarm" "training_orchestrator_timed_out" {
  alarm_name          = "${var.project}-training-orchestrator-executions-timed-out"
  alarm_description   = "The training orchestrator's own execution timed out."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]
  namespace           = "AWS/States"
  metric_name         = "ExecutionsTimedOut"
  period              = 300
  statistic           = "Sum"
  dimensions = {
    StateMachineArn = aws_sfn_state_machine.training_orchestrator.arn
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

# ── API Gateway ───────────────────────────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "api_gateway_5xx" {
  alarm_name          = "${var.project}-api-gateway-5xx"
  alarm_description   = "The shared API Gateway returned a 5XX in the last 5 minutes."
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.ops_alerts.arn]
  namespace           = "AWS/ApiGateway"
  metric_name         = "5XXError"
  period              = 300
  statistic           = "Sum"
  dimensions = {
    ApiName = aws_api_gateway_rest_api.main.name
    Stage   = aws_api_gateway_stage.main.stage_name
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "observability"
  })
}

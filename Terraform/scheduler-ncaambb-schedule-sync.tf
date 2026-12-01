# EventBridge Scheduler resource that directly invokes the
# ncaambb-schedule-sync Lambda (lambda-ncaambb-schedule-sync.tf), not
# routed through Step Functions. The Lambda walks the season's schedule
# internally in one invocation.
#
# Daily, 09:30 UTC, after NBA's 09:00 run and before 10:00 ingest:
# conference-tournament and March Madness games are listed as TBD until
# their teams are known. Year-round, not gated to the season, so it seeds
# next season's schedule ahead of opening night.
resource "aws_scheduler_schedule" "ncaambb_schedule_sync" {
  name        = "${var.project}-ncaambb-schedule-sync"
  description = "Invokes the ncaambb-schedule-sync Lambda daily at 09:30 UTC to seed/refresh the current NCAA MBB season's schedule."
  group_name  = aws_scheduler_schedule_group.sports_predictor.name

  schedule_expression          = "cron(30 9 * * ? *)"
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.ncaambb_schedule_sync.arn
    role_arn = aws_iam_role.eventbridge_invoke.arn
  }
}

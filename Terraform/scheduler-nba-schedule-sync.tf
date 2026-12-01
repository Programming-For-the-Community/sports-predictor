# EventBridge Scheduler resource that directly invokes the
# nba-schedule-sync Lambda (lambda-nba-schedule-sync.tf), not routed
# through Step Functions. The Lambda walks the season's schedule
# internally in one invocation.
#
# Daily, 09:00 UTC, an hour before ingest: NBA Cup knockout and playoff
# games are listed as TBD until their teams are known. Year-round, not gated
# to the season, so it seeds next season's schedule ahead of opening night.
resource "aws_scheduler_schedule" "nba_schedule_sync" {
  name        = "${var.project}-nba-schedule-sync"
  description = "Invokes the nba-schedule-sync Lambda daily at 09:00 UTC to seed/refresh the current NBA season's schedule."
  group_name  = aws_scheduler_schedule_group.sports_predictor.name

  schedule_expression          = "cron(0 9 * * ? *)"
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.nba_schedule_sync.arn
    role_arn = aws_iam_role.eventbridge_invoke.arn
  }
}

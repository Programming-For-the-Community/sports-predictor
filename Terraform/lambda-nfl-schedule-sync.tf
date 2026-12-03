# NFL schedule-sync Lambda. Triggered directly by EventBridge Scheduler
# (scheduler-nfl-schedule-sync.tf). Walks every week of the current NFL
# season in one invocation and writes each week's scoreboard to S3, the
# same raw bucket + key pattern daily ingest already uses; normalize's
# existing S3 trigger picks these up automatically.
#
# Code is deployed by the nfl_data_pipeline workflow (via `aws lambda
# update-function-code`), not by Terraform, using a placeholder ZIP with
# lifecycle.ignore_changes.
#
# Reuses aws_iam_role.lambda_pipeline rather than a new role: this
# Lambda needs exactly one permission (s3:PutObject on the raw bucket),
# already a strict subset of what that role grants ingest/normalize.

resource "aws_cloudwatch_log_group" "nfl_schedule_sync" {
  name              = "/aws/lambda/${var.project}-nfl-schedule-sync"
  retention_in_days = 30

  tags = merge(local.common_tags, {
    Sport     = "nfl"
    Component = "ingestion"
  })
}

data "archive_file" "nfl_schedule_sync_placeholder" {
  type        = "zip"
  output_path = "${path.module}/nfl-schedule-sync-placeholder.zip"
  source {
    content  = "def lambda_handler(event, context): return {'statusCode': 200, 'body': 'placeholder -- deploy via nfl_data_pipeline workflow'}"
    filename = "handler.py"
  }
}

resource "aws_lambda_function" "nfl_schedule_sync" {
  function_name = "${var.project}-nfl-schedule-sync"
  description   = "Walks every week of the current NFL season and writes each week's scoreboard to S3. Triggered by EventBridge Scheduler -- see scheduler-nfl-schedule-sync.tf."
  role          = aws_iam_role.lambda_pipeline.arn
  runtime       = "python3.12"
  handler       = "handler.lambda_handler"
  # ~23 sequential ESPN calls, rate-limited (library/http/client.py's
  # default min_interval_seconds=0.3), plus each call's own up-to-5-attempt
  # retry/backoff on failure.
  timeout     = 600
  memory_size = 256

  filename         = data.archive_file.nfl_schedule_sync_placeholder.output_path
  source_code_hash = data.archive_file.nfl_schedule_sync_placeholder.output_base64sha256

  environment {
    variables = merge(local.lambda_tls_environment, {
      # handler.py's depth_chart_cache.attach_depth_charts calls library.
      # aws.account.get_account_id() unconditionally (for S3's
      # ExpectedBucketOwner) -- missing here since this Lambda was first
      # created, same latent gap found live in every live-scores Lambda
      # 2026-09-19 (see lambda-nfl-live-scores.tf). Not confirmed firing in
      # this Lambda's own recent logs, but will raise the moment that
      # enrichment path runs without it.
      AWS_ACCOUNT_ID    = var.account_id
      RAW_BUCKET_NAME   = aws_s3_bucket.raw_data_lake.bucket
      ESPN_API_ROOT_URL = var.espn_api_root_url
      ESPN_USER_AGENT   = var.espn_user_agent
    })
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.nfl_schedule_sync.name
  }

  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }

  tags = merge(local.common_tags, {
    Sport     = "nfl"
    Component = "ingestion"
  })
}

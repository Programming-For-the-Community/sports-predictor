# Emails ops_alerts whenever an APK is published, replaced or deleted. One
# per release is expected; any other is a build that didn't come from
# mobile_sync_deploy.yml.
resource "aws_cloudwatch_event_rule" "apk_published" {
  name        = "${var.project}-apk-published"
  description = "Fires when an object in the mobile-releases bucket is created or deleted."

  event_pattern = jsonencode({
    source      = ["aws.s3"]
    detail-type = ["Object Created", "Object Deleted"]
    detail = {
      bucket = { name = [aws_s3_bucket.mobile_releases.bucket] }
      # The lifecycle rule's expiry of old builds is routine.
      reason = [{ anything-but = ["Lifecycle Expiration"] }]
    }
  })

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "mobile"
  })
}

resource "aws_cloudwatch_event_target" "apk_published_to_ops_alerts" {
  rule = aws_cloudwatch_event_rule.apk_published.name
  arn  = aws_sns_topic.ops_alerts.arn

  input_transformer {
    input_paths = {
      change  = "$.detail-type"
      key     = "$.detail.object.key"
      version = "$.detail.object.version-id"
      source  = "$.detail.source-ip-address"
      time    = "$.time"
    }
    input_template = "\"APK bucket change: <change> <key> (version <version>) from <source> at <time>. Expected once per release from mobile_sync_deploy.yml.\""
  }
}

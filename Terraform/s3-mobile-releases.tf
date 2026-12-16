# Holds the Android APK, synced here by mobile_sync_deploy.yml as one object
# at a stable key (app/sports-predictor.apk) whose user metadata
# (version-code, version-name, sha256, notes) is how the app and the website
# learn a new release exists. Versioning keeps the previous builds.
#
# Private. Readers: the app-release Lambda (lambda-app-release.tf), whose
# presigned URLs are how signed-in users download, and -- while
# var.apk_public_download is on -- CloudFront's /app/* behavior
# (cloudfront.tf), via the same origin access control as the frontend
# bucket. No s3:ListBucket grant, so a missing key is a 403 (CloudFront's
# 403 page), never the frontend's 404-to-index.html fallback.
locals {
  apk_key = "app/sports-predictor.apk"
}

# The principal running this apply -- the GitHub deploy role in CI, which
# is also what mobile_sync_deploy.yml uploads as.
data "aws_caller_identity" "current" {}

data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
}

resource "aws_s3_bucket" "mobile_releases" {
  bucket        = local.mobile_releases_bucket
  force_destroy = var.allow_destroy

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "mobile"
  })
}

resource "aws_s3_bucket_public_access_block" "mobile_releases" {
  bucket = aws_s3_bucket.mobile_releases.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "mobile_releases" {
  bucket = aws_s3_bucket.mobile_releases.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "mobile_releases" {
  bucket = aws_s3_bucket.mobile_releases.id

  versioning_configuration {
    status = "Enabled"
  }
}

# Keeps the last 5 superseded builds for rollback.
resource "aws_s3_bucket_lifecycle_configuration" "mobile_releases" {
  bucket = aws_s3_bucket.mobile_releases.id

  rule {
    id     = "keep-recent-builds"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days           = 1
      newer_noncurrent_versions = 5
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.mobile_releases]
}

data "aws_iam_policy_document" "mobile_releases_bucket" {
  statement {
    sid       = "AllowCloudFrontOACGetObject"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.mobile_releases.arn}/*"]

    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.main.arn]
    }
  }

  # Only the deploy role may publish, replace or delete a build. Applying
  # as anyone else moves this grant to that principal until CI applies
  # again; the bucket policy itself stays editable either way.
  statement {
    sid       = "DenyWritesExceptDeployRole"
    effect    = "Deny"
    actions   = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectTagging", "s3:PutObjectVersionTagging"]
    resources = ["${aws_s3_bucket.mobile_releases.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [data.aws_iam_session_context.current.issuer_arn]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.mobile_releases.arn, "${aws_s3_bucket.mobile_releases.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "mobile_releases" {
  bucket = aws_s3_bucket.mobile_releases.id
  policy = data.aws_iam_policy_document.mobile_releases_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.mobile_releases]
}

# Every new, replaced or deleted object in the bucket goes to EventBridge,
# where ops_alerts (eventbridge-apk-published.tf) emails each one.
resource "aws_s3_bucket_notification" "mobile_releases" {
  bucket      = aws_s3_bucket.mobile_releases.id
  eventbridge = true
}

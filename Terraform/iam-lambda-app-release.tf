# app-release's own role: read the one APK object (and its versions, so a
# presigned URL can pin the version whose sha256 it returned). A presigned
# URL acts with this role's permissions, so this is also all a download
# link can reach. Not in the VPC, so it needs no network permissions.
data "aws_iam_policy_document" "lambda_app_release_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda_app_release" {
  name               = "${var.project}-lambda-app-release-exec"
  assume_role_policy = data.aws_iam_policy_document.lambda_app_release_assume.json

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "mobile"
  })
}

resource "aws_iam_role_policy_attachment" "lambda_app_release_logs" {
  role       = aws_iam_role.lambda_app_release.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "lambda_app_release" {
  statement {
    sid       = "ReadApk"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${aws_s3_bucket.mobile_releases.arn}/${local.apk_key}"]
  }
}

resource "aws_iam_role_policy" "lambda_app_release" {
  name   = "${var.project}-lambda-app-release"
  role   = aws_iam_role.lambda_app_release.id
  policy = data.aws_iam_policy_document.lambda_app_release.json
}

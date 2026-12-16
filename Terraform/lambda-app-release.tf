# App-release Lambda: GET /mobile/release (api-gateway-app-release.tf), the
# published APK's release metadata and, on request, a 5-minute presigned
# download URL -- Source/library/serving/app_release.py. Signed-in users
# only, through the API's Cognito authorizer.
#
# Code is deployed by shared_lambdas_deploy.yml (via `aws lambda
# update-function-code`), not by Terraform, using a placeholder ZIP with
# lifecycle.ignore_changes.

resource "aws_cloudwatch_log_group" "app_release" {
  name              = "/aws/lambda/${var.project}-app-release"
  retention_in_days = 30

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "mobile"
  })
}

data "archive_file" "app_release_placeholder" {
  type        = "zip"
  output_path = "${path.module}/app-release-placeholder.zip"
  source {
    content  = "def lambda_handler(event, context): return {'statusCode': 200, 'body': 'placeholder -- deploy via shared_lambdas_deploy workflow'}"
    filename = "handler.py"
  }
}

resource "aws_lambda_function" "app_release" {
  function_name = "${var.project}-app-release"
  description   = "GET /mobile/release: the published Android APK's version, sha256 and notes, plus a 5-minute presigned download URL for signed-in users. See api-gateway-app-release.tf."
  role          = aws_iam_role.lambda_app_release.arn
  runtime       = "python3.12"
  handler       = "handler.lambda_handler"
  timeout       = 10
  memory_size   = 256

  filename         = data.archive_file.app_release_placeholder.output_path
  source_code_hash = data.archive_file.app_release_placeholder.output_base64sha256

  environment {
    variables = merge(local.lambda_tls_environment, {
      MOBILE_RELEASES_BUCKET_NAME = aws_s3_bucket.mobile_releases.bucket
    })
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.app_release.name
  }

  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "mobile"
  })
}

resource "aws_lambda_permission" "api_gateway_invoke_app_release" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.app_release.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.main.execution_arn}/*/GET/mobile/release"
}

# GET /mobile/release -> app-release (lambda-app-release.tf), behind the
# Cognito authorizer. CloudFront routes /mobile/* to the API
# (cloudfront.tf's api_path_prefixes).
#
# The deployment trigger list in api-gateway-nfl-predict.tf includes these
# resources so API Gateway actually redeploys when they change.

resource "aws_api_gateway_resource" "mobile" {
  rest_api_id = aws_api_gateway_rest_api.main.id
  parent_id   = aws_api_gateway_rest_api.main.root_resource_id
  path_part   = "mobile"
}

resource "aws_api_gateway_resource" "mobile_release" {
  rest_api_id = aws_api_gateway_rest_api.main.id
  parent_id   = aws_api_gateway_resource.mobile.id
  path_part   = "release"
}

resource "aws_api_gateway_method" "mobile_release" {
  rest_api_id   = aws_api_gateway_rest_api.main.id
  resource_id   = aws_api_gateway_resource.mobile_release.id
  http_method   = "GET"
  authorization = "COGNITO_USER_POOLS"
  authorizer_id = aws_api_gateway_authorizer.cognito.id
}

resource "aws_api_gateway_integration" "mobile_release" {
  rest_api_id             = aws_api_gateway_rest_api.main.id
  resource_id             = aws_api_gateway_resource.mobile_release.id
  http_method             = aws_api_gateway_method.mobile_release.http_method
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = aws_lambda_function.app_release.invoke_arn
}

# --- CORS preflight (OPTIONS) -------------------------------------------

resource "aws_api_gateway_method" "mobile_release_cors" {
  rest_api_id   = aws_api_gateway_rest_api.main.id
  resource_id   = aws_api_gateway_resource.mobile_release.id
  http_method   = "OPTIONS"
  authorization = "NONE"
}

resource "aws_api_gateway_integration" "mobile_release_cors" {
  rest_api_id = aws_api_gateway_rest_api.main.id
  resource_id = aws_api_gateway_resource.mobile_release.id
  http_method = aws_api_gateway_method.mobile_release_cors.http_method
  type        = "MOCK"

  request_templates = {
    "application/json" = jsonencode({ statusCode = 200 })
  }
}

resource "aws_api_gateway_method_response" "mobile_release_cors" {
  rest_api_id = aws_api_gateway_rest_api.main.id
  resource_id = aws_api_gateway_resource.mobile_release.id
  http_method = aws_api_gateway_method.mobile_release_cors.http_method
  status_code = "200"

  response_parameters = {
    "method.response.header.Access-Control-Allow-Headers" = true
    "method.response.header.Access-Control-Allow-Methods" = true
    "method.response.header.Access-Control-Allow-Origin"  = true
  }
}

resource "aws_api_gateway_integration_response" "mobile_release_cors" {
  rest_api_id = aws_api_gateway_rest_api.main.id
  resource_id = aws_api_gateway_resource.mobile_release.id
  http_method = aws_api_gateway_method.mobile_release_cors.http_method
  status_code = aws_api_gateway_method_response.mobile_release_cors.status_code

  # API Gateway refuses an integration response before its integration exists.
  depends_on = [aws_api_gateway_integration.mobile_release_cors]

  response_parameters = {
    "method.response.header.Access-Control-Allow-Headers" = "'Content-Type,Authorization'"
    "method.response.header.Access-Control-Allow-Methods" = "'GET,OPTIONS'"
    "method.response.header.Access-Control-Allow-Origin"  = "'*'"
  }
}

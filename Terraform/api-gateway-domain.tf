# CloudFront's API origin. The default execute-api endpoint is disabled
# (api-gateway.tf), so this domain is the only way in.
resource "aws_api_gateway_domain_name" "main" {
  domain_name              = local.api_domain
  regional_certificate_arn = aws_acm_certificate_validation.api_gateway.certificate_arn
  # TLS 1.3 and 1.2 with forward-secret ciphers only, offering hybrid
  # post-quantum key exchange (X25519MLKEM768). BASIC accepts any TLS server
  # name; STRICT would reject requests whose server name isn't this domain.
  security_policy      = "SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09"
  endpoint_access_mode = "BASIC"

  endpoint_configuration {
    types = ["REGIONAL"]
  }

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "serving"
  })
}

# No base_path -- the custom domain's own root maps directly to this
# stage, replacing the stage-prefix job cloudfront.tf's origin_path used
# to do against the raw execute-api endpoint.
resource "aws_api_gateway_base_path_mapping" "main" {
  api_id      = aws_api_gateway_rest_api.main.id
  stage_name  = aws_api_gateway_stage.main.stage_name
  domain_name = aws_api_gateway_domain_name.main.domain_name
}

# CloudFront's "api" origin (cloudfront.tf) resolves this via public DNS
# same as any custom origin -- not meant for a browser to hit directly,
# though nothing stops it; real user traffic still goes through
# local.domain via CloudFront, unaffected by this record existing.
resource "aws_route53_record" "api_gateway" {
  zone_id = var.hosted_zone_id
  name    = aws_api_gateway_domain_name.main.domain_name
  type    = "A"

  alias {
    name                   = aws_api_gateway_domain_name.main.regional_domain_name
    zone_id                = aws_api_gateway_domain_name.main.regional_zone_id
    evaluate_target_health = false
  }
}

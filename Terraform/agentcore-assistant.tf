# The in-app assistant: two agents (public: predictions and model
# performance; admin: cost and traffic too) on Amazon Bedrock AgentCore
# Runtime, both running the one image built from Source/agents/assistant.
# ASSISTANT_PROFILE picks the agent; each gets its own role
# (iam-assistant-agents.tf), Cognito JWT authorizer, guardrail, memory and
# settings. The app reaches them through CloudFront at /assistant/predictions
# and /assistant/admin (cloudfront.tf).
#
# The image tag is set by agentcore_runtime_deploy.yml after each build,
# from the "-latest" tag Terraform creates the runtimes with.

locals {
  assistant_image_name = "assistant-agent"

  # Every limit the agents and tools read (Source/library/assistant/
  # settings.py). Change one here and apply; no code release needed.
  assistant_settings = {
    ASSISTANT_MODEL_ID   = local.assistant_model_id
    ASSISTANT_EFFORT     = local.assistant_effort == "none" ? "" : local.assistant_effort
    ASSISTANT_MAX_TOKENS = "4096"
    # Steps per answer (the main cap), calls one step may make, and how many
    # run at once; the tool Lambdas' reserved concurrency caps all users
    # together (lambda-assistant-tools.tf).
    ASSISTANT_MAX_STEPS          = "4"
    ASSISTANT_MAX_CALLS_PER_STEP = "10"
    ASSISTANT_PARALLEL_TOOLS     = "4"
    ASSISTANT_MAX_MESSAGE_CHARS  = "1000"
    ASSISTANT_HISTORY_TURNS      = "10"
    ASSISTANT_MAX_SESSION_TURNS  = "30"
    ASSISTANT_TEMPERATURE        = tostring(var.assistant_temperature)
  }
  # Model, effort and temperature: variables.tf. A us.
  # inference profile routes to the regions below; the role may invoke the
  # model in each.
  assistant_model_id         = var.assistant_model
  assistant_foundation_model = trimprefix(local.assistant_model_id, "us.")
  assistant_effort           = var.assistant_effort
  assistant_model_regions    = ["us-east-1", "us-east-2", "us-west-2"]

  assistant_daily_limits = {
    public = tostring(var.assistant_daily_limit_public)
    admin  = tostring(var.assistant_daily_limit_admin)
  }
  assistant_tool_settings = {
    # Rows a tool returns in one list (a full NCAAMBB day, a golf field) and
    # the size cap on one tool result (~20K tokens); totals cover every row.
    ASSISTANT_MAX_ROWS          = "100"
    ASSISTANT_MAX_RESULT_CHARS  = "80000"
    ASSISTANT_MAX_TREND_POINTS  = "400"
    ASSISTANT_HOURLY_TREND_DAYS = "7"
    ASSISTANT_REPEAT_MIN_BLOCKS = "100"
    ASSISTANT_REPEAT_MIN_DAYS   = "3"
  }
  # Contextual grounding on the public agent's answers -- off until the eval
  # shows invented numbers getting through (see the plan's phase 6).
  assistant_public_grounding = false

  assistant_agents = {
    public = {
      runtime_name = "sports_predictor_assistant_public"
      memory_name  = "sports_predictor_assistant_public"
      guardrail    = aws_bedrock_guardrail_version.assistant_public
      grounding    = local.assistant_public_grounding
    }
    admin = {
      runtime_name = "sports_predictor_assistant_admin"
      memory_name  = "sports_predictor_assistant_admin"
      guardrail    = aws_bedrock_guardrail_version.assistant_admin
      grounding    = false
    }
  }

  cognito_discovery_url = "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.main.id}/.well-known/openid-configuration"
  # ID tokens carry the app client id as their audience.
  cognito_app_clients = [aws_cognito_user_pool_client.web.id, aws_cognito_user_pool_client.mobile.id]

  assistant_tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "assistant"
  })
}

# CloudFront sends this header and secret on every request to the assistant
# origin (cloudfront.tf); the runtimes hold only its SHA-256 and reject a
# request without it (Source/library/assistant/origin.py), so the WAF's
# rate limits and the geo restriction can't be skipped by calling the
# runtimes' public endpoint directly. AgentCore forwards a custom header to
# the container only when its name has this prefix and it is allowlisted.
resource "random_password" "assistant_origin_secret" {
  length  = 48
  special = false
}

locals {
  assistant_origin_header = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Origin-Verify"
}

# Daily question counters (TTL'd) and saved favourite teams, keyed by the
# caller's Cognito sub -- Source/library/assistant/user_store.py.
resource "aws_dynamodb_table" "assistant" {
  name         = "${var.project}-assistant"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  deletion_protection_enabled = !var.allow_destroy

  tags = local.assistant_tags
}

# Conversation memory: one event per turn, under the caller's sub
# (Source/library/assistant/history.py), kept 7 days, the shortest the
# service allows. The user-preference strategy reads those events and keeps
# how each user has asked to be answered as long-term records under
# /preferences/<sub> (Source/library/assistant/preferences.py); favourite
# teams stay in DynamoDB. Names allow letters, digits and underscores only.
resource "awscc_bedrockagentcore_memory" "assistant" {
  for_each = local.assistant_agents

  name                  = each.value.memory_name
  description           = "Assistant (${each.key}) conversation turns, 7 days, and each user's answer preferences."
  event_expiry_duration = 7

  memory_strategies = [{
    user_preference_memory_strategy = {
      name        = "answer_preferences"
      description = "How each user has asked the assistant to answer."
      namespaces  = ["/preferences/{actorId}"]
    }
  }]

  tags = local.assistant_tags
}

resource "awscc_bedrockagentcore_runtime" "assistant" {
  for_each = local.assistant_agents

  agent_runtime_name = each.value.runtime_name
  description        = "Sports predictor assistant (${each.key})."
  role_arn           = aws_iam_role.assistant_agent[each.key].arn

  # The role must be able to pull the image before the runtime is created.
  depends_on = [time_sleep.assistant_agent_iam_propagation]

  agent_runtime_artifact = {
    container_configuration = {
      container_uri = "${var.ecr_repo_url}:${local.assistant_image_name}-latest"
    }
  }

  network_configuration = {
    network_mode = "PUBLIC"
  }

  protocol_configuration = "HTTP"

  # Only this pool's signed ID tokens from the app's two clients get in;
  # the admin runtime also requires the admins group.
  authorizer_configuration = {
    custom_jwt_authorizer = {
      discovery_url    = local.cognito_discovery_url
      allowed_audience = local.cognito_app_clients
      custom_claims = each.key == "admin" ? [{
        inbound_token_claim_name       = "cognito:groups"
        inbound_token_claim_value_type = "STRING_ARRAY"
        authorizing_claim_match_value = {
          claim_match_operator = "CONTAINS"
          claim_match_value = {
            match_value_string = aws_cognito_user_group.admins.name
          }
        }
      }] : null
    }
  }

  # The agent reads the caller's sub (and groups) from the verified token,
  # and checks CloudFront's origin header.
  request_header_configuration = {
    request_header_allowlist = ["Authorization", local.assistant_origin_header]
  }

  lifecycle_configuration = {
    idle_runtime_session_timeout = 300
    max_lifetime                 = 3600
  }

  environment_variables = merge(local.assistant_settings, {
    # Spans go to this runtime's own log group, where AgentCore Evaluations
    # reads them (agentcore-evaluations.tf).
    UNIFIED_TRACES_DESTINATION_ENABLED = "true"
    ASSISTANT_PROFILE                  = each.key
    ASSISTANT_DAILY_LIMIT              = local.assistant_daily_limits[each.key]
    ASSISTANT_ORIGIN_SECRET_SHA256     = sha256(random_password.assistant_origin_secret.result)
    ASSISTANT_REQUIRE_ORIGIN           = tostring(var.assistant_require_origin)
    ASSISTANT_TABLE_NAME               = aws_dynamodb_table.assistant.name
    SPORT_REGISTRY_TABLE_NAME          = aws_dynamodb_table.sport_registry.name
    MEMORY_ID                          = awscc_bedrockagentcore_memory.assistant[each.key].memory_id
    # Both agents read and forget a user's preferences in every agent's memory.
    PREFERENCE_MEMORY_IDS      = join(",", [for k in sort(keys(local.assistant_agents)) : awscc_bedrockagentcore_memory.assistant[k].memory_id])
    GUARDRAIL_ID               = each.value.guardrail.guardrail_arn
    GUARDRAIL_VERSION          = each.value.guardrail.version
    GUARDRAIL_GROUNDING        = tostring(each.value.grounding)
    PUBLIC_TOOLS_FUNCTION_NAME = aws_lambda_function.assistant_public_tools.function_name
    ADMIN_TOOLS_FUNCTION_NAME  = each.key == "admin" ? aws_lambda_function.assistant_admin_tools.function_name : ""
  })

  tags = local.assistant_tags

  lifecycle {
    # agentcore_runtime_deploy.yml points each runtime at the versioned image.
    ignore_changes = [agent_runtime_artifact]
  }
}

# The runtimes' own log groups (stdout, spans, and the per-turn transcript
# lines from Source/library/assistant/turn_log.py). AgentCore creates each
# one with its runtime, so they're referenced by name here, not managed;
# agentcore_runtime_deploy.yml sets their 14-day retention after each
# runtime update.
locals {
  # Runtime ids start with the runtime name, so this prefix finds both groups
  # without referring to the runtimes (whose settings name the tool Lambdas).
  assistant_runtime_log_prefix = "/aws/bedrock-agentcore/runtimes/${replace(var.project, "-", "_")}_assistant_"
  assistant_runtime_log_groups = {
    for agent in keys(local.assistant_agents) :
    agent => "/aws/bedrock-agentcore/runtimes/${awscc_bedrockagentcore_runtime.assistant[agent].agent_runtime_id}-DEFAULT"
  }
}

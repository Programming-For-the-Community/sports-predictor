# Assumed by a person to run Source/agents/assistant/run_eval.py, so the
# eval's model spend carries this role's iamPrincipal/Project tag rather than
# the person's own identity.

data "aws_iam_policy_document" "assistant_eval_runner_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${var.account_id}:root"]
    }
    # IAM users only: not CI, Lambda or runtime roles.
    condition {
      test     = "ArnLike"
      variable = "aws:PrincipalArn"
      values   = ["arn:aws:iam::${var.account_id}:user/*"]
    }
  }
}

resource "aws_iam_role" "assistant_eval_runner" {
  name                 = "${var.project}-assistant-eval-runner"
  assume_role_policy   = data.aws_iam_policy_document.assistant_eval_runner_assume.json
  max_session_duration = 3600

  tags = local.assistant_tags
}

data "aws_iam_policy_document" "assistant_eval_runner" {
  statement {
    sid       = "ReadRuntimeSettings"
    actions   = ["bedrock-agentcore:GetAgentRuntime"]
    resources = [for runtime in awscc_bedrockagentcore_runtime.assistant : runtime.agent_runtime_arn]
  }

  # --model tries models other than the deployed one, from the creators
  # var.assistant_model allows.
  statement {
    sid     = "InvokeModels"
    actions = ["bedrock:InvokeModel"]
    resources = flatten([
      for creator in ["anthropic", "openai", "nvidia", "meta", "amazon", "google"] : concat(
        [for r in local.assistant_model_regions : "arn:aws:bedrock:${r}::foundation-model/${creator}.*"],
        ["arn:aws:bedrock:${var.region}:${var.account_id}:inference-profile/us.${creator}.*"],
      )
    ])
  }

  statement {
    sid       = "Guardrails"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [for agent in local.assistant_agents : agent.guardrail.guardrail_arn]
  }

  statement {
    sid = "Memory"
    actions = [
      "bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListEvents",
      "bedrock-agentcore:ListMemoryRecords", "bedrock-agentcore:BatchDeleteMemoryRecords",
    ]
    resources = [for memory in awscc_bedrockagentcore_memory.assistant : memory.memory_arn]
  }

  # Only the rows under run_eval.py's own caller id (EVAL_SUB), never a user's
  # and never the usage counters.
  statement {
    sid       = "EvalRows"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.assistant.arn]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["assistant-eval-runner"]
    }
  }

  statement {
    sid       = "ReadSports"
    actions   = ["dynamodb:Scan"]
    resources = [aws_dynamodb_table.sport_registry.arn]
  }

  statement {
    sid     = "InvokeTools"
    actions = ["lambda:InvokeFunction"]
    resources = [
      aws_lambda_function.assistant_public_tools.arn,
      aws_lambda_function.assistant_admin_tools.arn,
    ]
  }
}

resource "aws_iam_role_policy" "assistant_eval_runner" {
  name   = "${var.project}-assistant-eval-runner"
  role   = aws_iam_role.assistant_eval_runner.id
  policy = data.aws_iam_policy_document.assistant_eval_runner.json
}

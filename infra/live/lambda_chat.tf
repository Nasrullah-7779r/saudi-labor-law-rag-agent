# Chat API Lambda: container image running FastAPI behind Lambda Web Adapter
# (https://github.com/awslabs/aws-lambda-web-adapter) in response-stream mode.

data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "chat_lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "chat_lambda" {
  name               = "${local.name}-chat-lambda"
  assume_role_policy = data.aws_iam_policy_document.chat_lambda_trust.json
}

resource "aws_cloudwatch_log_group" "chat_lambda" {
  name              = "/aws/lambda/${local.name}-chat"
  retention_in_days = 14
}

# Active chat model id, switched at runtime with `aws ssm put-parameter --overwrite`
# (see README). Terraform only seeds it.
resource "aws_ssm_parameter" "chat_model_id" {
  name        = "/${local.name}/chat-model-id"
  description = "Active Bedrock chat model id (on-demand model id or inference profile id)."
  type        = "String"
  value       = var.chat_model_id

  lifecycle {
    ignore_changes = [value]
  }
}

data "aws_iam_policy_document" "chat_lambda" {
  statement {
    actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [
      "${aws_cloudwatch_log_group.chat_lambda.arn}:*", # chat Lambda log streams
    ]
  }

  # Converse/ConverseStream are authorised as InvokeModel/InvokeModelWithResponseStream.
  statement {
    actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [
      # Any chat model, switched at runtime via the chat-model-id parameter. foundation-model/*
      # in every Region also covers cross-Region profiles' destination models and the Cohere embeddings.
      "arn:aws:bedrock:*::foundation-model/*",
      "arn:aws:bedrock:${var.aws_region}:${data.aws_caller_identity.current.account_id}:inference-profile/*", # cross-Region inference profiles
    ]
  }

  statement {
    actions = ["ssm:GetParameter"]
    resources = [
      aws_ssm_parameter.chat_model_id.arn, # active chat model id
    ]
  }

  statement {
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      aws_secretsmanager_secret.pinecone_api_key.arn,  # Pinecone API key
      aws_secretsmanager_secret.langsmith_api_key.arn, # LangSmith API key (tracing)
    ]
  }

  statement {
    actions = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [
      aws_dynamodb_table.usage.arn, # usage-guard counters
    ]
  }

  # Actions DynamoDBSaver needs (langgraph-checkpoint-aws README, IAM permissions).
  statement {
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:BatchGetItem",
      "dynamodb:BatchWriteItem",
    ]
    resources = [
      aws_dynamodb_table.checkpoints.arn, # conversation checkpoints
    ]
  }
}

resource "aws_iam_role_policy" "chat_lambda" {
  name   = "chat-lambda"
  role   = aws_iam_role.chat_lambda.id
  policy = data.aws_iam_policy_document.chat_lambda.json
}

resource "aws_lambda_function" "chat" {
  function_name = "${local.name}-chat"
  role          = aws_iam_role.chat_lambda.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.backend.repository_url}:${var.backend_image_tag}"
  architectures = ["x86_64"]
  memory_size   = 1024
  timeout       = 120

  environment {
    variables = {
      AWS_LWA_INVOKE_MODE          = "response_stream"
      AWS_LWA_PORT                 = "8080"
      AWS_LWA_READINESS_CHECK_PATH = "/health"
      FRONTEND_ORIGIN              = "https://${var.frontend_domain}"
      CHAT_MODEL_ID                = var.chat_model_id
      CHAT_MODEL_PARAMETER_NAME    = aws_ssm_parameter.chat_model_id.name
      CHAT_MODEL_PROVIDER          = "bedrock_converse"
      CHAT_MAX_OUTPUT_TOKENS       = tostring(var.chat_max_output_tokens)
      PINECONE_INDEX_NAME          = var.pinecone_index_name
      PINECONE_API_KEY_SECRET_ID   = aws_secretsmanager_secret.pinecone_api_key.name
      USAGE_TABLE_NAME             = aws_dynamodb_table.usage.name
      IP_DAILY_QUESTION_QUOTA      = tostring(var.ip_daily_question_quota)
      GLOBAL_DAILY_TOKEN_BUDGET    = tostring(var.global_daily_token_budget)
      CHECKPOINT_TABLE_NAME        = aws_dynamodb_table.checkpoints.name
      POWERTOOLS_SERVICE_NAME      = local.chat_metrics_service
      LANGSMITH_TRACING            = "true"
      LANGSMITH_PROJECT            = local.name
      LANGSMITH_API_KEY_SECRET_ID  = aws_secretsmanager_secret.langsmith_api_key.name
      # Run callbacks within the turn; the app flushes the traces before the stream closes.
      LANGCHAIN_CALLBACKS_BACKGROUND = "false"
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.chat_lambda.name
  }

  lifecycle {
    # Code is rolled out by the deploy workflow (update-function-code), not Terraform.
    ignore_changes = [image_uri]
  }

  depends_on = [aws_iam_role_policy.chat_lambda]
}

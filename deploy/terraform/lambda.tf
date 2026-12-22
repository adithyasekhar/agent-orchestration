# ---- The API: one container-image Lambda function (FastAPI behind the Lambda Web Adapter) ---------------------
# A function URL rather than API Gateway: a chat turn makes several model calls and can run past API Gateway's
# default 29 s integration timeout. The URL is public (authorization_type = NONE) and the app checks a Cognito
# access token on every route but /healthz.

resource "aws_cloudwatch_log_group" "app" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "app" {
  name_prefix        = "${local.name}-"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "app" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.app.arn}:*"]
  }

  statement {
    sid = "AppData" # TransactWriteItems is authorized as the PutItem / UpdateItem inside it
    actions = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query",
    "dynamodb:Scan", "dynamodb:ConditionCheckItem"]
    resources = [aws_dynamodb_table.app.arn, "${aws_dynamodb_table.app.arn}/index/gsi1"]
  }

  statement {
    sid = "Checkpoints"
    actions = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:BatchGetItem",
    "dynamodb:BatchWriteItem"]
    resources = [aws_dynamodb_table.checkpoints.arn]
  }

  statement {
    sid       = "CheckpointOffload"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:PutObjectTagging", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.checkpoints.arn}/checkpoints/*"]
  }

  statement {
    sid       = "CheckpointLifecycleRead" # the checkpointer checks that its expiry rule exists (storage.tf adds it)
    actions   = ["s3:GetLifecycleConfiguration"]
    resources = [aws_s3_bucket.checkpoints.arn]
  }

  statement {
    sid       = "ServiceKeys"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.service_keys.arn]
  }

  statement {
    sid       = "ApprovalNotifications"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.approvals.arn]
  }
}

resource "aws_iam_role_policy" "app" {
  role   = aws_iam_role.app.id
  policy = data.aws_iam_policy_document.app.json
}

resource "aws_lambda_function" "app" {
  count                          = var.create_function ? 1 : 0
  function_name                  = local.name
  role                           = aws_iam_role.app.arn
  package_type                   = "Image"
  image_uri                      = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  architectures                  = ["x86_64"]
  memory_size                    = var.lambda_memory_mb
  timeout                        = var.lambda_timeout_s
  reserved_concurrent_executions = var.max_concurrency

  environment {
    variables = {
      AUTH_MODE            = "cognito"
      COGNITO_USER_POOL_ID = aws_cognito_user_pool.staff.id
      COGNITO_CLIENT_ID    = aws_cognito_user_pool_client.api.id
      APP_TABLE            = aws_dynamodb_table.app.name
      CHECKPOINT_TABLE     = aws_dynamodb_table.checkpoints.name
      CHECKPOINT_BUCKET    = aws_s3_bucket.checkpoints.bucket
      CHECKPOINT_TTL_S     = tostring(var.checkpoint_ttl_days * 86400)
      APPROVAL_TOPIC_ARN   = aws_sns_topic.approvals.arn
      HELPDESK_SECRET_ARN  = aws_secretsmanager_secret.service_keys.arn
      GATEWAY_URL          = var.gateway_url
      RAG_URL              = var.rag_url
      MODE                 = var.mode
      ROUTE                = var.route
      # Lambda Web Adapter: wait for the app's health check before taking traffic.
      AWS_LWA_PORT                 = "8100"
      AWS_LWA_READINESS_CHECK_PATH = "/healthz"
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.app.name
  }

  depends_on = [aws_iam_role_policy.app, aws_secretsmanager_secret_version.service_keys]
}

resource "aws_lambda_function_url" "app" {
  count              = var.create_function ? 1 : 0
  function_name      = aws_lambda_function.app[0].function_name
  authorization_type = "NONE"
  invoke_mode        = "BUFFERED"

  dynamic "cors" {
    for_each = length(var.cors_allowed_origins) > 0 ? [1] : []
    content {
      allow_origins = var.cors_allowed_origins
      allow_methods = ["GET", "POST"]
      allow_headers = ["authorization", "content-type"]
      max_age       = 3600
    }
  }
}

# A public function URL needs both permissions: InvokeFunctionUrl, and InvokeFunction limited to calls made
# through a function URL.
resource "aws_lambda_permission" "url_public" {
  count                  = var.create_function ? 1 : 0
  statement_id           = "FunctionUrlPublic"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.app[0].function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke" {
  count                    = var.create_function ? 1 : 0
  statement_id             = "FunctionUrlInvoke"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.app[0].function_name
  principal                = "*"
  invoked_via_function_url = true
}

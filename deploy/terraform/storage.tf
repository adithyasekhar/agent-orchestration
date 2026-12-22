# ---- Container registry ----------------------------------------------------------------------------------------
resource "aws_ecr_repository" "app" {
  name                 = local.name
  image_tag_mutability = "IMMUTABLE" # deploy.ps1 tags images with the git SHA
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 10 most recent images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

# ---- Application data: employees, bookings, tickets, memories, runs (orchestrator/dynamo_store.py) ------------
resource "aws_dynamodb_table" "app" {
  name                        = "${local.name}-app"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = var.deletion_protection

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
  attribute {
    name = "gsi1pk"
    type = "S"
  }
  attribute {
    name = "gsi1sk"
    type = "S"
  }

  # Sparse index: managers' approval queues (approver#<id>) and their teams (reports#<id>).
  global_secondary_index {
    name            = "gsi1"
    hash_key        = "gsi1pk"
    range_key       = "gsi1sk"
    projection_type = "ALL"
  }

  point_in_time_recovery {
    enabled = true # leave balances are the record of truth: keep 35 days of restore points
  }
  server_side_encryption {
    enabled = true # AWS managed key
  }
}

# ---- LangGraph checkpoints (langgraph-checkpoint-aws DynamoDBSaver: PK/SK, ttl) --------------------------------
resource "aws_dynamodb_table" "checkpoints" {
  name         = "${local.name}-checkpoints"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
  server_side_encryption {
    enabled = true
  }
}

# Checkpoints over DynamoDB's 400 KB item limit are offloaded here (long conversations).
resource "aws_s3_bucket" "checkpoints" {
  bucket_prefix = "${local.name}-ckpt-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "checkpoints" {
  bucket                  = aws_s3_bucket.checkpoints.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "checkpoints" {
  bucket = aws_s3_bucket.checkpoints.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "checkpoints" {
  bucket = aws_s3_bucket.checkpoints.id
  # Same ID and filter the checkpointer looks for, so it finds the rule and never needs to write bucket config.
  rule {
    id     = "checkpoints-ttl-expiration-${var.checkpoint_ttl_days}d"
    status = "Enabled"
    filter {
      and {
        prefix = "checkpoints/"
        tags   = { "ttl-days" = tostring(var.checkpoint_ttl_days) }
      }
    }
    expiration {
      days = var.checkpoint_ttl_days
    }
  }
  rule {
    id     = "untagged-backstop"
    status = "Enabled"
    filter {
      prefix = "checkpoints/"
    }
    expiration {
      days = var.checkpoint_ttl_days + 7
    }
  }
}

data "aws_iam_policy_document" "checkpoints_tls" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.checkpoints.arn, "${aws_s3_bucket.checkpoints.arn}/*"]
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

resource "aws_s3_bucket_policy" "checkpoints" {
  bucket     = aws_s3_bucket.checkpoints.id
  policy     = data.aws_iam_policy_document.checkpoints_tls.json
  depends_on = [aws_s3_bucket_public_access_block.checkpoints]
}

# ---- Credentials for the gateway and the RAG service ({"GATEWAY_API_KEY": "...", "RAG_API_KEY": "..."}) -----
resource "aws_secretsmanager_secret" "service_keys" {
  name_prefix             = "${local.name}/service-keys-"
  description             = "API keys the help desk uses to call the LLM gateway and the RAG service."
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "service_keys" {
  secret_id     = aws_secretsmanager_secret.service_keys.id
  secret_string = jsonencode({})
  lifecycle {
    ignore_changes = [secret_string] # the real keys are put in by hand (see the README), never through Terraform
  }
}

# ---- Approval notifications ------------------------------------------------------------------------------------
resource "aws_sns_topic" "approvals" {
  name              = "${local.name}-approvals"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "approver_email" {
  for_each      = var.approver_emails
  topic_arn     = aws_sns_topic.approvals.arn
  protocol      = "email"
  endpoint      = each.value
  filter_policy = jsonencode({ approver_id = [each.key] }) # each manager gets only their own team's requests
}

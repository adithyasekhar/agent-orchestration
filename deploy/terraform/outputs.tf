output "function_url" {
  description = "The help desk API (null until create_function = true)."
  value       = var.create_function ? aws_lambda_function_url.app[0].function_url : null
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "user_pool_id" {
  value = aws_cognito_user_pool.staff.id
}

output "app_client_id" {
  value = aws_cognito_user_pool_client.api.id
}

output "app_table" {
  value = aws_dynamodb_table.app.name
}

output "service_keys_secret_arn" {
  description = "Put {\"GATEWAY_API_KEY\": \"...\", \"RAG_API_KEY\": \"...\"} here (see the README)."
  value       = aws_secretsmanager_secret.service_keys.arn
}

output "approvals_topic_arn" {
  value = aws_sns_topic.approvals.arn
}

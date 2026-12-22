variable "region" {
  description = "AWS region for every resource."
  type        = string
  default     = "us-east-2"
}

variable "aws_profile" {
  description = "AWS CLI profile to deploy with (null = the default credential chain)."
  type        = string
  default     = null
}

variable "project" {
  description = "Name prefix for every resource."
  type        = string
  default     = "helpdesk-agents"
}

variable "create_function" {
  description = "Create the Lambda function and its URL. Leave false on the first apply, push an image to the ECR repository, then apply again with true (scripts/deploy.ps1 does both steps)."
  type        = bool
  default     = false
}

variable "image_tag" {
  description = "Tag of the image in the ECR repository to run."
  type        = string
  default     = "latest"
}

variable "gateway_url" {
  description = "Base URL of the LLM gateway (github.com/adithyasekhar/llm-gateway), e.g. its Lambda function URL."
  type        = string
}

variable "rag_url" {
  description = "Base URL of the handbook RAG service (github.com/adithyasekhar/rag-hybrid-search). Empty = the policy agent's handbook tool reports it isn't configured."
  type        = string
  default     = ""
}

variable "mode" {
  description = "supervisor (planner + HR/IT/policy specialists) or single (one generalist agent)."
  type        = string
  default     = "supervisor"
  validation {
    condition     = contains(["supervisor", "single"], var.mode)
    error_message = "mode must be supervisor or single."
  }
}

variable "route" {
  description = "Gateway route the agents call."
  type        = string
  default     = "smart"
}

variable "lambda_memory_mb" {
  description = "Lambda memory. The service is I/O-bound (it waits on the gateway); 1024 MB mostly buys faster cold starts."
  type        = number
  default     = 1024
}

variable "lambda_timeout_s" {
  description = "Longest request, in seconds: one chat turn makes several model calls through the gateway."
  type        = number
  default     = 300
  validation {
    condition     = var.lambda_timeout_s >= 30 && var.lambda_timeout_s <= 900
    error_message = "lambda_timeout_s must be between 30 and 900."
  }
}

variable "max_concurrency" {
  description = "Reserved concurrency: a hard cap on simultaneous requests, which also caps model spend. -1 = no cap. New AWS accounts often have a total limit of 10, of which 10 must stay unreserved, so a cap only works after a quota increase."
  type        = number
  default     = -1
}

variable "checkpoint_ttl_days" {
  description = "How long conversation checkpoints (and requests left waiting for approval) are kept."
  type        = number
  default     = 30
}

variable "approver_emails" {
  description = "Employee id -> email address. Each gets an SNS email subscription filtered to their own team's approval requests (the recipient must confirm it from the email AWS sends)."
  type        = map(string)
  default     = {}
}

variable "allow_password_auth" {
  description = "Let the Cognito app client sign in with USER_PASSWORD_AUTH (scripts/sign_in.py uses it). The password goes to Cognito over TLS; SRP-only clients can set this to false."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Protect the user pool and the app table from deletion. Off by default so the demo can be destroyed."
  type        = bool
  default     = false
}

variable "cors_allowed_origins" {
  description = "Browser origins allowed to call the function URL. Empty = no CORS (server-to-server and CLI clients only)."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 14
}

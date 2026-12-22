# ---- Sign-in: an Amazon Cognito user pool. The username is the employee id (u-alex, u-jordan, ...). -----------
# The API checks each request's access token against this pool's signing keys and app client (orchestrator/auth.py),
# then looks the employee up in the app table: approval rights come from the manager recorded there, not from
# anything in the token, so a self-service sign-up could never make itself someone's approver. Sign-up is off anyway.
resource "aws_cognito_user_pool" "staff" {
  name                = "${local.name}-staff"
  user_pool_tier      = "LITE"
  deletion_protection = var.deletion_protection ? "ACTIVE" : "INACTIVE"
  mfa_configuration   = "OPTIONAL"

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  username_configuration {
    case_sensitive = false
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 3
  }

  software_token_mfa_configuration {
    enabled = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "admin_only"
      priority = 1
    }
  }
}

resource "aws_cognito_user_pool_client" "api" {
  name            = "${local.name}-api"
  user_pool_id    = aws_cognito_user_pool.staff.id
  generate_secret = false # a public client (CLI / browser); the API only accepts this client's access tokens

  explicit_auth_flows = concat(
    ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
    var.allow_password_auth ? ["ALLOW_USER_PASSWORD_AUTH"] : []
  )
  prevent_user_existence_errors = "ENABLED"
  enable_token_revocation       = true

  access_token_validity  = 60
  id_token_validity      = 60
  refresh_token_validity = 12
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "hours"
  }
}

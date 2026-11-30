# One pool for all app users. Self-signup is disabled -- every user is
# created by the admin (aws cognito-idp admin-create-user --username <name>
# --temporary-password <temp> ...). The admin shares the temporary password
# with the user out of band; the user sets their own permanent password on
# first login. Users can change their own password at any time via the
# ChangePassword API once they hold a valid access token.
#
# Username is the only identifier -- no email attribute. Password resets
# go through the admin:
#   aws cognito-idp admin-set-user-password --user-pool-id <id> \
#     --username <name> --password <new> --permanent
resource "aws_cognito_user_pool" "main" {
  name = "${var.project}-users"

  deletion_protection = var.allow_destroy ? "INACTIVE" : "ACTIVE"

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  username_configuration {
    case_sensitive = true
  }

  # Admin is the only recovery path -- no email attribute to send a reset
  # link to, and no self-service recovery flow.
  account_recovery_setting {
    recovery_mechanism {
      name     = "admin_only"
      priority = 1
    }
  }

  password_policy {
    minimum_length                   = 8
    require_lowercase                = false
    require_uppercase                = false
    require_numbers                  = false
    require_symbols                  = false
    temporary_password_validity_days = 7
  }

  mfa_configuration = "OFF"

  tags = merge(local.common_tags, {
    Sport     = "shared"
    Component = "serving"
  })
}

# Membership is the only thing that makes a user an admin: it unlocks the
# assistant's Infrastructure mode, and the admin agent rejects any ID token
# whose cognito:groups lacks it. Members are added by hand, like users:
#   aws cognito-idp admin-add-user-to-group --user-pool-id <id> \
#     --username <name> --group-name admins
resource "aws_cognito_user_group" "admins" {
  name         = "admins"
  user_pool_id = aws_cognito_user_pool.main.id
  description  = "Admins: may use the assistant's Infrastructure mode."
  precedence   = 0
}

# WIZ-23: values needed after apply: the URLs, and what to put in GitHub's repository variables.

output "api_url" {
  description = "Base URL of the messaging API."
  value       = "https://${local.api_fqdn}"
}

output "webhook_callback_url" {
  description = "Callback URL to enter in Meta's app dashboard (WhatsApp > Configuration)."
  value       = "https://${local.api_fqdn}/webhooks/whatsapp"
}

output "admin_url" {
  description = "URL of the admin interface."
  value       = "https://${local.admin_fqdn}"
}

output "anthropic_secret_name" {
  description = "Secrets Manager secret to fill with the Claude API key (WIZ-35)."
  value       = aws_secretsmanager_secret.anthropic_api_key.name
}

output "ollama_url_secret_name" {
  description = "Secrets Manager secret to fill with the external Ollama URL for knowledge embeddings (WIZ-62)."
  value       = aws_secretsmanager_secret.ollama_url.name
}

output "whatsapp_secret_name" {
  description = "Secrets Manager secret to fill with the WhatsApp credentials."
  value       = aws_secretsmanager_secret.whatsapp.name
}

output "media_bucket" {
  description = "S3 bucket for inbound WhatsApp media."
  value       = aws_s3_bucket.media.bucket
}

output "github_variables" {
  description = "Repository variables the deploy workflow reads (Settings > Secrets and variables > Actions > Variables)."
  value = {
    API_URL              = "https://${local.api_fqdn}"
    ADMIN_URL            = "https://${local.admin_fqdn}"
    AWS_REGION           = var.region
    AWS_DEPLOY_ROLE_ARN  = aws_iam_role.github_deploy.arn
    ECS_CLUSTER          = aws_ecs_cluster.main.name
    ECR_API_REPOSITORY   = aws_ecr_repository.app["api"].name
    ECR_ADMIN_REPOSITORY = aws_ecr_repository.app["admin"].name
    API_TASK_FAMILY      = aws_ecs_task_definition.api.family
    ADMIN_TASK_FAMILY    = aws_ecs_task_definition.admin.family
    API_SERVICE          = aws_ecs_service.api.name
    ADMIN_SERVICE        = aws_ecs_service.admin.name
  }
}

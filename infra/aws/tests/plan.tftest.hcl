# WIZ-23: plan the stack against mocked AWS providers, so CI can check it without credentials.
# Run with `terraform init -backend=false && terraform test` in infra/aws.

mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["eu-west-2a", "eu-west-2b", "eu-west-2c"]
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }

  mock_data "aws_route53_zone" {
    defaults = {
      zone_id = "Z0000000000000000000"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_resource "aws_iam_openid_connect_provider" {
    defaults = {
      arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      arn = "arn:aws:s3:::wizbot-production-media-123456789012"
    }
  }

  mock_resource "aws_ecr_repository" {
    defaults = {
      arn            = "arn:aws:ecr:eu-west-2:123456789012:repository/wizbot/app"
      repository_url = "123456789012.dkr.ecr.eu-west-2.amazonaws.com/wizbot/app"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/wizbot-production-role"
    }
  }

  mock_resource "aws_secretsmanager_secret" {
    defaults = {
      arn = "arn:aws:secretsmanager:eu-west-2:123456789012:secret:wizbot-production/secret-AbCdEf"
    }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn = "arn:aws:ecs:eu-west-2:123456789012:task-definition/wizbot-production-api:1"
    }
  }

  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:eu-west-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
      domain_validation_options = [
        for d in ["api.example.com", "admin.example.com"] : {
          domain_name           = d
          resource_record_name  = "_x.${d}."
          resource_record_type  = "CNAME"
          resource_record_value = "_y.acm-validations.aws."
        }
      ]
    }
  }

  mock_resource "aws_acm_certificate_validation" {
    defaults = {
      certificate_arn = "arn:aws:acm:eu-west-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
    }
  }

  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:eu-west-2:123456789012:wizbot-production-alarms"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:eu-west-2:123456789012:log-group:/ecs/wizbot-production/app"
    }
  }

  mock_resource "aws_lb" {
    defaults = {
      arn        = "arn:aws:elasticloadbalancing:eu-west-2:123456789012:loadbalancer/app/wizbot-production/0123456789abcdef"
      arn_suffix = "app/wizbot-production/0123456789abcdef"
    }
  }

  mock_resource "aws_lb_target_group" {
    defaults = {
      arn        = "arn:aws:elasticloadbalancing:eu-west-2:123456789012:targetgroup/wizbot-production/0123456789abcdef"
      arn_suffix = "targetgroup/wizbot-production/0123456789abcdef"
    }
  }

  mock_resource "aws_lb_listener" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:eu-west-2:123456789012:listener/app/wizbot-production/0123456789abcdef/0123456789abcdef"
    }
  }

  mock_resource "aws_service_discovery_private_dns_namespace" {
    defaults = {
      arn = "arn:aws:servicediscovery:eu-west-2:123456789012:namespace/ns-0123456789abcdef"
      id  = "ns-0123456789abcdef"
    }
  }

  mock_resource "aws_service_discovery_service" {
    defaults = {
      arn = "arn:aws:servicediscovery:eu-west-2:123456789012:service/srv-0123456789abcdef"
    }
  }

  mock_resource "aws_efs_file_system" {
    defaults = {
      arn = "arn:aws:elasticfilesystem:eu-west-2:123456789012:file-system/fs-0123456789abcdef"
      id  = "fs-0123456789abcdef"
    }
  }

  mock_resource "aws_efs_access_point" {
    defaults = {
      arn = "arn:aws:elasticfilesystem:eu-west-2:123456789012:access-point/fsap-0123456789abcdef"
      id  = "fsap-0123456789abcdef"
    }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = {
      arn = "arn:aws:ecs:eu-west-2:123456789012:cluster/wizbot-production"
    }
  }
}

mock_provider "random" {}

variables {
  domain_name = "example.com"
  alarm_email = "ops@example.com"
}

run "plan" {
  command = apply # mocked providers: nothing is created in AWS

  assert {
    condition     = output.webhook_callback_url == "https://api.example.com/webhooks/whatsapp"
    error_message = "The webhook callback should be https://api.<domain>/webhooks/whatsapp."
  }

  assert {
    condition     = aws_db_instance.main.publicly_accessible == false && aws_db_instance.main.storage_encrypted
    error_message = "The database must be private and encrypted."
  }

  assert {
    condition     = length(aws_subnet.private) == 2 && aws_db_subnet_group.main.subnet_ids == toset(aws_subnet.private[*].id)
    error_message = "The database should sit in the two private subnets."
  }

  assert {
    condition     = aws_lb_listener.https.protocol == "HTTPS" && aws_lb_listener.http.default_action[0].type == "redirect"
    error_message = "HTTPS must be served and HTTP redirected."
  }

  assert {
    condition     = local.api_environment.RUN_MIGRATIONS == "false"
    error_message = "Migrations run from the deploy workflow, not on API start-up."
  }

  assert {
    condition     = contains(keys(local.api_secrets), "WHATSAPP_APP_SECRET") && contains(keys(local.api_secrets), "DATABASE_URL")
    error_message = "The API must get its credentials from Secrets Manager."
  }

  assert {
    condition     = local.admin_environment.OLLAMA_BASE_URL == "http://ollama.wizbot-production.internal:11434"
    error_message = "The admin must reach Ollama at its private DNS name (WIZ-32)."
  }

  assert {
    condition     = local.admin_environment.MODEL_EMBEDDING_KNOWLEDGE == "ollama:nomic-embed-text:latest" && local.admin_environment.MODEL_LLM_CHAT_REPLY == "anthropic:claude-haiku-5-5"
    error_message = "The admin must get the model per task (WIZ-32)."
  }

  assert {
    condition     = local.admin_environment.MODEL_LLM_ANSWER == "anthropic:claude-haiku-5-5" && local.admin_environment.ANTHROPIC_TIMEOUT_SECONDS == "20"
    error_message = "The admin's answer task must use Claude with a timeout below ANSWER_TIMEOUT_SECONDS (WIZ-35)."
  }

  assert {
    condition     = local.admin_environment.ANTHROPIC_MAX_TOKENS == "2048" && local.admin_environment.ANTHROPIC_CHAT_REPLY_EFFORT == "low"
    error_message = "The admin must get Claude's reply cap and the WhatsApp reply effort."
  }

  assert {
    condition     = local.admin_environment.CHAT_HISTORY_MESSAGES == "10" && local.admin_environment.CHAT_HISTORY_TOKENS == "1000" && local.admin_environment.CHAT_HISTORY_MAX_AGE_HOURS == "24" && local.admin_environment.CHAT_HISTORY_RETRIEVAL_TURNS == "1" && local.api_environment.CHAT_HISTORY_MESSAGES == "10" && local.api_environment.CHAT_HISTORY_MAX_AGE_HOURS == "24"
    error_message = "The admin and API must get the chat history settings with their defaults (WIZ-36)."
  }

  assert {
    condition     = local.admin_environment.CUSTOMER_STAGES_ENABLED == "true" && local.api_environment.CUSTOMER_STAGES_ENABLED == "true" && local.api_environment.CUSTOMER_STAGE_AUTO_ADVANCE == "true" && local.api_environment.CUSTOMER_STAGE_TIMEZONE == "Europe/London" && local.api_environment.CUSTOMER_STAGE_CHECK_INTERVAL_SECONDS == "3600"
    error_message = "The admin and API must get the customer stage settings with their defaults (WIZ-39)."
  }

  assert {
    condition     = alltrue([for env in [local.admin_environment, local.api_environment] : env.CUSTOMER_SUMMARY_ENABLED == "true" && env.CUSTOMER_SUMMARY_MIN_INTERVAL_SECONDS == "120" && env.CUSTOMER_SUMMARY_TOKENS == "300" && env.CUSTOMER_SUMMARY_TIMEOUT_SECONDS == "30" && env.CUSTOMER_SUMMARY_RETENTION_DAYS == "90" && env.CHAT_HISTORY_MESSAGES_WITH_SUMMARY == "4"])
    error_message = "The admin and API must get the customer summary settings with their defaults (WIZ-38)."
  }

  assert {
    condition     = local.admin_environment.LLM_CALL_LOG_ENABLED == "true" && local.admin_environment.LLM_CALL_LOG_STORE_TEXT == "true" && local.admin_environment.LLM_CALL_LOG_RETENTION_DAYS == "14" && local.admin_environment.LLM_CALL_LOG_PURGE_INTERVAL_SECONDS == "3600" && local.admin_environment.LLM_CALL_LOG_MAX_CHARS == "200000" && local.admin_environment.LLM_LOG_ADMIN_EMAILS == "" && local.admin_environment.LLM_LOG_ALL_BUSINESSES_EMAILS == "" && local.admin_environment.LLM_PRICES == "anthropic:claude-haiku-5-5=0.10/0.50" && local.api_environment.LLM_CALL_LOG_RETENTION_DAYS == "14"
    error_message = "The admin must get the LLM call log settings with their defaults, and the API its retention for /privacy (WIZ-41)."
  }

  assert {
    condition     = local.api_environment.AUTO_REPLY_ENABLED == "false" && local.api_environment.AUTO_REPLY_DEBOUNCE_SECONDS == "5" && local.api_environment.AUTO_REPLY_MAX_ATTEMPTS == "3" && local.api_environment.ADMIN_BASE_URL == "https://admin.example.com"
    error_message = "Auto-replies (WIZ-40) ship switched off, and the API reaches the admin over its HTTPS host."
  }

  assert {
    condition     = local.admin_environment.AUTO_REPLY_HANDOFF_ENABLED == "true" && local.admin_environment.MODEL_LLM_HANDOFF_CHECK == "anthropic:claude-haiku-5-5" && local.api_environment.AUTO_REPLY_HANDOFF_TEXT == "One of our team members will get back to you shortly." && !contains(keys(local.api_environment), "AUTO_REPLY_HANDOFF_ENABLED")
    error_message = "The handoff check (WIZ-77) runs in the admin on Claude, and the API sends the handoff text."
  }

  assert {
    condition     = local.api_secrets.ADMIN_INTERNAL_KEY == aws_secretsmanager_secret.admin_internal_key.arn && local.admin_secrets.ADMIN_INTERNAL_KEYS == aws_secretsmanager_secret.admin_internal_key.arn && !contains(keys(local.api_environment), "ADMIN_INTERNAL_KEY")
    error_message = "The internal key is a secret shared by the API (ADMIN_INTERNAL_KEY) and the admin (ADMIN_INTERNAL_KEYS)."
  }

  assert {
    condition     = local.admin_secrets.ANTHROPIC_API_KEY == aws_secretsmanager_secret.anthropic_api_key.arn && local.api_secrets.ANTHROPIC_API_KEY == aws_secretsmanager_secret.anthropic_api_key.arn
    error_message = "The admin and API must read ANTHROPIC_API_KEY from Secrets Manager, never from plain environment (WIZ-35)."
  }

  assert {
    condition     = !contains(keys(local.admin_environment), "ANTHROPIC_API_KEY") && contains(data.aws_iam_policy_document.execution_secrets.statement[0].resources, aws_secretsmanager_secret.anthropic_api_key.arn)
    error_message = "The execution role must be able to read the Anthropic secret, and the key must not be in the plain environment (WIZ-35)."
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.ollama_from_tasks.referenced_security_group_id == aws_security_group.tasks.id && aws_ecs_service.ollama.network_configuration[0].assign_public_ip == false
    error_message = "Ollama must be private and reachable only from the app tasks."
  }

  assert {
    condition     = aws_ecs_task_definition.ollama.memory >= 8192 && aws_efs_file_system.ollama.encrypted
    error_message = "Ollama needs at least 8 GB for a 4B model on CPU, and an encrypted model store."
  }

  assert {
    condition = alltrue([
      for interval in [
        aws_lb_target_group.api.health_check[0].interval,
        aws_lb_target_group.admin.health_check[0].interval,
        jsondecode(aws_ecs_task_definition.api.container_definitions)[0].healthCheck.interval,
        jsondecode(aws_ecs_task_definition.admin.container_definitions)[0].healthCheck.interval,
        jsondecode(aws_ecs_task_definition.ollama.container_definitions)[0].healthCheck.interval,
      ] : interval == 60
    ])
    error_message = "The load balancer and container health checks run once a minute (WIZ-46)."
  }

  assert {
    condition     = alltrue([for tg in [aws_lb_target_group.api, aws_lb_target_group.admin] : tg.health_check[0].timeout == 5 && tg.health_check[0].healthy_threshold == 2 && tg.health_check[0].unhealthy_threshold == 3]) && alltrue([for td in [aws_ecs_task_definition.api, aws_ecs_task_definition.admin] : jsondecode(td.container_definitions)[0].healthCheck.timeout == 5 && jsondecode(td.container_definitions)[0].healthCheck.retries == 3 && jsondecode(td.container_definitions)[0].healthCheck.startPeriod == 20]) && jsondecode(aws_ecs_task_definition.ollama.container_definitions)[0].healthCheck.timeout == 10 && jsondecode(aws_ecs_task_definition.ollama.container_definitions)[0].healthCheck.retries == 10 && jsondecode(aws_ecs_task_definition.ollama.container_definitions)[0].healthCheck.startPeriod == 300
    error_message = "Only the health check intervals changed in WIZ-46: timeouts, thresholds, retries and start periods stay as they were."
  }
  assert {
    condition     = !contains(keys(local.api_secrets), "AVAILABILITY_SOURCES") && !contains(keys(local.api_environment), "AVAILABILITY_SOURCES") && local.api_environment.AVAILABILITY_PROPERTIES == "" && !contains(keys(local.admin_environment), "AVAILABILITY_PROPERTIES") && local.api_environment.AVAILABILITY_ENABLED == "false" && local.api_environment.AVAILABILITY_POLL_SECONDS == "900" && local.api_environment.AVAILABILITY_STALE_MINUTES == "45" && !contains(keys(local.admin_environment), "AVAILABILITY_POLL_SECONDS") && local.admin_environment.AVAILABILITY_ENABLED == "false" && local.admin_environment.MODEL_LLM_EXTRACT == "anthropic:claude-haiku-5-5"
    error_message = "WIZ-49: the MeruSync properties reach the API as a plain variable (no availability secret any more), and availability starts off."
  }
  assert {
    condition     = local.admin_environment.AVAILABILITY_MAX_MONTHS_AHEAD == "3" && !contains(keys(local.api_environment), "AVAILABILITY_MAX_MONTHS_AHEAD")
    error_message = "WIZ-79: the admin hands dates three months or more ahead to the team."
  }
}

# WIZ-23: ECS Fargate cluster running the API and the admin app in the private subnets.
#
# Fargate rather than App Runner: the webhook answers Meta straight away and stores the message in
# a FastAPI background task afterwards, which needs CPU between requests.
#
# Terraform owns the task definitions' shape (CPU, memory, environment, secrets). The deploy
# workflow registers a new revision with a new image tag and rolls it out, so the services ignore
# task_definition changes here. After changing a task definition in Terraform, run the deploy
# workflow (or `aws ecs update-service --force-new-deployment` with the new revision) to roll it out.
#
# Migrations don't run on API start-up (RUN_MIGRATIONS=false), so two API tasks never race on
# them. The deploy workflow runs `alembic upgrade head` as a one-off task before each rollout.

resource "aws_ecs_cluster" "main" {
  name = local.name

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name       = aws_ecs_cluster.main.name
  capacity_providers = ["FARGATE"]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

resource "aws_cloudwatch_log_group" "app" {
  for_each          = local.images
  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

locals {
  # Chat history in answers (WIZ-36), the same for the admin and the API (WIZ-12 replies).
  chat_history_environment = {
    CHAT_HISTORY_MESSAGES        = tostring(var.chat_history_messages)
    CHAT_HISTORY_TOKENS          = tostring(var.chat_history_tokens)
    CHAT_HISTORY_MAX_AGE_HOURS   = tostring(var.chat_history_max_age_hours)
    CHAT_HISTORY_RETRIEVAL_TURNS = tostring(var.chat_history_retrieval_turns)
  }

  # Customer stages (WIZ-39): the admin reads CUSTOMER_STAGES_ENABLED; the API also runs the
  # date job that moves booked guests on.
  customer_stage_environment = {
    CUSTOMER_STAGES_ENABLED               = tostring(var.customer_stages_enabled)
    CUSTOMER_STAGE_AUTO_ADVANCE           = tostring(var.customer_stage_auto_advance)
    CUSTOMER_STAGE_TIMEZONE               = var.customer_stage_timezone
    CUSTOMER_STAGE_CHECK_INTERVAL_SECONDS = tostring(var.customer_stage_check_interval_seconds)
  }

  # Customer summaries (WIZ-38): the admin generates, shows and uses them now; the API keeps
  # them, deletes them after the retention, and will refresh them after replies (WIZ-12).
  customer_summary_environment = {
    CUSTOMER_SUMMARY_ENABLED              = tostring(var.customer_summary_enabled)
    CUSTOMER_SUMMARY_MIN_INTERVAL_SECONDS = tostring(var.customer_summary_min_interval_seconds)
    CUSTOMER_SUMMARY_TOKENS               = tostring(var.customer_summary_tokens)
    CUSTOMER_SUMMARY_TIMEOUT_SECONDS      = tostring(var.customer_summary_timeout_seconds)
    CUSTOMER_SUMMARY_RETENTION_DAYS       = tostring(var.customer_summary_retention_days)
    CHAT_HISTORY_MESSAGES_WITH_SUMMARY    = tostring(var.chat_history_messages_with_summary)
  }

  # Auto-replies (WIZ-40): the API's worker builds the context and asks the admin for the
  # reply through the admin's own HTTPS host (/internal/ routes need ADMIN_INTERNAL_KEY).
  # AUTO_REPLY_ENABLED stays false until WIZ-12 can send; each business also has its own
  # switch on the Chats page, off by default.
  auto_reply_environment = {
    AUTO_REPLY_ENABLED                       = tostring(var.auto_reply_enabled)
    AUTO_REPLY_DEBOUNCE_SECONDS              = tostring(var.auto_reply_debounce_seconds)
    AUTO_REPLY_MAX_AGE_SECONDS               = tostring(var.auto_reply_max_age_seconds)
    AUTO_REPLY_MAX_ATTEMPTS                  = tostring(var.auto_reply_max_attempts)
    AUTO_REPLY_MAX_PER_CONVERSATION_PER_HOUR = tostring(var.auto_reply_max_per_conversation_per_hour)
    AUTO_REPLY_FALLBACK_TEXT                 = var.auto_reply_fallback_text
    AUTO_REPLY_FALLBACK_COOLDOWN_MINUTES     = tostring(var.auto_reply_fallback_cooldown_minutes)
    AUTO_REPLY_POLL_INTERVAL_SECONDS         = tostring(var.auto_reply_poll_interval_seconds)
    ADMIN_BASE_URL                           = "https://${local.admin_fqdn}"
  }

  # Room availability and rates from MeruSync's Book Now endpoint (WIZ-49, replacing WIZ-47's
  # calendar feeds). Both apps need the switch, the API the properties (plain JSON: MeruSync's
  # supplier id is public), the admin the property's timezone.
  availability_environment = {
    AVAILABILITY_ENABLED = tostring(var.availability_enabled)
  }

  # LLM call log (WIZ-41): the admin records every chat model call (full prompt and reply)
  # and purges it after the retention; the API only needs the retention for its /privacy page.
  llm_call_log_environment = {
    LLM_CALL_LOG_ENABLED                = tostring(var.llm_call_log_enabled)
    LLM_CALL_LOG_STORE_TEXT             = tostring(var.llm_call_log_store_text)
    LLM_CALL_LOG_RETENTION_DAYS         = tostring(var.llm_call_log_retention_days)
    LLM_CALL_LOG_PURGE_INTERVAL_SECONDS = tostring(var.llm_call_log_purge_interval_seconds)
    LLM_CALL_LOG_MAX_CHARS              = tostring(var.llm_call_log_max_chars)
    LLM_LOG_ADMIN_EMAILS                = join(",", var.llm_log_admin_emails)
    LLM_LOG_ALL_BUSINESSES_EMAILS       = join(",", var.llm_log_all_businesses_emails)
    LLM_PRICES                          = var.llm_prices
  }

  api_environment = merge({
    APP_ENV        = var.environment
    LOG_LEVEL      = var.log_level
    API_HOST       = "0.0.0.0"
    API_PORT       = "8000"
    RUN_MIGRATIONS = "false"
    # Only the load balancer can reach the tasks, so trust its X-Forwarded-* headers.
    FORWARDED_ALLOW_IPS   = "*"
    WHATSAPP_API_VERSION  = var.whatsapp_api_version
    WHATSAPP_BUSINESS_ID  = var.whatsapp_business_id
    MEDIA_STORAGE_BACKEND = "s3"
    MEDIA_S3_BUCKET       = aws_s3_bucket.media.bucket
    MEDIA_S3_REGION       = var.region
  }, local.chat_history_environment, local.customer_stage_environment, local.customer_summary_environment, local.auto_reply_environment, local.availability_environment, { AVAILABILITY_PROPERTIES = var.availability_properties }, { LLM_CALL_LOG_RETENTION_DAYS = local.llm_call_log_environment.LLM_CALL_LOG_RETENTION_DAYS })

  api_secrets = merge(
    {
      DATABASE_URL     = aws_secretsmanager_secret.database_url.arn
      API_SERVICE_KEYS = aws_secretsmanager_secret.api_service_key.arn
      MEDIA_URL_SECRET = aws_secretsmanager_secret.media_url_secret.arn
      # Auto-replies (WIZ-40): the key for the admin's /internal/ endpoints.
      ADMIN_INTERNAL_KEY = aws_secretsmanager_secret.admin_internal_key.arn
      # Claude (WIZ-35), for reply generation (WIZ-12).
      ANTHROPIC_API_KEY = aws_secretsmanager_secret.anthropic_api_key.arn
    },
    { for key, env in local.whatsapp_secret_keys : env => "${aws_secretsmanager_secret.whatsapp.arn}:${key}::" },
  )

  # The model registry config the admin gets (MODEL_<KIND>_<TASK>, see apps/admin/README.md).
  # WIZ-62: no Ollama service. Embeddings use an external Ollama (URL in the ollama_url secret),
  # LLM tasks use Claude.
  model_environment = {
    OLLAMA_TIMEOUT_SECONDS    = tostring(var.ollama_timeout_seconds)
    MODEL_EMBEDDING_KNOWLEDGE = var.knowledge_embedding_model
    MODEL_LLM_CHAT_REPLY      = var.chat_reply_model
    MODEL_LLM_ANSWER          = var.answer_model
    # Reading stay dates for availability checks (WIZ-47).
    MODEL_LLM_EXTRACT = var.extract_model
    # The customer summary (WIZ-38).
    MODEL_LLM_SUMMARISE = var.summarise_model
    # Claude's per-request timeout (WIZ-35), below the admin's 30s ANSWER_TIMEOUT_SECONDS.
    ANTHROPIC_TIMEOUT_SECONDS = tostring(var.anthropic_timeout_seconds)
    # Reply cap (thinking included) and WhatsApp reply effort.
    ANTHROPIC_MAX_TOKENS        = tostring(var.anthropic_max_tokens)
    ANTHROPIC_CHAT_REPLY_EFFORT = var.anthropic_chat_reply_effort
  }

  admin_environment = merge(
    {
      APP_ENV               = var.environment
      LOG_LEVEL             = var.log_level
      ADMIN_BASE_URL        = "https://${local.admin_fqdn}"
      SESSION_COOKIE_SECURE = "true"
      FORWARDED_ALLOW_IPS   = "*"
    },
    local.model_environment,
    local.chat_history_environment,
    { CUSTOMER_STAGES_ENABLED = local.customer_stage_environment.CUSTOMER_STAGES_ENABLED },
    local.customer_summary_environment,
    local.llm_call_log_environment,
    local.availability_environment,
    { AVAILABILITY_TIMEZONE = var.availability_timezone },
  )

  admin_secrets = {
    DATABASE_URL    = aws_secretsmanager_secret.database_url.arn
    SESSION_SECRET  = aws_secretsmanager_secret.session_secret.arn
    API_SERVICE_KEY = aws_secretsmanager_secret.api_service_key.arn
    # Auto-replies (WIZ-40): the key the API sends to /internal/.
    ADMIN_INTERNAL_KEYS = aws_secretsmanager_secret.admin_internal_key.arn
    # Claude (WIZ-35) for the anthropic model tasks.
    ANTHROPIC_API_KEY = aws_secretsmanager_secret.anthropic_api_key.arn
    # The external Ollama for knowledge embeddings (WIZ-62).
    OLLAMA_BASE_URL = aws_secretsmanager_secret.ollama_url.arn
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.api_cpu
  memory                   = var.api_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.api_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([{
    name         = "api"
    image        = "${aws_ecr_repository.app["api"].repository_url}:${var.image_tag}"
    essential    = true
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    environment  = [for k, v in local.api_environment : { name = k, value = v }]
    secrets      = [for k, v in local.api_secrets : { name = k, valueFrom = v }]
    healthCheck = {
      command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"]
      interval    = 60
      timeout     = 5
      retries     = 3
      startPeriod = 20
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app["api"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "api"
      }
    }
  }])
}

resource "aws_ecs_task_definition" "admin" {
  family                   = "${local.name}-admin"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.admin_cpu
  memory                   = var.admin_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.admin_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([{
    name         = "admin"
    image        = "${aws_ecr_repository.app["admin"].repository_url}:${var.image_tag}"
    essential    = true
    portMappings = [{ containerPort = 3000, protocol = "tcp" }]
    environment  = [for k, v in local.admin_environment : { name = k, value = v }]
    secrets      = [for k, v in local.admin_secrets : { name = k, valueFrom = v }]
    healthCheck = {
      command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:3000/health')"]
      interval    = 60
      timeout     = 5
      retries     = 3
      startPeriod = 20
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app["admin"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "admin"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.api.arn
  desired_count                     = var.api_desired_count
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  enable_execute_command            = true
  propagate_tags                    = "SERVICE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_lb_listener_rule.api]
}

resource "aws_ecs_service" "admin" {
  name                              = "admin"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.admin.arn
  desired_count                     = var.admin_desired_count
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  enable_execute_command            = true
  propagate_tags                    = "SERVICE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.admin.arn
    container_name   = "admin"
    container_port   = 3000
  }

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_lb_listener_rule.admin]
}

# `aws ecs execute-command` for a shell in a running task (for example to run psql or alembic).
data "aws_iam_policy_document" "ecs_exec" {
  statement {
    actions = [
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "ecs_exec" {
  for_each = {
    api   = aws_iam_role.api_task.id
    admin = aws_iam_role.admin_task.id
  }
  name   = "ecs-exec"
  role   = each.value
  policy = data.aws_iam_policy_document.ecs_exec.json
}

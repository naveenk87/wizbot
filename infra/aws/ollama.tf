# WIZ-32: Ollama, serving the embedding model and the LLM to the admin (and later the API).
#
# One ECS Fargate task in the private subnets, reachable only from the app tasks on port 11434
# at http://ollama.<namespace>:11434 (Cloud Map private DNS). Fargate has no GPUs, so the models
# run on CPU: the defaults (4 vCPU, 8 GB) fit nomic-embed-text and qwen3:4b-instruct, at about
# $170 a month in eu-west-2. Replies from a 4B model on CPU take seconds, not milliseconds.
#
# Models are stored on EFS, so they are downloaded once. On every start the container starts
# `ollama serve`, then pulls var.ollama_models (a quick no-op when they are already on EFS).
# The health check passes only once every model is present.
#
# The Ollama image comes from Docker Hub through the NAT gateway, so this service isn't touched
# by the deploy workflow; change var.ollama_image and apply to upgrade it.

locals {
  ollama_port = 11434
  ollama_url  = "http://ollama.${aws_service_discovery_private_dns_namespace.internal.name}:${local.ollama_port}"

  # Start the server, wait for it, pull the models, then keep serving.
  ollama_start = join(" ", [
    "ollama serve & pid=$!;",
    "until ollama list >/dev/null 2>&1; do sleep 1; done;",
    "for m in $OLLAMA_PULL_MODELS; do echo \"pulling $m\"; ollama pull \"$m\" || exit 1; done;",
    "wait $pid",
  ])

  # The model registry config the admin gets (MODEL_<KIND>_<TASK>, see apps/admin/README.md).
  model_environment = {
    OLLAMA_BASE_URL           = local.ollama_url
    OLLAMA_TIMEOUT_SECONDS    = tostring(var.ollama_timeout_seconds)
    MODEL_EMBEDDING_KNOWLEDGE = var.knowledge_embedding_model
    MODEL_LLM_CHAT_REPLY      = var.chat_reply_model
    MODEL_LLM_ANSWER          = var.answer_model
    # Reading stay dates for availability checks (WIZ-47).
    MODEL_LLM_EXTRACT = var.extract_model
    # Whether a WhatsApp customer needs a person (WIZ-77).
    MODEL_LLM_HANDOFF_CHECK = var.handoff_check_model
    # Claude's per-request timeout (WIZ-35), below the admin's 30s ANSWER_TIMEOUT_SECONDS.
    ANTHROPIC_TIMEOUT_SECONDS = tostring(var.anthropic_timeout_seconds)
    # Reply cap (thinking included) and WhatsApp reply effort.
    ANTHROPIC_MAX_TOKENS        = tostring(var.anthropic_max_tokens)
    ANTHROPIC_CHAT_REPLY_EFFORT = var.anthropic_chat_reply_effort
  }
}

# --- Private DNS: ollama.<name>.internal ---

resource "aws_service_discovery_private_dns_namespace" "internal" {
  name        = "${local.name}.internal"
  description = "Internal service names for ${local.name}"
  vpc         = aws_vpc.main.id
}

resource "aws_service_discovery_service" "ollama" {
  name = "ollama"

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.internal.id
    routing_policy = "MULTIVALUE"
    dns_records {
      type = "A"
      ttl  = 10
    }
  }

  health_check_custom_config {}
}

# --- Network: only the app tasks reach Ollama; only Ollama reaches its EFS ---

resource "aws_security_group" "ollama" {
  name        = "${local.name}-ollama"
  description = "Ollama (11434), reachable only from the API and admin tasks"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${local.name}-ollama" }
}

resource "aws_vpc_security_group_ingress_rule" "ollama_from_tasks" {
  security_group_id            = aws_security_group.ollama.id
  description                  = "Ollama API from the app tasks"
  referenced_security_group_id = aws_security_group.tasks.id
  ip_protocol                  = "tcp"
  from_port                    = local.ollama_port
  to_port                      = local.ollama_port
}

resource "aws_vpc_security_group_egress_rule" "ollama_all" {
  security_group_id = aws_security_group.ollama.id
  description       = "Outbound: model downloads (registry.ollama.ai), Docker Hub, EFS, CloudWatch"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_security_group" "ollama_efs" {
  name        = "${local.name}-ollama-efs"
  description = "NFS for the Ollama model store, from the Ollama task only"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${local.name}-ollama-efs" }
}

resource "aws_vpc_security_group_ingress_rule" "ollama_efs_from_ollama" {
  security_group_id            = aws_security_group.ollama_efs.id
  description                  = "NFS from the Ollama task"
  referenced_security_group_id = aws_security_group.ollama.id
  ip_protocol                  = "tcp"
  from_port                    = 2049
  to_port                      = 2049
}

# --- Model storage ---

resource "aws_efs_file_system" "ollama" {
  creation_token = "${local.name}-ollama"
  encrypted      = true
  tags           = { Name = "${local.name}-ollama-models" }

  lifecycle_policy {
    transition_to_ia = "AFTER_30_DAYS"
  }
}

resource "aws_efs_mount_target" "ollama" {
  count           = length(aws_subnet.private)
  file_system_id  = aws_efs_file_system.ollama.id
  subnet_id       = aws_subnet.private[count.index].id
  security_groups = [aws_security_group.ollama_efs.id]
}

# The image runs as root and keeps models in /root/.ollama.
resource "aws_efs_access_point" "ollama" {
  file_system_id = aws_efs_file_system.ollama.id

  posix_user {
    uid = 0
    gid = 0
  }

  root_directory {
    path = "/ollama"
    creation_info {
      owner_uid   = 0
      owner_gid   = 0
      permissions = "755"
    }
  }
}

# --- Task ---

resource "aws_iam_role" "ollama_task" {
  name               = "${local.name}-ollama-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "ollama_task" {
  statement {
    sid       = "ModelStore"
    actions   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    resources = [aws_efs_file_system.ollama.arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [aws_efs_access_point.ollama.arn]
    }
  }
}

resource "aws_iam_role_policy" "ollama_task" {
  name   = "model-store"
  role   = aws_iam_role.ollama_task.id
  policy = data.aws_iam_policy_document.ollama_task.json
}

resource "aws_cloudwatch_log_group" "ollama" {
  name              = "/ecs/${local.name}/ollama"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_task_definition" "ollama" {
  family                   = "${local.name}-ollama"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.ollama_cpu
  memory                   = var.ollama_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.ollama_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  volume {
    name = "models"
    efs_volume_configuration {
      file_system_id     = aws_efs_file_system.ollama.id
      transit_encryption = "ENABLED"
      authorization_config {
        access_point_id = aws_efs_access_point.ollama.id
        iam             = "ENABLED"
      }
    }
  }

  container_definitions = jsonencode([{
    name         = "ollama"
    image        = var.ollama_image
    essential    = true
    entryPoint   = ["/bin/sh", "-c"]
    command      = [local.ollama_start]
    portMappings = [{ containerPort = local.ollama_port, protocol = "tcp" }]
    environment = [
      { name = "OLLAMA_HOST", value = "0.0.0.0:${local.ollama_port}" },
      { name = "OLLAMA_KEEP_ALIVE", value = var.ollama_keep_alive },
      { name = "OLLAMA_PULL_MODELS", value = join(" ", var.ollama_models) },
    ]
    mountPoints = [{ sourceVolume = "models", containerPath = "/root/.ollama", readOnly = false }]
    healthCheck = {
      command     = ["CMD-SHELL", "for m in $OLLAMA_PULL_MODELS; do ollama show \"$m\" >/dev/null 2>&1 || exit 1; done"]
      interval    = 60
      timeout     = 10
      retries     = 10
      startPeriod = 300
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.ollama.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ollama"
      }
    }
  }])
}

resource "aws_ecs_service" "ollama" {
  name                   = "ollama"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.ollama.arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = false
  propagate_tags         = "SERVICE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.ollama.id]
    assign_public_ip = false
  }

  service_registries {
    registry_arn = aws_service_discovery_service.ollama.arn
  }

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  depends_on = [aws_efs_mount_target.ollama]
}

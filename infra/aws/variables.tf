# WIZ-23: inputs for the WizBot AWS stack. Defaults suit a small first production deploy.

variable "environment" {
  description = "Environment name, used in resource names and as APP_ENV."
  type        = string
  default     = "production"
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "eu-west-2"
}

variable "domain_name" {
  description = "Existing Route 53 public hosted zone, such as example.com."
  type        = string
}

variable "api_subdomain" {
  description = "Subdomain for the messaging API. Meta calls https://<this>.<domain>/webhooks/whatsapp."
  type        = string
  default     = "api"
}

variable "admin_subdomain" {
  description = "Subdomain for the admin interface."
  type        = string
  default     = "admin"
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
  default     = "10.40.0.0/16"
}

variable "github_repository" {
  description = "owner/name of the GitHub repository allowed to deploy through OIDC."
  type        = string
  default     = "naveenk87/wizbot"
}

variable "github_deploy_branch" {
  description = "Branch whose workflows may assume the deploy role."
  type        = string
  default     = "main"
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub OIDC identity provider. Set false if the account already has one."
  type        = bool
  default     = true
}

variable "alarm_email" {
  description = "Email address for CloudWatch alarm notifications. Empty skips the subscription."
  type        = string
  default     = ""
}

# --- Database ---

variable "db_instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_engine_version" {
  description = "Postgres major version, matching docker-compose.yml."
  type        = string
  default     = "16"
}

variable "db_allocated_storage" {
  description = "Initial storage in GB."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage" {
  description = "Storage autoscaling ceiling in GB."
  type        = number
  default     = 100
}

variable "db_multi_az" {
  description = "Run a standby in a second availability zone."
  type        = bool
  default     = false
}

variable "db_backup_retention_days" {
  description = "Days of automated backups to keep."
  type        = number
  default     = 7
}

variable "db_deletion_protection" {
  description = "Block deleting the database. Turn off only to tear the stack down on purpose."
  type        = bool
  default     = true
}

# --- Services ---

variable "image_tag" {
  description = "Image tag Terraform puts in the task definitions. The deploy workflow rolls out new tags itself."
  type        = string
  default     = "latest"
}

variable "api_cpu" {
  description = "Fargate CPU units for one API task."
  type        = number
  default     = 512
}

variable "api_memory" {
  description = "Fargate memory (MiB) for one API task."
  type        = number
  default     = 1024
}

variable "api_desired_count" {
  description = "Number of API tasks."
  type        = number
  default     = 1
}

variable "admin_cpu" {
  description = "Fargate CPU units for the admin task."
  type        = number
  default     = 256
}

variable "admin_memory" {
  description = "Fargate memory (MiB) for the admin task."
  type        = number
  default     = 512
}

variable "admin_desired_count" {
  description = "Number of admin tasks. Keep at 1 while the login rate limiter is in memory."
  type        = number
  default     = 1
}

variable "log_level" {
  description = "LOG_LEVEL for both services."
  type        = string
  default     = "info"
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 30
}

variable "whatsapp_api_version" {
  description = "WHATSAPP_API_VERSION for the API."
  type        = string
  default     = "v21.0"
}

variable "whatsapp_business_id" {
  description = "WHATSAPP_BUSINESS_ID, until WIZ-3 stores numbers per business."
  type        = string
  default     = "default"
}

# --- Models (WIZ-32) ---

variable "ollama_image" {
  description = "Ollama container image (from Docker Hub). Pin a version, e.g. ollama/ollama:0.13.0, for repeatable deploys."
  type        = string
  default     = "ollama/ollama:latest"
}

variable "ollama_cpu" {
  description = "Fargate CPU units for the Ollama task (no GPU on Fargate; models run on CPU)."
  type        = number
  default     = 4096
}

variable "ollama_memory" {
  description = "Fargate memory (MiB) for the Ollama task. 8 GB fits nomic-embed-text plus a 4B model."
  type        = number
  default     = 8192
}

variable "ollama_models" {
  description = "Models the Ollama task pulls on start. Must include every Ollama model the admin config uses."
  type        = list(string)
  default     = ["nomic-embed-text:latest", "qwen3:4b-instruct"]
}

variable "ollama_keep_alive" {
  description = "OLLAMA_KEEP_ALIVE: how long a model stays loaded after a request (-1 keeps it loaded)."
  type        = string
  default     = "24h"
}

variable "ollama_timeout_seconds" {
  description = "OLLAMA_TIMEOUT_SECONDS for the admin's Ollama requests."
  type        = number
  default     = 120
}

variable "knowledge_embedding_model" {
  description = "MODEL_EMBEDDING_KNOWLEDGE for the admin (provider:model). Changing its dimensions needs the re-embed step in apps/admin/README.md."
  type        = string
  default     = "ollama:nomic-embed-text:latest"
}

variable "chat_reply_model" {
  description = "MODEL_LLM_CHAT_REPLY for the admin (provider:model). Claude by default (WIZ-35); ollama:qwen3:4b-instruct keeps replies on our own servers."
  type        = string
  default     = "anthropic:claude-haiku-5-5"
}

variable "extract_model" {
  description = "MODEL_LLM_EXTRACT for the admin (provider:model): reads stay dates from guest messages for availability checks (WIZ-47). Claude by default, like chat_reply; ollama:qwen3:4b-instruct keeps it on our own servers."
  type        = string
  default     = "anthropic:claude-haiku-5-5"
}

variable "handoff_check_model" {
  description = "MODEL_LLM_HANDOFF_CHECK for the admin (provider:model): decides whether a WhatsApp customer needs a person (WIZ-77). Claude by default, like extract."
  type        = string
  default     = "anthropic:claude-haiku-5-5"
}

variable "answer_model" {
  description = "MODEL_LLM_ANSWER for the admin's Ask page (provider:model). Claude by default (WIZ-35): the local 4B model is too slow on CPU. ollama:qwen3:4b-instruct keeps answers on our own servers."
  type        = string
  default     = "anthropic:claude-haiku-5-5"
}

variable "anthropic_timeout_seconds" {
  description = "ANTHROPIC_TIMEOUT_SECONDS: Claude's per-request timeout. Keep it below the admin's ANSWER_TIMEOUT_SECONDS (30)."
  type        = number
  default     = 20
}

variable "anthropic_max_tokens" {
  description = "ANTHROPIC_MAX_TOKENS: most tokens a Claude reply may use, hidden thinking included."
  type        = number
  default     = 2048

  validation {
    condition     = var.anthropic_max_tokens > 0
    error_message = "anthropic_max_tokens must be positive."
  }
}

variable "anthropic_chat_reply_effort" {
  description = "ANTHROPIC_CHAT_REPLY_EFFORT: how hard Claude thinks for WhatsApp replies (low, medium, high, xhigh, max; empty uses the model's default)."
  type        = string
  default     = "low"

  validation {
    condition     = contains(["", "low", "medium", "high", "xhigh", "max"], var.anthropic_chat_reply_effort)
    error_message = "anthropic_chat_reply_effort must be low, medium, high, xhigh, max or empty."
  }
}

variable "chat_history_messages" {
  description = "CHAT_HISTORY_MESSAGES (WIZ-36): earlier messages of the customer's conversation sent with each WhatsApp answer. 0 turns chat history off."
  type        = number
  default     = 10
}

variable "chat_history_tokens" {
  description = "CHAT_HISTORY_TOKENS (WIZ-36): token budget for those messages; the oldest are dropped first."
  type        = number
  default     = 1000
}

variable "chat_history_max_age_hours" {
  description = "CHAT_HISTORY_MAX_AGE_HOURS (WIZ-36): messages older than this before the question aren't used (WhatsApp's 24h service window)."
  type        = number
  default     = 24
}

variable "chat_history_retrieval_turns" {
  description = "CHAT_HISTORY_RETRIEVAL_TURNS (WIZ-36): previous customer messages joined to the question when searching the knowledge."
  type        = number
  default     = 1
}

variable "customer_stages_enabled" {
  description = "CUSTOMER_STAGES_ENABLED (WIZ-39): pick the answer prompt by customer stage and show stages on the Chats and Ask pages. false turns stages off."
  type        = bool
  default     = true
}

variable "customer_stage_auto_advance" {
  description = "CUSTOMER_STAGE_AUTO_ADVANCE (WIZ-39): the API moves booked guests to current occupant and past guest by their confirmed dates."
  type        = bool
  default     = true
}

variable "customer_stage_timezone" {
  description = "CUSTOMER_STAGE_TIMEZONE (WIZ-39): IANA timezone whose date the stage job uses, until businesses have their own."
  type        = string
  default     = "Europe/London"
}

variable "customer_stage_check_interval_seconds" {
  description = "CUSTOMER_STAGE_CHECK_INTERVAL_SECONDS (WIZ-39): how often the API checks stage dates."
  type        = number
  default     = 3600
}

variable "customer_summary_enabled" {
  description = "CUSTOMER_SUMMARY_ENABLED (WIZ-38): keep a short summary of what each customer has told the business, show it on the Chats page and send it with answers. false turns all three off."
  type        = bool
  default     = true
}

variable "customer_summary_min_interval_seconds" {
  description = "CUSTOMER_SUMMARY_MIN_INTERVAL_SECONDS (WIZ-38): the background refresh after a reply runs at most this often per customer."
  type        = number
  default     = 120
}

variable "customer_summary_tokens" {
  description = "CUSTOMER_SUMMARY_TOKENS (WIZ-38): token budget of the customer summary block in the answer prompt."
  type        = number
  default     = 300
}

variable "customer_summary_timeout_seconds" {
  description = "CUSTOMER_SUMMARY_TIMEOUT_SECONDS (WIZ-38): how long the summarise model may take."
  type        = number
  default     = 30
}

variable "customer_summary_retention_days" {
  description = "CUSTOMER_SUMMARY_RETENTION_DAYS (WIZ-38): the API deletes a summary this many days after the customer was last seen. 0 keeps them forever."
  type        = number
  default     = 90
}

variable "chat_history_messages_with_summary" {
  description = "CHAT_HISTORY_MESSAGES_WITH_SUMMARY (WIZ-38): earlier messages sent with an answer when a customer summary is sent too (instead of chat_history_messages)."
  type        = number
  default     = 4
}

variable "auto_reply_enabled" {
  description = "AUTO_REPLY_ENABLED (WIZ-40): the global kill switch for WhatsApp auto-replies. Keep false until WIZ-12 (sending) is deployed; each business also turns them on in Chats."
  type        = bool
  default     = false
}

variable "auto_reply_debounce_seconds" {
  description = "AUTO_REPLY_DEBOUNCE_SECONDS (WIZ-40): how long a reply waits so a burst of messages gets one reply."
  type        = number
  default     = 5
}

variable "auto_reply_max_age_seconds" {
  description = "AUTO_REPLY_MAX_AGE_SECONDS (WIZ-40): messages older than this (WhatsApp's timestamp) get no auto-reply."
  type        = number
  default     = 600
}

variable "auto_reply_max_attempts" {
  description = "AUTO_REPLY_MAX_ATTEMPTS (WIZ-40): tries at an answer before the fallback text is sent."
  type        = number
  default     = 3
}

variable "auto_reply_max_per_conversation_per_hour" {
  description = "AUTO_REPLY_MAX_PER_CONVERSATION_PER_HOUR (WIZ-40): most auto-replies one chat gets in an hour."
  type        = number
  default     = 20
}

variable "auto_reply_fallback_text" {
  description = "AUTO_REPLY_FALLBACK_TEXT (WIZ-40): sent when the knowledge base has no answer."
  type        = string
  default     = "Thanks for your message. I'll check with the team and get back to you shortly."
}

variable "auto_reply_handoff_enabled" {
  description = "AUTO_REPLY_HANDOFF_ENABLED for the admin (WIZ-77): check each WhatsApp message for a customer who asks for a person, is rude or agitated, or is unhappy with the answer. The API then sends auto_reply_handoff_text and pauses the chat until Resume on the Chats page."
  type        = bool
  default     = true
}

variable "auto_reply_handoff_text" {
  description = "AUTO_REPLY_HANDOFF_TEXT (WIZ-77): sent when a customer needs a person. Any wording with the same meaning works."
  type        = string
  default     = "One of our team members will get back to you shortly."
}

variable "auto_reply_fallback_cooldown_minutes" {
  description = "AUTO_REPLY_FALLBACK_COOLDOWN_MINUTES (WIZ-40): the fallback goes to one chat at most once in this time."
  type        = number
  default     = 60
}

variable "auto_reply_poll_interval_seconds" {
  description = "AUTO_REPLY_POLL_INTERVAL_SECONDS (WIZ-40): how often the API's worker looks for due replies."
  type        = number
  default     = 1
}

variable "llm_call_log_enabled" {
  description = "LLM_CALL_LOG_ENABLED (WIZ-41): record every chat model call (prompt, reply, tokens, latency) in the admin's llm_calls table."
  type        = bool
  default     = true
}

variable "llm_call_log_store_text" {
  description = "LLM_CALL_LOG_STORE_TEXT (WIZ-41): false keeps only metadata (tokens, latency, model, status), no prompt or reply text."
  type        = bool
  default     = true
}

variable "llm_call_log_retention_days" {
  description = "LLM_CALL_LOG_RETENTION_DAYS (WIZ-41): the admin deletes logged LLM calls after this many days (0 keeps them forever). The API's /privacy page states it."
  type        = number
  default     = 14
}

variable "llm_call_log_purge_interval_seconds" {
  description = "LLM_CALL_LOG_PURGE_INTERVAL_SECONDS (WIZ-41): how often the admin purges old LLM calls."
  type        = number
  default     = 3600
}

variable "llm_call_log_max_chars" {
  description = "LLM_CALL_LOG_MAX_CHARS (WIZ-41): each stored prompt message and reply is cut at this many characters."
  type        = number
  default     = 200000
}

variable "llm_log_admin_emails" {
  description = "LLM_LOG_ADMIN_EMAILS (WIZ-41): admins allowed to open the LLM call log. Empty means nobody outside development and test."
  type        = list(string)
  default     = []
}

variable "llm_log_all_businesses_emails" {
  description = "LLM_LOG_ALL_BUSINESSES_EMAILS (WIZ-41): operators who see every business's LLM calls (others see their own business only)."
  type        = list(string)
  default     = []
}

variable "llm_prices" {
  description = "LLM_PRICES (WIZ-41): provider:model=input/output USD per million tokens, comma separated, for the cost estimate. Haiku 5.5 is $0.10/$0.50 for prompts up to 100K tokens (platform.claude.com pricing, checked 2026-12-04). Ollama is always 0."
  type        = string
  default     = "anthropic:claude-haiku-5-5=0.10/0.50"
}

variable "availability_enabled" {
  description = "AVAILABILITY_ENABLED (WIZ-47, WIZ-49) for the API and the admin: room availability and rates from MeruSync's Book Now endpoint. Keep false until availability_properties is set."
  type        = bool
  default     = false
}

variable "availability_properties" {
  description = "AVAILABILITY_PROPERTIES for the API (WIZ-49): JSON of business id -> MeruSync property (supplier_id, book_url, units). Plain config, not a secret: the supplier id is in the public Book Now page. See services/api/README.md for Grand Beach Villa's."
  type        = string
  default     = ""

  validation {
    condition     = var.availability_properties == "" || can(jsondecode(var.availability_properties))
    error_message = "availability_properties must be empty or JSON."
  }
}

variable "availability_poll_seconds" {
  description = "AVAILABILITY_POLL_SECONDS for the API (WIZ-63): how often MeruSync is fetched per business. 900 = every 15 minutes."
  type        = number
  default     = 900

  validation {
    condition     = var.availability_poll_seconds >= 30
    error_message = "availability_poll_seconds must be at least 30."
  }
}

variable "availability_stale_minutes" {
  description = "AVAILABILITY_STALE_MINUTES for the API (WIZ-63): data older than this is not used to answer guests. Keep it above two poll intervals so one failed poll does not trigger the fallback reply."
  type        = number
  default     = 45

  validation {
    condition     = var.availability_stale_minutes * 60 > var.availability_poll_seconds
    error_message = "availability_stale_minutes must be longer than the poll interval."
  }
}

variable "availability_max_months_ahead" {
  description = "AVAILABILITY_MAX_MONTHS_AHEAD for the admin (WIZ-79): a check-in this many calendar months or more ahead isn't checked; the guest is told someone from the team will get back to them."
  type        = number
  default     = 3

  validation {
    condition     = var.availability_max_months_ahead >= 1 && floor(var.availability_max_months_ahead) == var.availability_max_months_ahead
    error_message = "availability_max_months_ahead must be a whole number of at least 1."
  }
}

variable "availability_timezone" {
  description = "AVAILABILITY_TIMEZONE for the admin (WIZ-47): the property's IANA timezone, so \"tomorrow\" and \"this Friday\" are worked out from the property's date."
  type        = string
  default     = "Asia/Kolkata"
}

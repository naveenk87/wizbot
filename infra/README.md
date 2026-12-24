# WizBot on AWS (WIZ-23)

Terraform for running WizBot in `eu-west-2` (London), plus the GitHub Actions workflow that deploys it.
Nothing here is applied automatically: you run `terraform apply` yourself, and the deploy workflow only ships new images.

## What it builds

```
                 Route 53: api.<domain>, admin.<domain>
                                   │
                  Application Load Balancer (HTTPS, ACM certificate)
                  HTTP → HTTPS redirect, routing by host name
                     │                               │
        ┌────────────┴───────────┐       ┌───────────┴────────────┐
        │ ECS Fargate: api :8000 │       │ ECS Fargate: admin :3000│   private subnets
        └──────┬─────────┬───────┘       └───────────┬────────────┘
               │         │                           │
               │   S3 media bucket                   │
               │                                     │
        ┌──────┴─────────────────────────────────────┴──┐
        │ RDS Postgres 16 (private, encrypted, backups) │
        └───────────────────────────────────────────────┘
   Ollama (ECS Fargate, private DNS, models on EFS) serves the admin's models (WIZ-32).
   Outbound to Meta's Graph API through one NAT gateway.
   Secrets in Secrets Manager. Logs and alarms in CloudWatch.
```

| File | What it holds |
|---|---|
| `bootstrap/` | The S3 bucket for Terraform state. Run once per account. |
| `aws/network.tf` | VPC, two public and two private subnets, NAT gateway, S3 endpoint, security groups |
| `aws/database.tf` | RDS Postgres, with a generated password |
| `aws/ecr.tf` | Image repositories `wizbot/api` and `wizbot/admin` |
| `aws/secrets.tf` | `DATABASE_URL`, the admin `SESSION_SECRET`, and the WhatsApp credentials |
| `aws/alb.tf` | Load balancer, ACM certificate, DNS records |
| `aws/ecs.tf` | Cluster, task definitions and the two services |
| `aws/ollama.tf` | Ollama (WIZ-32): an ECS service on private DNS `ollama.<name>.internal:11434`, reachable only from the app tasks, with models on EFS |
| `aws/iam.tf`, `aws/github_oidc.tf` | Task roles, and the role GitHub Actions assumes through OIDC |
| `aws/media.tf` | Private S3 bucket for inbound WhatsApp media (WIZ-10) |
| `aws/monitoring.tf` | SNS topic and alarms for 5xx errors, unhealthy targets, latency, tasks and the database |
| `aws/tests/` | `terraform test` with mocked AWS, run by the Infra workflow |

### Choices that differ from a generic setup

- **ECS Fargate, not App Runner.** The webhook answers Meta at once and stores the message in a background task afterwards. App Runner throttles CPU between requests, which would stall that work.
- **The admin app runs as a container, not on S3 and CloudFront.** It is server-rendered FastAPI (Jinja2 templates and sessions), not a static site.
- **Migrations run as a one-off task in the deploy workflow,** not when the API starts (`RUN_MIGRATIONS=false`), so two API tasks never run them at once.
- **One NAT gateway.** This saves about $35 a month over one per zone. If that zone goes down, outbound calls to Meta stop until it recovers.
- **Keep the admin app at one task** until its login rate limiter moves out of memory.

Rough cost at the defaults: about $90 to $110 a month, plus about $170 for Ollama (one 4 vCPU, 8 GB Fargate task and a few GB of EFS). The NAT gateway, load balancer and RDS `db.t4g.micro` make up most of the rest.

### Models on Ollama (WIZ-32)

`ollama.tf` runs Ollama for the admin's knowledge embeddings (`nomic-embed-text:latest`) and the LLM (`qwen3:4b-instruct`). Fargate has no GPUs, so they run on CPU: embedding is fast enough, but a chat reply from a 4B model takes several seconds. Variables:

| Variable | Default | What it does |
|---|---|---|
| `ollama_image` | `ollama/ollama:latest` | Image from Docker Hub; pin a version for repeatable deploys |
| `ollama_cpu`, `ollama_memory` | `4096`, `8192` | Task size; raise the memory for bigger models |
| `ollama_models` | `["nomic-embed-text:latest", "qwen3:4b-instruct"]` | Pulled on every start (a no-op once on EFS); the health check waits for all of them |
| `knowledge_embedding_model` | `ollama:nomic-embed-text:latest` | Passed to the admin as `MODEL_EMBEDDING_KNOWLEDGE` |
| `answer_model`, `chat_reply_model` | `anthropic:claude-haiku-5-5` | Passed to the admin as `MODEL_LLM_ANSWER` and `MODEL_LLM_CHAT_REPLY` (WIZ-35). Set them to `ollama:qwen3:4b-instruct` to keep answers on our own servers |
| `handoff_check_model` | `anthropic:claude-haiku-5-5` | `MODEL_LLM_HANDOFF_CHECK`: decides whether a WhatsApp customer needs a person (WIZ-77) |
| `auto_reply_handoff_enabled`, `auto_reply_handoff_text` | `true`, "One of our team members will get back to you shortly." | WIZ-77: the admin gets `AUTO_REPLY_HANDOFF_ENABLED` (the check), the API `AUTO_REPLY_HANDOFF_TEXT` (the reply before the chat is paused) |
| `anthropic_timeout_seconds` | `20` | `ANTHROPIC_TIMEOUT_SECONDS`, below the admin's 30 second answer timeout |
| `anthropic_max_tokens`, `anthropic_chat_reply_effort` | `2048`, `low` | `ANTHROPIC_MAX_TOKENS` (Claude's reply cap, thinking included) and `ANTHROPIC_CHAT_REPLY_EFFORT` (thinking effort for WhatsApp replies; empty uses the model's default) |
| `ollama_keep_alive`, `ollama_timeout_seconds` | `24h`, `120` | How long a model stays loaded; the admin's request timeout |
| `chat_history_messages`, `chat_history_tokens`, `chat_history_max_age_hours`, `chat_history_retrieval_turns` | `10`, `1000`, `24`, `1` | Chat history in WhatsApp answers (WIZ-36), passed to the admin and API as `CHAT_HISTORY_*`. `chat_history_messages = 0` turns it off |
| `customer_stages_enabled`, `customer_stage_auto_advance`, `customer_stage_timezone`, `customer_stage_check_interval_seconds` | `true`, `true`, `Europe/London`, `3600` | Customer stages (WIZ-39): the admin gets `CUSTOMER_STAGES_ENABLED`; the API gets all four `CUSTOMER_STAGE*` settings for the job that moves booked guests on by their dates |
| `customer_summary_enabled`, `customer_summary_min_interval_seconds`, `customer_summary_tokens`, `customer_summary_timeout_seconds`, `customer_summary_retention_days`, `chat_history_messages_with_summary` | `true`, `120`, `300`, `30`, `90`, `4` | Customer summaries (WIZ-38): both tasks get all six; the API deletes summaries after the retention |

**Claude (WIZ-35).** The Ask page and WhatsApp replies use Claude Haiku 5.5 by default, because the 4B model on Fargate CPU is too slow for the 30 second answer limit; embeddings stay on Ollama. Terraform creates the `anthropic_secret_name` secret with a `CHANGE_ME` placeholder and passes it to the admin and API tasks as `ANTHROPIC_API_KEY`. Until the real key is set, Claude answers 401 and the Ask page says the model is unavailable. Set it, then run the Deploy workflow:

```bash
aws secretsmanager put-secret-value --region eu-west-2 \
  --secret-id "$(terraform output -raw anthropic_secret_name)" \
  --secret-string 'sk-ant-...'
```

With Claude on, customer questions and the knowledge chunks retrieved for them are sent to Anthropic's API. Set `answer_model` and `chat_reply_model` to `ollama:qwen3:4b-instruct` to keep everything on our own servers.

The admin and API tasks get `OLLAMA_BASE_URL=http://ollama.<name>.internal:11434`. The first start downloads about 3 GB, so knowledge items added in the first few minutes may fail with "Couldn't reach the embedding service"; add them again. Changing `knowledge_embedding_model` to a model with other dimensions needs the re-embed step in `apps/admin/README.md` ("Switching the embedding model"). The admin service ignores task definition changes made by Terraform, so after `terraform apply` run the deploy workflow to roll the new environment out to the admin.

## First-time setup

You need the AWS CLI signed in to the target account with admin rights, Terraform 1.10 or later, and an existing Route 53 public hosted zone for your domain.

1. **State bucket**
   ```bash
   cd infra/bootstrap
   terraform init && terraform apply
   ```
   Note the `state_bucket` output.

2. **Configure the main stack**
   ```bash
   cd ../aws
   cp backend.hcl.example backend.hcl            # set bucket to the state_bucket output
   cp terraform.tfvars.example terraform.tfvars  # set domain_name and alarm_email
   terraform init -backend-config=backend.hcl
   terraform providers lock -platform=linux_amd64 -platform=darwin_arm64 -platform=darwin_amd64
   ```
   Commit the `.terraform.lock.hcl` that this creates.

3. **Apply**
   ```bash
   terraform plan -out=tfplan
   terraform apply tfplan
   ```
   This takes about 15 minutes, mostly for RDS and the certificate. The ECS services can't start yet because the image repositories are still empty. Step 6 fixes that.
   If the account already has a GitHub OIDC provider, set `create_github_oidc_provider = false`.

4. **WhatsApp credentials.** Terraform creates the secret with `CHANGE_ME` placeholders and never overwrites it afterwards. Put the real values in. The verify token is any random string you choose, and you enter the same string in Meta's dashboard in step 7.
   ```bash
   aws secretsmanager put-secret-value --region eu-west-2 \
     --secret-id "$(terraform output -raw whatsapp_secret_name)" \
     --secret-string '{
       "app_secret": "<Meta app secret>",
       "verify_token": "<random string you choose>",
       "access_token": "<WhatsApp system user access token>",
       "phone_number_id": "<phone number ID>",
       "business_account_id": "<WhatsApp business account ID>"
     }'
   ```
   Tasks read secrets when they start, so a change takes effect on the next deploy.

5. **GitHub repository variables.** Run `terraform output github_variables`, then add each key and value under **Settings › Secrets and variables › Actions › Variables**. These are variables, not secrets: none of them is sensitive.
   Also create an environment named `production` under **Settings › Environments**. Add yourself as a required reviewer if you want to approve each deploy.

6. **First deploy.** Run the **Deploy** workflow from the Actions tab, or merge to main. It builds both images, runs `alembic upgrade head`, then rolls out the API and admin app. Check that it worked:
   ```bash
   curl https://api.<domain>/health     # {"status":"ok","service":"wizbot-api","database":"ok"}
   ```

7. **Register the webhook with Meta.** In the Meta app dashboard, go to **WhatsApp › Configuration › Webhook** and set:
   - Callback URL: the `webhook_callback_url` output, `https://api.<domain>/webhooks/whatsapp`
   - Verify token: the `verify_token` you stored in step 4

   Meta calls `GET /webhooks/whatsapp` with `hub.challenge`, and the API echoes it back once the token matches. Then subscribe to the `messages` field. Signed `POST` deliveries are checked against `app_secret`.

8. **Confirm the alarm email** that AWS SNS sends to `alarm_email`.

## Day to day

- **Code changes:** merge to main. When CI passes, the Deploy workflow ships the commit.
- **Infrastructure changes:** edit the Terraform, run `terraform plan` and `terraform apply`. The services ignore task-definition changes made by Terraform, so run the Deploy workflow afterwards to roll out new CPU, memory or environment settings.
- **Rotating WhatsApp credentials:** run `put-secret-value` as in step 4, then run the Deploy workflow.
- **Room availability and rates (WIZ-49):** the API reads MeruSync's public Book Now endpoint, so there is no secret. Set `availability_properties` to the JSON described in `services/api/README.md` (Grand Beach Villa's is there), `availability_enabled = true` and `availability_timezone` to the property's timezone, apply, then run the Deploy workflow. In `terraform.tfvars`:
  ```hcl
  availability_enabled    = true
  availability_properties = jsonencode({ default = { supplier_id = "12358", book_url = "https://app.merusync.com/booknow/grand-beach-villa-24726", units = [ /* see services/api/README.md */ ] } })
  ```
  MeruSync is fetched every `availability_poll_seconds` (900, 15 minutes) and data older than `availability_stale_minutes` (45) is not used to answer guests (WIZ-63). A check-in `availability_max_months_ahead` (3) months or more ahead is passed to the team instead of being checked (WIZ-79).

  The API tasks reach `app.merusync.com` through the NAT gateway. WIZ-47's `availability-sources` secret is removed by this change (Secrets Manager keeps it 7 days). `extract_model` (Claude by default) reads the stay dates from guest messages.
- **A shell in a running task:**
  `aws ecs execute-command --cluster wizbot-production --task <task id> --container api --interactive --command sh`
- **Logs:** CloudWatch log groups `/ecs/wizbot-production/api` and `/ecs/wizbot-production/admin`.

## Security notes

- The deploy role can push images, register task definitions, run the migration task and update the two services. It can't change infrastructure or read secrets. It trusts only workflows on `main` and jobs in the `production` environment of `naveenk87/wizbot`.
- The database password is generated by Terraform, so it is also kept in the state file. The state bucket is private, encrypted, versioned and HTTPS-only. Limit who can read it.
- Before going live, make the GitHub repository private and protect `main`, so only reviewed code reaches the deploy workflow.
- For production use, consider `db_multi_az = true` and a second NAT gateway.

## Checks

The **Infra** workflow runs on pull requests that touch `infra/`. It runs `terraform fmt -check`, `terraform validate` on both stacks, and `terraform test`, which plans the whole stack against mocked AWS providers. It needs no credentials. To run it locally:

```bash
cd infra/aws && terraform init -backend=false && terraform test
```

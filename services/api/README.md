# Messaging API

Python 3.12 FastAPI service for WhatsApp message ingestion, backed by Postgres through async SQLAlchemy 2.x with Alembic migrations. Dependencies are managed with [uv](https://docs.astral.sh/uv/).

## Layout

```
services/api/
├── app/
│   ├── main.py        create_app() factory and the ASGI app
│   ├── config.py      Settings from environment variables (pydantic-settings)
│   ├── db.py          Async engine, session factory, get_session dependency
│   ├── logging.py     JSON logging and the request ID middleware
│   ├── api/           HTTP routes (health; the WhatsApp webhook lands with WIZ-4)
│   ├── models/        SQLAlchemy models (Base has stable constraint naming)
│   └── services/      Business logic, kept out of the routes
├── migrations/        Alembic (async env.py, versions/)
├── tests/             pytest: unit tests, api/ (HTTP + Postgres), support/ helpers, fixtures/
├── Dockerfile         Runs migrations, then uvicorn on port 8000
├── Makefile           run, lint, test, migrate, migration
└── pyproject.toml     Dependencies plus ruff, mypy and pytest config
```

## Run it with Docker

From the repository root:

```bash
docker compose up --build
curl localhost:8000/health   # {"status":"ok","service":"wizbot-api","database":"ok"}
```

Compose starts Postgres and the API. The API container runs `alembic upgrade head` before it starts (set `RUN_MIGRATIONS=false` to skip). OpenAPI docs are at http://localhost:8000/docs.

## Run it locally

```bash
cd services/api
make install                       # uv sync: creates .venv with runtime and dev dependencies
docker compose up -d postgres      # from the repo root, or point DATABASE_URL at your own Postgres
export DATABASE_URL=postgresql+psycopg://wizbot:wizbot@localhost:5432/wizbot
make migrate                       # alembic upgrade head
make run                           # uvicorn with reload on API_PORT (default 8000)
```

Settings are read from environment variables, and from a `.env` file in the directory you run from. The repository's root `.env.example` lists every variable.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | `development`, `test` or `production` |
| `LOG_LEVEL` | `info` | Root log level |
| `API_HOST` / `API_PORT` | `0.0.0.0` / `8000` | Where uvicorn listens |
| `DATABASE_URL` | local Postgres | SQLAlchemy URL. Use the `postgresql+psycopg://` driver, which works async |
| `WHATSAPP_GRAPH_BASE_URL` | `https://graph.facebook.com` | Graph API base, overridden by the acceptance tests' mock |
| `WHATSAPP_API_VERSION` | `v21.0` | Graph API version |
| `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_WEBHOOK_VERIFY_TOKEN` | empty | WhatsApp Cloud API credentials, used by the webhook and reply tasks |

## Development

```bash
make test        # pytest (uses in-memory SQLite, no Postgres needed; API tests are skipped)
make test-api    # API tests: real HTTP calls against a disposable, migrated Postgres (needs Docker)
make lint        # ruff check, ruff format --check, mypy --strict
make format      # apply ruff fixes and formatting
make migration m="add conversations table"   # autogenerate a migration from the models
```

New models go in `app/models/` and must be imported in `app/models/__init__.py` so autogenerate sees them.

How to write an API test, use the shared fixtures and add a WhatsApp payload fixture: [tests/api/README.md](tests/api/README.md).

## Logging

Every log line is a JSON object with `timestamp`, `level`, `logger`, `message` and, during a request, `request_id`. Fields passed with `logger.info("...", extra={...})` are added as keys. The request ID comes from an incoming `X-Request-ID` header or is generated, and is echoed back in the response's `X-Request-ID` header. One `request` line is logged per request with method, path, status and duration.

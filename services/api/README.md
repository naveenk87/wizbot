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
│   └── services/      Business logic, kept out of the routes (webhook signature check)
├── migrations/        Alembic (async env.py, versions/)
├── tests/             pytest
│   └── unit/          Unit tests, mirroring app/ (fixtures in unit/conftest.py)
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
make test        # every test (uses in-memory SQLite, no Postgres needed)
make test-unit   # unit tests only, with coverage and the 80% gate
make lint        # ruff check, ruff format --check, mypy --strict
make format      # apply ruff fixes and formatting
make migration m="add conversations table"   # autogenerate a migration from the models
```

New models go in `app/models/` and must be imported in `app/models/__init__.py` so autogenerate sees them.

## Unit tests

`make test-unit` runs `pytest -m unit tests/unit` with coverage. It prints a coverage table with missing lines, writes `coverage.xml` for CI, and fails when total coverage of `app/` drops below 80% (`fail_under` in `[tool.coverage.report]` in `pyproject.toml`). The whole run takes about a second.

A unit test checks one function or class on its own: no database, no network, no real clock. To write one:

1. Put it under `tests/unit/` at the path that mirrors the code, so `app/services/foo.py` is tested in `tests/unit/services/test_foo.py`. Add an empty `__init__.py` to any new folder.
2. Don't add a marker. Everything under `tests/unit/` is marked `unit` automatically, and markers must be registered in `pyproject.toml` (`--strict-markers`).
3. Write `async def test_...` for coroutines. `asyncio_mode = "auto"` runs them without a decorator.
4. Replace anything outside the code under test with the fixtures below, or with `mocker` from pytest-mock.

Sockets are switched off for every unit test (pytest-socket), so a test that tries to reach the network, the database or the Graph API fails with `SocketBlockedError` instead of passing by luck.

| Fixture | What it gives you |
| --- | --- |
| `settings` | `Settings` with SQLite, a fake Graph API URL and fake WhatsApp credentials. `unit_settings(**overrides)` in `tests/unit/conftest.py` builds a variant |
| `override_settings` | `override_settings(field=value)` makes `get_settings()` return those settings for the rest of the test |
| `frozen_clock` | Time frozen at 2026-01-15 09:30 UTC (time-machine). `frozen_clock.shift(60)` moves it a minute on |
| `graph_api` | A respx router for `{WHATSAPP_GRAPH_BASE_URL}/{WHATSAPP_API_VERSION}`. Add routes with `graph_api.post("/<phone id>/messages").respond(200, json=...)`. Any httpx request without a route raises |
| `mocker` | pytest-mock, for patching or building `AsyncMock` objects (see `tests/unit/api/test_health.py`) |

Test data comes from factory-boy factories in `tests/unit/factories.py`, for example `WhatsAppWebhookPayloadFactory()` for a webhook body. Pass keyword arguments to change a field, and add a factory there for each new payload or model. `tests/unit/test_fixtures.py` and `tests/unit/services/test_webhook_signature.py` show the patterns.

## Logging

Every log line is a JSON object with `timestamp`, `level`, `logger`, `message` and, during a request, `request_id`. Fields passed with `logger.info("...", extra={...})` are added as keys. The request ID comes from an incoming `X-Request-ID` header or is generated, and is echoed back in the response's `X-Request-ID` header. One `request` line is logged per request with method, path, status and duration.

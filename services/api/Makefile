.PHONY: install run lint format typecheck test test-api test-db test-db-down migrate migration

install:
	uv sync

run:
	uv run uvicorn app.main:app --reload --host $${API_HOST:-0.0.0.0} --port $${API_PORT:-8000}

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

format:
	uv run ruff check --fix .
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

# API tests (pytest -m api) need Postgres. By default they use the disposable postgres-test
# compose service (port 5433, data in tmpfs), starting it if it isn't running and reusing it if
# it is. To use your own database instead: make test-api TEST_DATABASE_URL=postgresql+psycopg://...
# Extra pytest arguments: make test-api ARGS="-k webhook -x"
COMPOSE := docker compose -f ../../docker-compose.yml
POSTGRES_TEST_PORT ?= 5433
ifeq ($(origin TEST_DATABASE_URL),undefined)
TEST_DATABASE_URL := postgresql+psycopg://wizbot:wizbot@localhost:$(POSTGRES_TEST_PORT)/wizbot_test
START_TEST_DB := true
endif

test-api:
ifeq ($(START_TEST_DB),true)
	POSTGRES_TEST_PORT=$(POSTGRES_TEST_PORT) $(COMPOSE) up -d --wait postgres-test
endif
	TEST_DATABASE_URL="$(TEST_DATABASE_URL)" uv run pytest -m api $(ARGS)

test-db:
	POSTGRES_TEST_PORT=$(POSTGRES_TEST_PORT) $(COMPOSE) up -d --wait postgres-test

test-db-down:
	$(COMPOSE) stop postgres-test

migrate:
	uv run alembic upgrade head

# Usage: make migration m="add conversations table"
migration:
	uv run alembic revision --autogenerate -m "$(m)"

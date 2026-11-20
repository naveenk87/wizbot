.PHONY: install run lint format typecheck test migrate migration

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

migrate:
	uv run alembic upgrade head

# Usage: make migration m="add conversations table"
migration:
	uv run alembic revision --autogenerate -m "$(m)"

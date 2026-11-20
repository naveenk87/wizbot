.PHONY: install run lint format typecheck test test-unit migrate migration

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

# Unit tests only (no database or network), with coverage. Fails under the threshold in
# pyproject.toml ([tool.coverage.report] fail_under). Writes coverage.xml for CI.
test-unit:
	uv run pytest -m unit tests/unit --cov --cov-report=term-missing --cov-report=xml

migrate:
	uv run alembic upgrade head

# Usage: make migration m="add conversations table"
migration:
	uv run alembic revision --autogenerate -m "$(m)"

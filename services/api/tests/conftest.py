"""Shared pytest fixtures and settings for the API's tests.

Purpose:
    Builds a test app on an in-memory SQLite database, and marks the Postgres-backed tests in
    tests/api so they only run when a test database is configured.

How it is used:
    pytest loads it automatically. Tests take the `settings`, `app` and `client` fixtures, or
    call make_settings(**overrides) for an app with other settings. tests/api/conftest.py
    overrides `settings` to point the app at Postgres.

Contents:
    make_settings(**overrides): test Settings (APP_ENV=test, in-memory SQLite, no webhook log,
    stage job or summary clean-up, TEST_API_TOKEN as the service key).
    pytest_collection_modifyitems(...): mark tests/api as `api`; skip them without
    TEST_DATABASE_URL.
    settings, app, client: fixtures for the Settings, the app, and a TestClient running it.
"""

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.main import create_app
from tests.support.auth import TEST_API_TOKEN

API_TESTS_DIR = Path(__file__).resolve().parent / "api"


def make_settings(**overrides) -> Settings:
    """Settings for tests: APP_ENV=test and in-memory SQLite, plus any overrides."""
    # The webhook call log is off here because the in-memory database has no tables; the tests
    # that cover it, and the Postgres API tests, turn it on.
    base = dict(
        app_env="test",
        database_url="sqlite+aiosqlite://",
        webhook_log_enabled=False,
        # The customer stage date job (WIZ-39) is off for the same reason; its tests call
        # advance_due directly.
        customer_stage_auto_advance=False,
        # And the customer summary clean-up (WIZ-38); its tests call purge_expired directly.
        customer_summary_retention_days=0,
        api_service_keys=TEST_API_TOKEN,
        media_url_secret="test-media-url-secret",
    )
    base.update(overrides)
    return Settings(**base)


def pytest_collection_modifyitems(config, items):
    """Everything under tests/api gets the `api` marker, and is skipped without a test database."""
    skip = pytest.mark.skip(reason="API tests need TEST_DATABASE_URL; run them with make test-api")
    for item in items:
        if API_TESTS_DIR in Path(item.fspath).resolve().parents:
            item.add_marker(pytest.mark.api)
            if not os.environ.get("TEST_DATABASE_URL"):
                item.add_marker(skip)


@pytest.fixture
def settings() -> Settings:
    """Default test settings (see make_settings)."""
    return make_settings()


@pytest.fixture
def app(settings):
    """The app built from `settings`."""
    return create_app(settings)


@pytest.fixture
def client(app):
    """A TestClient for `app`, with its lifespan (database engine) running."""
    with TestClient(app) as c:
        yield c


@pytest.fixture
def database_url(tmp_path):
    """A SQLite file migrated to head with the real Alembic migrations."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'store.db'}"
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


@pytest.fixture
async def sessionmaker(database_url):
    """A session factory on `database_url`, with foreign key checks on."""
    engine = create_async_engine(database_url)

    @event.listens_for(engine.sync_engine, "connect")
    def enforce_foreign_keys(dbapi_connection, _record):
        # SQLite only checks foreign keys when asked to; Postgres always does.
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()

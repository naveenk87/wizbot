"""Fixtures for API tests: real HTTP calls into the app, backed by the Postgres test database.

Purpose:
    Gives every test in tests/api an app wired to the Postgres test database, empty tables, and
    clients to call it with.

How it is used:
    Run with `make test-api` (CI's api check does the same). See tests/api/README.md.

Contents:
    test_database_url: TEST_DATABASE_URL, reset and migrated to head once per session.
    clean_database: autouse; empties every table before each test.
    settings: overrides the unit-test settings to use the test database and TEST_APP_SECRET.
    api_client, auth_client: httpx.AsyncClient calling the app in-process (auth_client adds
    the test credentials).
    openapi_schema: the app's schema loaded by Schemathesis, for tests/api/test_contract.py.
    db_session: a session for arranging and checking data.
"""

import os
from collections.abc import AsyncIterator

import httpx
import pytest
import schemathesis
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.db import check_reachable, reset_and_migrate, truncate_all_tables
from tests.support.whatsapp import TEST_APP_SECRET


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """The test database, reset and migrated to head once per test session."""
    url = os.environ["TEST_DATABASE_URL"]
    check_reachable(url)
    reset_and_migrate(url)
    return url


@pytest.fixture(autouse=True)
def clean_database(test_database_url: str) -> None:
    """Every API test starts with empty tables (the schema stays migrated)."""
    truncate_all_tables(test_database_url)


@pytest.fixture
def settings(test_database_url: str) -> Settings:
    """Overrides the unit-test settings: the app talks to the test database."""
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        webhook_log_enabled=True,
    )


@pytest.fixture
async def api_client(app: FastAPI, clean_database: None) -> AsyncIterator[httpx.AsyncClient]:
    """An httpx.AsyncClient calling the app in-process, with its lifespan (DB engine) running."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


@pytest.fixture
async def auth_client(api_client: httpx.AsyncClient) -> httpx.AsyncClient:
    """`api_client` sending the test credentials on every request."""
    api_client.headers.update(auth_headers())
    return api_client


@pytest.fixture
def openapi_schema(app: FastAPI, clean_database: None) -> schemathesis.BaseSchema:
    """The app's OpenAPI schema, loaded by Schemathesis, which calls the app over ASGI."""
    return schemathesis.openapi.from_asgi("/openapi.json", app)


@pytest.fixture
async def db_session(test_database_url: str, clean_database: None) -> AsyncIterator[AsyncSession]:
    """A session on the test database, for arranging data before a request and checking it after.

    Commit what you arrange, so the app's own connection can see it.
    """
    engine = create_async_engine(test_database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()

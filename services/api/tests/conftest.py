import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

API_TESTS_DIR = Path(__file__).resolve().parent / "api"


def make_settings(**overrides) -> Settings:
    base = dict(app_env="test", database_url="sqlite+aiosqlite://")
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
    return make_settings()


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c

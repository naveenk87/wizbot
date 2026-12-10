"""Shared pytest fixtures for the admin app's tests.

Purpose:
    Builds an admin app on an in-memory SQLite database with a test session secret.

How it is used:
    pytest loads it automatically; run the tests from apps/admin with `pytest`.
    tests/test_auth.py imports PASSWORD and make_settings from here.

Contents:
    PASSWORD: a valid password for test accounts.
    make_settings(**overrides): test Settings (APP_ENV=test, in-memory SQLite, and no knowledge
    embedding model, so nothing loads a model unless a test configures one).
    OLLAMA_MODELS_CONFIG: a MODELS_CONFIG with the WIZ-32 Ollama models, for fake-Ollama tests.
    app, client: the app, and a TestClient that doesn't follow redirects.
    signup: a function that signs up through the JSON API.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wizbot_admin.config import Settings
from wizbot_admin.main import create_app

PASSWORD = "correct horse battery"

# The WIZ-32 Ollama models (the shipped defaults before WIZ-62), for tests that run the ollama
# providers against tests/fake_ollama.py: pass models_config=OLLAMA_MODELS_CONFIG.
OLLAMA_MODELS_CONFIG = str(Path(__file__).with_name("ollama_models.yaml"))


def make_settings(**overrides) -> Settings:
    """Settings for tests: APP_ENV=test, in-memory SQLite and a test secret, plus overrides."""
    base = dict(
        app_env="test",
        database_url="sqlite://",
        session_secret="test-secret-" + "x" * 32,
        login_rate_limit_attempts=5,
        login_rate_limit_window_seconds=300,
        login_rate_limit_ip_attempts=30,
        # The default registry embeds in process with fastembed (a model download); tests opt in
        # to a model explicitly.
        model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", "none"),),
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def app():
    """An admin app with test settings."""
    return create_app(make_settings())


@pytest.fixture
def client(app):
    """A TestClient for `app` that doesn't follow redirects."""
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def signup(client):
    """A function that signs up through POST /api/auth/signup and returns the response."""
    def _signup(email="owner@example.com", password=PASSWORD, business_name="Acme Bakery"):
        return client.post(
            "/api/auth/signup",
            json={"business_name": business_name, "email": email, "password": password},
        )

    return _signup

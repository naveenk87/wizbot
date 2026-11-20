import pytest
from fastapi.testclient import TestClient

from wizbot_admin.config import Settings
from wizbot_admin.main import create_app

PASSWORD = "correct horse battery"


def make_settings(**overrides) -> Settings:
    base = dict(
        app_env="test",
        database_url="sqlite://",
        session_secret="test-secret-" + "x" * 32,
        login_rate_limit_attempts=5,
        login_rate_limit_window_seconds=300,
        login_rate_limit_ip_attempts=30,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def app():
    return create_app(make_settings())


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def signup(client):
    def _signup(email="owner@example.com", password=PASSWORD, business_name="Acme Bakery"):
        return client.post(
            "/api/auth/signup",
            json={"business_name": business_name, "email": email, "password": password},
        )

    return _signup

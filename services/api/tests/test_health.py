"""Unit tests for GET /health and the API docs.

Purpose:
    Checks the health endpoint reports the database correctly and the OpenAPI docs are served.

How it is used:
    Run with `make test`; uses the SQLite `client` fixture from tests/conftest.py.

Contents:
    /health returns 200 with database "ok" on a working database, and 503 with "error" when
    the database can't be opened. /docs is served and /openapi.json lists /health.
"""

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import make_settings


def test_health_reports_database_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "wizbot-api", "database": "ok"}


def test_health_returns_503_when_database_is_unreachable():
    app = create_app(make_settings(database_url="sqlite+aiosqlite:////nonexistent/dir/db.sqlite"))
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["database"] == "error"


def test_openapi_docs_are_served(client):
    assert client.get("/docs").status_code == 200
    assert "/health" in client.get("/openapi.json").json()["paths"]
